"""One schedule per name, also when two transactions want it at the same time."""

import threading
import time
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.db.models import QuerySet
from django.db.models.signals import post_delete, post_save
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from django_q.brokers import get_broker
from django_q.conf import Conf
from django_q.models import OrmQ, Schedule, Task
from django_q.options import Origin
from django_q.scheduler import scheduler
from django_q.signals import post_enqueue, pre_enqueue
from django_q.signing import SignedPackage
from django_q.tasks import arm_schedule, async_task, has_pending_run, schedule

SAME_NAME = "A schedule with the same name already exists."


class Transaction:
    """
    What another process does, with a database connection of its own. `action` runs
    in a transaction that stays open until `commit`.
    """

    def __init__(self, action, rollback=False, atomic=True):
        self.action = action
        self.context = transaction.atomic if atomic else nullcontext
        self.rollback = rollback
        self.result = self.error = self.pid = None
        self.connected = threading.Event()
        self.done = threading.Event()
        self.may_end = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        assert self.connected.wait(30)

    def run(self):
        try:
            with self.context():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    (self.pid,) = cursor.fetchone()
                # out of a transaction Django would replace it by another one
                connection.close_at = None
                self.connected.set()
                try:
                    self.result = self.action()
                except Exception as error:
                    self.error = error
                self.done.set()
                assert self.may_end.wait(30)
                if self.rollback:
                    transaction.set_rollback(True)
        finally:
            connections.close_all()

    def commit(self):
        self.may_end.set()
        self.thread.join(30)
        assert not self.thread.is_alive()

    def wait(self):
        """Let it end its action."""
        assert self.done.wait(30)
        return self

    def wait_until_blocked(self):
        """The database says that it is waiting for the lock of someone else."""
        for _ in range(3000):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_blocking_pids(%s)", [self.pid])
                if cursor.fetchone()[0]:
                    assert not self.done.is_set()
                    return self
            time.sleep(0.01)
        raise AssertionError("It never waited for a lock")


class NamesTestCase(TransactionTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.past = self.now - timedelta(minutes=30)
        self.future = self.now + timedelta(hours=1)
        self.other = []

    def tearDown(self):
        for other in self.other:
            other.may_end.set()
            other.thread.join(30)

    def transaction(self, action, **kwargs):
        self.other.append(Transaction(action, **kwargs))
        return self.other[-1]

    def queued(self):
        return [SignedPackage.loads(q.payload) for q in OrmQ.objects.order_by("pk")]


class UniqueNameTests(NamesTestCase):
    def test_schedules_without_a_name_are_free(self):
        for name in (None, None, "", ""):
            schedule("math.floor", 1.5, name=name)
            Schedule.objects.create(func="math.floor", name=name)
        self.assertEqual(Schedule.objects.count(), 8)

    def test_a_repeated_name_leaves_the_transaction_usable(self):
        with transaction.atomic():
            schedule("math.floor", 1.5, name="a")
            for _ in range(2):
                with self.assertRaisesMessage(IntegrityError, SAME_NAME):
                    schedule("math.floor", 1.5, name="a")
            schedule("math.floor", 1.5, name="b")
        self.assertEqual(Schedule.objects.count(), 2)

    def test_the_database_refuses_it_whatever_the_way(self):
        schedule("math.floor", 1.5, name="a")
        with self.assertRaises(IntegrityError):
            Schedule.objects.create(func="math.floor", name="a")
        with self.assertRaisesMessage(ValidationError, SAME_NAME):
            # what a form of the admin does
            Schedule(func="math.floor", name="a").full_clean()

    def test_who_loses_the_race_gets_the_same_error_and_can_go_on(self):
        winner = self.transaction(lambda: schedule("math.floor", 1.5, name="a")).wait()

        def lose():
            schedule("math.floor", 1.5, name="before")
            try:
                schedule("math.floor", 2.5, name="a")
            except IntegrityError as error:
                schedule("math.floor", 1.5, name="after")
                return error

        loser = self.transaction(lose).wait_until_blocked()
        winner.commit()
        loser.wait().commit()

        self.assertIsNone(loser.error)
        self.assertEqual(str(loser.result), SAME_NAME)
        self.assertEqual(
            sorted(Schedule.objects.values_list("name", "args")),
            [("a", "(1.5,)"), ("after", "(1.5,)"), ("before", "(1.5,)")],
        )

    def test_a_name_committed_right_after_the_first_check(self):
        # the validation of the model would see it, and raise something else
        exists = QuerySet.exists

        def check(queryset):
            found = exists(queryset)
            if not self.other:
                self.transaction(
                    lambda: Schedule.objects.create(func="math.floor", name="a")
                ).wait().commit()
            return found

        with (
            patch.object(QuerySet, "exists", check),
            self.assertRaisesMessage(IntegrityError, SAME_NAME),
        ):
            schedule("math.floor", 1.5, name="a")
        self.assertEqual(len(self.other), 1)

    def test_any_other_integrity_error_is_not_about_the_name(self):
        calls = []

        def receiver(sender, **kwargs):
            calls.append(sender)
            raise IntegrityError("something else")

        post_save.connect(receiver, sender=Schedule)
        self.addCleanup(post_save.disconnect, receiver, sender=Schedule)
        for create in (schedule, arm_schedule):
            with (
                self.subTest(create.__name__),
                self.assertRaisesMessage(IntegrityError, "something else"),
            ):
                create("math.floor", 1.5, name="a")
        self.assertEqual(len(calls), 2)

    def test_many_at_once_leave_one(self):
        start = threading.Barrier(8, timeout=30)

        def create():
            start.wait()
            return schedule("math.floor", 1.5, name="a")

        others = [self.transaction(create) for _ in range(8)]
        for other in others:
            other.may_end.set()
        for other in others:
            other.commit()

        self.assertEqual(Schedule.objects.count(), 1)
        errors = [str(other.error) for other in others if other.error]
        self.assertEqual(errors, [SAME_NAME] * 7)


class ArmScheduleTests(NamesTestCase):
    def test_created(self):
        s, outcome = arm_schedule(
            "math.floor", 1.5, name="a", next_run=self.future, q_options={"timeout": 3}
        )
        self.assertEqual(outcome, "created")
        s = Schedule.objects.get(pk=s.pk)
        self.assertEqual((s.name, s.next_run), ("a", self.future))
        self.assertEqual(s.kwargs, "{'q_options': {'timeout': 3}}")
        self.assertEqual(s.revision, 1)

    def existing(self, **fields):
        fields = {"next_run": self.future, "schedule_type": Schedule.DAILY, **fields}
        return schedule("math.floor", 1.5, name="a", **fields)

    def arm(self, **kwargs):
        kwargs = {"next_run": self.now, "cluster": "new", **kwargs}
        s, outcome = arm_schedule("math.ceil", 2.5, name="a", **kwargs)
        # what is returned is what is stored
        stored = Schedule.objects.get()
        for field in Schedule._meta.fields:
            returned, value = getattr(s, field.attname), getattr(stored, field.attname)
            if field.attname in ("args", "kwargs"):
                returned = str(returned)
            self.assertEqual(returned, value, field.attname)
        return stored, outcome

    def definition(self, s):
        return (s.func, s.args, s.schedule_type, s.cluster, s.next_run)

    def test_keep_only_changes_the_revision(self):
        before = self.existing()
        for revision in (1, 2):
            after, outcome = self.arm()
            self.assertEqual((outcome, after.revision), ("kept", revision))
            self.assertEqual(after.pk, before.pk)
            self.assertEqual(self.definition(after), self.definition(before))

    def test_replace_changes_the_definition(self):
        before = self.existing(hook="hooks.old", repeats=5, minutes=3)
        Schedule.objects.update(task="the last one")

        after, outcome = self.arm(on_existing="replace")

        self.assertEqual((outcome, after.revision), ("replaced", 1))
        self.assertEqual((after.pk, after.task), (before.pk, "the last one"))
        self.assertEqual(
            self.definition(after),
            ("math.ceil", "(2.5,)", Schedule.ONCE, "new", self.now),
        )
        self.assertEqual((after.hook, after.repeats, after.minutes), (None, -1, None))

    def test_earliest_only_moves_the_next_run_and_only_back(self):
        before = self.existing()

        after, outcome = self.arm(on_existing="earliest", next_run=self.now)
        self.assertEqual((outcome, after.revision), ("moved_earlier", 1))
        self.assertEqual(
            self.definition(after), (*self.definition(before)[:-1], self.now)
        )

        after, outcome = self.arm(on_existing="earliest", next_run=self.future)
        self.assertEqual((outcome, after.revision), ("kept", 2))
        self.assertEqual(after.next_run, self.now)

    def test_earliest_with_a_naive_date(self):
        self.existing()
        naive = timezone.make_naive(self.now)
        with self.assertWarns(RuntimeWarning):
            after, outcome = self.arm(on_existing="earliest", next_run=naive)
        self.assertEqual((outcome, after.next_run), ("moved_earlier", self.now))

    def test_earliest_when_the_project_has_no_time_zones(self):
        with override_settings(USE_TZ=False):
            now = datetime.now(UTC)
            schedule("math.floor", 1.5, name="a", next_run=now + timedelta(hours=2))
            for hours, expected in ((3, "kept"), (1, "moved_earlier"), (1, "kept")):
                moment = now + timedelta(hours=hours)
                armed, outcome = arm_schedule(
                    "math.floor", name="a", next_run=moment, on_existing="earliest"
                )
                self.assertEqual(outcome, expected)
            self.assertEqual(Schedule.objects.get().next_run, armed.next_run)
            self.assertEqual(
                armed.next_run,
                timezone.make_naive(now, timezone.get_default_timezone())
                + timedelta(hours=1),
            )

    def test_cron_has_the_next_run_of_its_expression(self):
        self.existing(next_run=self.now + timedelta(days=30))
        cron = {"schedule_type": Schedule.CRON, "cron": "0 0 * * *"}
        after, outcome = self.arm(on_existing="earliest", **cron)
        self.assertEqual(outcome, "moved_earlier")
        self.assertGreater(after.next_run, self.now)
        after, outcome = self.arm(on_existing="replace", **cron)
        self.assertEqual((outcome, after.cron), ("replaced", "0 0 * * *"))
        self.assertGreater(after.next_run, self.now)

    def test_one_that_would_never_run_is_replaced(self):
        for on_existing in ("keep", "replace", "earliest"):
            for never in (
                {"repeats": 0},
                {"next_run": None},
                # as a previous version could store it
                {"args": "(UUID('5f0c'),)"},
                {"kwargs": "{'user': <User: 1>}"},
            ):
                with self.subTest(on_existing=on_existing, never=never):
                    Schedule.objects.all().delete()
                    self.existing()
                    Schedule.objects.update(**never)
                    after, outcome = self.arm(on_existing=on_existing)
                    self.assertEqual(outcome, "replaced")
                    self.assertEqual((after.func, after.repeats), ("math.ceil", -1))
                    self.assertEqual((after.args, after.kwargs), ("(2.5,)", "{}"))

    def test_refuses_what_can_not_be_armed(self):
        for error, kwargs in (
            (ValueError, {"name": ""}),
            (ValueError, {"name": None}),
            (ValueError, {"name": "a", "on_existing": "kep"}),
            (ValueError, {"name": "a", "repeats": 0}),
            (ValidationError, {"name": "a", "next_run": None}),
            (ValueError, {"name": "a", "argument": object()}),
            (ValidationError, {"name": "a" * 101}),
            (TypeError, {"name": "a", "q_options": {"timout": 3}}),
            (TypeError, {}),
        ):
            with self.subTest(kwargs), self.assertRaises(error):
                arm_schedule("math.floor", 1.5, **kwargs)
        self.assertFalse(Schedule.objects.exists())

    def test_a_transaction_that_can_not_see_the_other_does_not_try_forever(self):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # from here on it sees nothing new
            self.assertFalse(Schedule.objects.exists())
            self.transaction(
                lambda: schedule("math.floor", 1.5, name="a")
            ).wait().commit()
            with self.assertRaisesMessage(IntegrityError, SAME_NAME):
                arm_schedule("math.floor", 1.5, name="a")


class ArmWhileOthersWorkTests(NamesTestCase):
    """Whatever others do, once committed there is a run that sees the data."""

    def scheduler_that_stops_at(self, name):
        """A scheduler in the middle of running this schedule."""
        reached, go_on = threading.Event(), threading.Event()

        def receiver(sender, task, **kwargs):
            if task["schedule"]["name"] == name:
                reached.set()
                assert go_on.wait(30)

        pre_enqueue.connect(receiver)
        self.addCleanup(pre_enqueue.disconnect, receiver)

        def run():
            try:
                scheduler(broker=get_broker())
            finally:
                connections.close_all()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(reached.wait(30))
        self.addCleanup(go_on.set)

        def finish():
            go_on.set()
            thread.join(30)
            self.assertFalse(thread.is_alive())

        return finish

    def arm(self, on_existing, **kwargs):
        # something the run has to see is written in the same transaction
        def write_and_arm():
            Task.objects.create(
                id=on_existing,
                name="data",
                func="f",
                started=self.now,
                stopped=self.now,
            )
            return arm_schedule(
                "math.floor", 2.5, name="a", on_existing=on_existing, **kwargs
            )

        return self.transaction(write_and_arm)

    def test_a_schedule_that_is_being_run_once_is_armed_again(self):
        for on_existing in ("keep", "replace", "earliest"):
            with self.subTest(on_existing):
                OrmQ.objects.all().delete()
                Schedule.objects.all().delete()
                first = schedule("math.floor", 1.5, name="a", next_run=self.past)
                finish_the_run = self.scheduler_that_stops_at("a")

                caller = self.arm(on_existing).wait_until_blocked()
                finish_the_run()
                armed, outcome = caller.wait().result
                caller.commit()

                self.assertEqual(outcome, "created")
                self.assertNotEqual(armed.pk, first.pk)
                self.assertEqual([task["args"] for task in self.queued()], [(1.5,)])
                scheduler(broker=get_broker())
                self.assertEqual(
                    [task["args"] for task in self.queued()], [(1.5,), (2.5,)]
                )

    def test_a_schedule_that_is_being_run_and_repeats_has_its_next_run(self):
        schedule(
            "math.floor",
            1.5,
            name="a",
            next_run=self.past,
            schedule_type="H",
            repeats=2,
        )
        finish_the_run = self.scheduler_that_stops_at("a")

        caller = self.arm("keep").wait_until_blocked()
        finish_the_run()
        armed, outcome = caller.wait().result
        caller.commit()

        self.assertEqual((outcome, armed.repeats), ("kept", 1))
        self.assertGreater(armed.next_run, self.now)

    def test_the_last_run_of_a_schedule_that_repeats_is_not_a_next_one(self):
        schedule(
            "math.floor",
            1.5,
            name="a",
            next_run=self.past,
            schedule_type="H",
            repeats=1,
        )
        finish_the_run = self.scheduler_that_stops_at("a")

        caller = self.arm("keep").wait_until_blocked()
        finish_the_run()
        armed, outcome = caller.wait().result
        caller.commit()

        self.assertEqual((outcome, armed.repeats), ("replaced", -1))

    def test_it_does_not_run_before_the_caller_commits(self):
        for on_existing in ("keep", "replace", "earliest"):
            with self.subTest(on_existing):
                OrmQ.objects.all().delete()
                Schedule.objects.all().delete()
                schedule("math.floor", 1.5, name="a", next_run=self.past)

                caller = self.arm(on_existing).wait()
                scheduler(broker=get_broker())
                self.assertEqual(self.queued(), [])

                caller.commit()
                seen = []

                def receiver(sender, on_existing=on_existing, **kwargs):
                    seen.append(Task.objects.filter(id=on_existing).exists())

                pre_enqueue.connect(receiver)
                scheduler(broker=get_broker())
                pre_enqueue.disconnect(receiver)
                self.assertEqual(seen, [True])

    def test_two_callers_at_once(self):
        first = self.arm("keep", next_run=self.future).wait()
        second = self.transaction(
            lambda: arm_schedule(
                "math.ceil", 1.5, name="a", on_existing="earliest", next_run=self.now
            )
        ).wait_until_blocked()
        first.commit()
        second.wait().commit()

        self.assertEqual(
            (first.result[1], second.result[1]), ("created", "moved_earlier")
        )
        s = Schedule.objects.get()
        self.assertEqual((s.func, s.next_run, s.revision), ("math.floor", self.now, 2))

    def test_the_other_caller_rolls_back(self):
        first = self.transaction(
            lambda: arm_schedule("math.ceil", 1.5, name="a"), rollback=True
        ).wait()
        second = self.arm("keep").wait_until_blocked()
        first.commit()
        second.wait().commit()

        self.assertEqual(second.result[1], "created")
        self.assertEqual(Schedule.objects.get().func, "math.floor")

    def test_many_at_once(self):
        start = threading.Barrier(8, timeout=30)

        def arm():
            start.wait()
            return arm_schedule("math.floor", 1.5, name="a")[1]

        others = [self.transaction(arm) for _ in range(8)]
        for other in others:
            other.may_end.set()
        for other in others:
            other.commit()

        self.assertEqual([other.error for other in others], [None] * 8)
        outcomes = sorted(other.result for other in others)
        self.assertEqual(outcomes, ["created"] + ["kept"] * 7)
        self.assertEqual(Schedule.objects.get().revision, 8)


class BusyNameTests(NamesTestCase):
    """The scheduler waits its turn for a locked schedule, but not for long."""

    def scheduler(self, before=lambda: None, **limits):
        """A round in another process, that may wait for a lock."""

        def run():
            before()
            with patch.multiple("django_q.scheduler", **limits):
                scheduler(broker=get_broker())

        # each schedule has its own transaction
        return self.transaction(run, atomic=False)

    def locks(self, name):
        def hold():
            return Schedule.objects.select_for_update().get(name=name).pk

        return self.transaction(hold).wait()

    def due(self, *names):
        for name in names:
            schedule("math.floor", 1.5, name=name, next_run=self.past)

    def refer_to_a(self):
        """What the database does for a foreign key to it."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM django_q_schedule WHERE name = 'a' FOR KEY SHARE"
            )

    def names(self):
        return [task["group"] for task in self.queued()]

    def test_it_runs_in_the_same_round_even_when_others_are_always_ahead(self):
        self.due("a")
        # one has it and another one is already waiting
        first = self.transaction(lambda: arm_schedule("f", name="a")).wait()
        second = self.transaction(lambda: arm_schedule("f", name="a"))
        second.wait_until_blocked()
        round_ = self.scheduler(WAIT=20, WAIT_IN_A_ROUND=20).wait_until_blocked()
        # and one more, that came after the scheduler
        third = self.transaction(lambda: arm_schedule("f", name="a"))
        third.wait_until_blocked()

        first.commit()
        second.wait().commit()
        round_.wait().commit()
        third.wait().commit()

        self.assertIsNone(round_.error)
        self.assertEqual(self.names(), ["a"])
        # the run could not see the data of the third, which has another one
        self.assertEqual(third.result[1], "created")

    def test_it_gives_up_for_this_round_and_goes_on_with_the_others(self):
        self.due("a", "b")
        caller = self.locks("a")
        with self.assertLogs("django-q", "WARNING") as logs:
            self.scheduler(WAIT=0.1).wait().commit()
        # not an error, nor the text of one
        self.assertEqual(
            logs.output,
            [
                "WARNING:django-q:Schedule [a] is locked by another transaction, "
                "leaving it for the next round"
            ],
        )
        self.assertEqual(self.names(), ["b"])
        caller.commit()
        scheduler(broker=get_broker())
        self.assertEqual(self.names(), ["b", "a"])

    def test_a_round_does_not_add_up_the_waits(self):
        names = [f"locked {number}" for number in range(20)]
        self.due(*names, "free")
        for name in names:
            Schedule.objects.filter(name=name).update(next_run=self.past)
        callers = self.transaction(
            lambda: list(Schedule.objects.select_for_update().exclude(name="free"))
        ).wait()
        started = time.monotonic()
        self.scheduler(WAIT=0.2, WAIT_IN_A_ROUND=0.4).wait().commit()
        # 4 seconds if each one had its own wait
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.names(), ["free"])
        callers.commit()

    def test_the_others_do_not_wait_for_it(self):
        self.due("a", "b")
        caller = self.locks("a")
        round_ = self.scheduler(WAIT=20, WAIT_IN_A_ROUND=20).wait_until_blocked()
        self.assertEqual(self.names(), ["b"])
        caller.commit()
        round_.wait().commit()
        self.assertEqual(self.names(), ["b", "a"])

    def test_the_time_of_the_round_is_not_always_for_the_same_ones(self):
        self.due("a", "b")
        self.locks("a")
        self.locks("b")
        with (
            patch("random.shuffle", list.reverse),
            self.assertLogs("django-q", "WARNING") as logs,
        ):
            self.scheduler(WAIT=0.1).wait().commit()
        names = [line.split("[")[1].split("]")[0] for line in logs.output]
        self.assertEqual(names, ["b", "a"])

    def test_the_limit_is_for_all_those_ahead_together(self):
        """For the database, each one of them is a lock of its own to wait for."""
        self.due("a")
        ahead = [self.transaction(self.refer_to_a).wait() for _ in range(5)]

        with self.assertLogs("django-q", "WARNING") as logs:
            round_ = self.scheduler(WAIT=0.6, WAIT_IN_A_ROUND=20).wait_until_blocked()
            for other in ahead:
                # less than the limit
                round_.done.wait(0.4)
                other.commit()
            round_.wait().commit()

        self.assertIn("Schedule [a] is locked by another transaction", logs.output[0])
        self.assertEqual(self.names(), [])

    def test_a_shorter_limit_of_the_project_is_the_same(self):
        def limit():
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '100ms'")

        self.due("a")
        self.locks("a")
        with self.assertLogs("django-q", "WARNING") as logs:
            self.scheduler(before=limit, WAIT=20).wait().commit()
        self.assertIn("Schedule [a] is locked by another transaction", logs.output[0])

    def test_what_comes_after_the_wait_has_the_limit_of_the_project(self):
        self.due("a")
        limits = []

        def receiver(sender, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('statement_timeout')")
                limits.append(cursor.fetchone()[0])

        pre_enqueue.connect(receiver)
        self.addCleanup(pre_enqueue.disconnect, receiver)
        caller = self.locks("a")

        def set_limit():
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '42s'")

        round_ = self.scheduler(before=set_limit, WAIT=20).wait_until_blocked()
        caller.commit()
        round_.wait().commit()
        self.assertEqual(limits, ["42s"])

    def test_who_refers_to_the_schedule_does_not_end_in_a_deadlock(self):
        self.due("a")
        both = threading.Barrier(2, timeout=30)

        def refer_and_arm():
            self.refer_to_a()
            both.wait()
            return arm_schedule("math.floor", 1.5, name="a")[1]

        callers = [self.transaction(refer_and_arm) for _ in range(2)]
        for caller in callers:
            caller.may_end.set()
        for caller in callers:
            caller.commit()
        self.assertEqual([caller.error for caller in callers], [None, None])
        self.assertEqual([caller.result for caller in callers], ["kept", "kept"])

    def test_any_other_error_during_the_wait_is_an_error(self):
        self.due("a")
        self.locks("a")
        with self.assertLogs("django-q", "WARNING") as logs:
            round_ = self.scheduler(WAIT=20, WAIT_IN_A_ROUND=20).wait_until_blocked()
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(%s)", [round_.pid])
            round_.wait().commit()
        (record,) = logs.records
        self.assertEqual(record.levelname, "ERROR")
        self.assertRegex(
            record.getMessage(),
            r"^Could not create task from schedule \[\d+\]: .+ caused by .+AdminShutdown",
        )


def delete_a():
    Schedule.objects.get(name="a").delete()


def arm_itself(**kwargs):
    arm_schedule(f"{__name__}.arm_itself", name="a", next_run=timezone.now(), **kwargs)


class ArmWithinTheSchedulerTests(NamesTestCase):
    """Who arms a schedule from inside of its own round has the last word."""

    def ways(self, **fields):
        """Every way to run the task inline, and a receiver of each signal."""
        fields = {"name": "a", "next_run": self.past, **fields}
        inline = f"{__name__}.arm_itself"

        def make_it_inline(sender, task, **kwargs):
            task["sync"] = True

        def arm(sender, **kwargs):
            arm_itself()

        for label, func, options, signal, receiver in (
            ("q_options", inline, {"q_options": {"sync": True}}, None, None),
            ("keyword", inline, {"sync": True}, None, None),
            ("by a receiver", inline, {}, pre_enqueue, make_it_inline),
            ("pre_enqueue", "math.floor", {}, pre_enqueue, arm),
            ("post_enqueue", "math.floor", {}, post_enqueue, arm),
        ):
            with self.subTest(label):
                Schedule.objects.all().delete()
                args = () if func == inline else (1.5,)
                schedule(func, *args, **fields, **options)
                if signal:
                    signal.connect(receiver)
                try:
                    with self.assertNoLogs("django-q", "ERROR"):
                        scheduler(broker=get_broker())
                finally:
                    if signal:
                        signal.disconnect(receiver)
                yield Schedule.objects.get()

    def test_a_schedule_that_runs_once(self):
        for s in self.ways():
            self.assertGreater(s.next_run, self.now)
            self.assertEqual((s.revision, s.schedule_type), (1, Schedule.ONCE))

    def test_a_schedule_that_repeats(self):
        for s in self.ways(schedule_type=Schedule.DAILY):
            self.assertEqual(s.next_run, self.past + timedelta(days=1))
            self.assertEqual((s.revision, s.schedule_type), (1, Schedule.DAILY))
            self.assertIsNotNone(s.task)

    def test_deleted_by_its_own_task(self):
        """It does not come back."""
        for schedule_type in (Schedule.ONCE, Schedule.DAILY):
            with self.subTest(schedule_type):
                schedule(
                    f"{__name__}.delete_a",
                    name="a",
                    next_run=self.past,
                    schedule_type=schedule_type,
                    sync=True,
                )
                with self.assertNoLogs("django-q", "ERROR"):
                    scheduler(broker=get_broker())
                self.assertFalse(Schedule.objects.exists())

    def test_receivers_see_the_same_as_when_nobody_arms_it(self):
        """The schedule while its task is queued, and the task once it is saved."""
        seen = []

        def enqueued(sender, **kwargs):
            seen.append(Schedule.objects.filter(name="a").count())

        def saved(sender, instance, **kwargs):
            seen.append(instance.task)

        for signal, receiver, sender in (
            (pre_enqueue, enqueued, None),
            (post_enqueue, enqueued, None),
            (post_save, saved, Schedule),
            (post_delete, saved, Schedule),
        ):
            signal.connect(receiver, sender=sender)
            self.addCleanup(signal.disconnect, receiver, sender=sender)
        for fields in (
            {"schedule_type": Schedule.ONCE},
            {"schedule_type": Schedule.ONCE, "repeats": 1},
            {"schedule_type": Schedule.DAILY},
        ):
            with self.subTest(fields):
                Schedule.objects.all().delete()
                OrmQ.objects.all().delete()
                schedule("math.floor", 1.5, name="a", next_run=self.past, **fields)
                seen.clear()
                scheduler(broker=get_broker())
                (task,) = self.queued()
                self.assertEqual(seen, [1, 1, task["id"]])

    def test_the_log_still_has_the_id_of_one_without_a_name(self):
        s = schedule("math.floor", 1.5, next_run=self.past)
        with (
            patch.object(Conf, "SYNC", True),
            self.assertLogs("django-q", "INFO") as logs,
        ):
            scheduler(broker=get_broker())
        self.assertTrue(
            any(line.endswith(f"from schedule [{s.pk}]") for line in logs.output)
        )


class PendingRunTests(NamesTestCase):
    def test_from_the_schedule_to_the_end_of_the_task(self):
        broker = get_broker()
        self.assertFalse(has_pending_run("a"))
        schedule("math.floor", 1.5, name="a", next_run=self.past)
        schedule("math.floor", 1.5, name="b", next_run=self.future)
        self.assertTrue(has_pending_run("a"))
        # in the queue, with the schedule gone
        scheduler(broker=broker)
        self.assertFalse(Schedule.objects.filter(name="a").exists())
        self.assertTrue(has_pending_run("a"))
        # with a worker
        ((ack_id, _payload),) = broker.dequeue()
        self.assertTrue(has_pending_run("a"))
        broker.acknowledge(ack_id)
        self.assertFalse(has_pending_run("a"))
        self.assertTrue(has_pending_run("b"))

    def test_a_schedule_that_never_runs_is_not_pending(self):
        schedule("math.floor", 1.5, name="ended", repeats=0)
        Schedule.objects.create(func="math.floor", name="no date", next_run=None)
        self.assertFalse(has_pending_run("ended"))
        self.assertFalse(has_pending_run("no date"))

    def test_other_tasks_are_not_of_the_schedule(self):
        async_task("math.floor", 1.5, task_name="a", group="a")
        schedule("math.floor", 1.5, next_run=self.past)
        scheduler(broker=get_broker())
        self.assertFalse(has_pending_run("a"))
        self.assertEqual(
            list(OrmQ.objects.values_list("schedule_name", flat=True)), [None, None]
        )

    def test_a_name_is_needed(self):
        for name in ("", None):
            with self.subTest(name), self.assertRaises(ValueError):
                has_pending_run(name)

    def test_it_is_one_statement(self):
        # with two, a run could move from one table to the other in between
        with self.assertNumQueries(1):
            has_pending_run("a")

    def test_never_missed_while_it_goes_from_one_table_to_the_other(self):
        """The run arms the next one before it ends, so there is always one."""
        arm_schedule("math.floor", 1.5, name="a", next_run=self.past)
        broker = get_broker()
        stop, answers = threading.Event(), []

        def ask():
            try:
                while not stop.is_set():
                    answers.append(has_pending_run("a"))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=ask, daemon=True) for _ in range(3)]
        for thread in threads:
            thread.start()
        try:
            for _ in range(50):
                scheduler(broker=broker)
                ((ack_id, _payload),) = broker.dequeue()
                arm_schedule("math.floor", 1.5, name="a", next_run=self.past)
                broker.acknowledge(ack_id)
        finally:
            stop.set()
            for thread in threads:
                thread.join(30)
        self.assertGreater(len(answers), 50)
        self.assertNotIn(False, answers)


class OriginTests(NamesTestCase):
    def test_the_package_says_which_schedule_it_comes_from(self):
        named, _ = arm_schedule("math.floor", 1.5, name="a", next_run=self.past)
        unnamed = schedule("math.floor", 1.5, next_run=self.now)
        seen = []

        def receiver(sender, task, **kwargs):
            seen.append(task["schedule"])

        pre_enqueue.connect(receiver)
        self.addCleanup(pre_enqueue.disconnect, receiver)
        scheduler(broker=get_broker())

        expected = [
            {"id": named.pk, "name": "a", "revision": 1},
            {"id": unnamed.pk, "name": None, "revision": None},
        ]
        self.assertEqual(seen, expected)
        self.assertEqual([task["schedule"] for task in self.queued()], expected)
        self.assertEqual([task["kwargs"] for task in self.queued()], [{}, {}])

    def test_schedule_is_still_an_argument_of_the_function(self):
        async_task("math.floor", 1.5, schedule="nightly")
        (task,) = self.queued()
        self.assertEqual(task["kwargs"], {"schedule": "nightly"})
        self.assertNotIn("schedule", task)

    def test_only_the_scheduler_can_say_it(self):
        origin = {"id": 1, "name": "a", "revision": 1}
        with self.assertRaisesMessage(TypeError, "'schedule'"):
            async_task("math.floor", 1.5, q_options={"schedule": origin})
        with self.assertRaisesMessage(TypeError, "'schedule'"):
            schedule("math.floor", 1.5, q_options={"schedule": origin})

    def test_the_options_of_the_caller_are_left_as_they_were(self):
        q_options = {"schedule": Origin(1, "a", None), "timeout": 3}
        async_task("math.floor", 1.5, q_options=q_options)
        self.assertEqual(q_options["schedule"], Origin(1, "a", None))
        self.assertEqual(OrmQ.objects.get().schedule_name, "a")

    def test_a_schedule_runs_in_sync_mode(self):
        schedule("math.floor", 1.5, name="a", next_run=self.past)
        with patch.object(Conf, "SYNC", True), self.assertNoLogs("django-q", "ERROR"):
            scheduler(broker=get_broker())
        self.assertEqual(Task.objects.get().result, 1)
