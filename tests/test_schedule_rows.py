"""Each schedule of a round stands on its own, and so do two schedulers at once."""

import logging
import sys
import threading
import time
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

from django import db
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from django_q import scheduler as scheduler_module
from django_q.brokers import get_broker
from django_q.brokers.orm import ORM
from django_q.conf import Conf
from django_q.models import OrmQ, Schedule
from django_q.scheduler import due_schedules, scheduler
from django_q.signals import pre_enqueue
from django_q.signing import SignedPackage
from django_q.tasks import schedule

PERSONAL = "maria@example.com"


def schedule_another():
    schedule("math.floor", uuid.uuid4())


def recurse():
    recurse()


def take_too_long():
    time.sleep(30)


class OlderBroker(ORM):
    """Written for 0.4.0, when `enqueue` had a single argument."""

    def enqueue(self, task):
        return super().enqueue(task)


class CurrentBroker(ORM):
    def enqueue(self, task, schedule_name=None):
        return super().enqueue(task, schedule_name=schedule_name)


def in_thread(target):
    """Run it with a database connection of its own."""

    def run():
        try:
            target()
        finally:
            connections.close_all()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


class ScheduleRowsTestCase(TransactionTestCase):
    def setUp(self):
        self.broker = get_broker()
        # an hourly one is not due again while the test runs
        self.overdue = timezone.now() - timedelta(minutes=30)

    def due(self, name=None, **fields):
        # one after the other, so that the order of the round is known
        self.overdue += timedelta(seconds=1)
        fields.setdefault("next_run", self.overdue)
        fields.setdefault("args", "1.5")
        return Schedule.objects.create(name=name, func="math.floor", **fields)

    def queued(self):
        tasks = [SignedPackage.loads(q.payload) for q in OrmQ.objects.order_by("pk")]
        return [task["group"] for task in tasks]

    def on_enqueue_of(self, name, action):
        def receiver(sender, task, **kwargs):
            if task["group"] == name:
                action()

        pre_enqueue.connect(receiver)
        self.addCleanup(pre_enqueue.disconnect, receiver)

    def run_with_errors(self):
        """Run a round and return what it logged as ERROR."""
        with self.assertLogs("django-q", "ERROR") as logs:
            scheduler(broker=self.broker)
        for record in logs.records:
            self.assertEqual(record.levelname, "ERROR")
            self.assertTrue(
                record.getMessage().startswith("Could not create task from schedule")
            )
            # neither in the text nor in what an error tracker takes from the record
            self.assertNotIn(PERSONAL, record.getMessage())
            self.assertIsNone(record.exc_info)
        return [record.getMessage() for record in logs.records]


class BadRowTests(ScheduleRowsTestCase):
    def test_the_others_run_and_the_bad_one_stays_due(self):
        self.due("first", schedule_type=Schedule.HOURLY)
        bad = self.due("bad", args=f"'{PERSONAL}', <User: 1>")
        self.due("last")

        for _ in range(2):
            (message,) = self.run_with_errors()
            self.assertEqual(
                message,
                "Could not create task from schedule [bad]: "
                "args can not be read: not Python literals",
            )

        self.assertEqual(self.queued(), ["first", "last"])
        self.assertGreater(Schedule.objects.get(name="first").next_run, timezone.now())
        self.assertFalse(Schedule.objects.filter(name="last").exists())
        self.assertEqual(due_schedules(), [bad.pk])

    def test_unreadable_kwargs_are_an_error_and_not_no_kwargs(self):
        bad = self.due(kwargs=f"{{'email': '{PERSONAL}', 'user': <User: 1>}}")

        (message,) = self.run_with_errors()

        # without a name, its id
        self.assertEqual(
            message,
            f"Could not create task from schedule [{bad.pk}]: "
            "kwargs can not be read: not Python literals",
        )
        self.assertEqual(self.queued(), [])

    def test_a_database_error_is_only_of_its_row(self):
        def fail():
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s::int", [PERSONAL])

        self.due("first")
        self.due("bad", args=repr(PERSONAL))
        self.due("last")
        self.on_enqueue_of("bad", fail)

        (message,) = self.run_with_errors()

        first_line, *frames = message.splitlines()
        self.assertEqual(
            first_line,
            "Could not create task from schedule [bad]: django.db.utils.DataError, "
            "caused by psycopg.errors.InvalidTextRepresentation",
        )
        self.assertIn("in fail", "\n".join(frames))
        self.assertEqual(self.queued(), ["first", "last"])
        self.assertEqual(Schedule.objects.get().name, "bad")

    def test_options_that_are_not_a_dictionary(self):
        self.due("bad", kwargs=f"q_options=['{PERSONAL}']")
        self.due("last")

        # nor a warning with its content
        with self.assertLogs("django-q", "WARNING") as logs:
            scheduler(broker=self.broker)

        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "Could not create task from schedule [bad]: "
                "kwargs['q_options'] can not be read: a list, not a dict"
            ],
        )
        self.assertEqual(self.queued(), ["last"])

    def test_the_arguments_of_another_schedule_are_not_the_ones_of_this(self):
        self.due("bad")
        self.on_enqueue_of("bad", schedule_another)

        (message,) = self.run_with_errors()

        self.assertIn("[bad]: django_q.exceptions.ScheduleArgumentsError\n", message)
        self.assertIn("in schedule_another", message)

    def test_a_long_traceback_is_cut_in_the_middle(self):
        self.due("bad")
        self.on_enqueue_of("bad", recurse)

        (message,) = self.run_with_errors()

        first_line, *frames = message.splitlines()
        self.assertTrue(first_line.endswith("[bad]: RecursionError"))
        self.assertEqual(len(frames), 21)
        self.assertRegex(frames[10], r"^  \.\.\. \d{3,} more \.\.\.$")
        # where it began and where it ended
        self.assertIn("django_q/scheduler.py", frames[0])
        self.assertIn("in recurse", frames[-1])

    def test_a_task_that_times_out_in_sync_mode_is_only_of_its_row(self):
        options = {"sync": True, "timeout": 1}
        bad = self.due("bad", args="", kwargs=f"q_options={options}")
        Schedule.objects.filter(pk=bad.pk).update(func=f"{__name__}.take_too_long")
        self.due("last")

        (message,) = self.run_with_errors()

        self.assertIn("[bad]: django_q.exceptions.TimeoutException\n", message)
        self.assertEqual(self.queued(), ["last"])
        self.assertEqual(due_schedules(), [bad.pk])

    def test_the_schedule_is_not_a_variable_of_who_logs(self):
        # an error tracker takes the variables of the frames too
        variables = []

        def tracker(record):
            frame = sys._getframe()
            while frame := frame.f_back:
                if frame.f_code.co_filename == scheduler_module.__file__:
                    variables.extend(frame.f_locals.values())
            return True

        # a filter, as assertLogs takes the handlers away
        logging.getLogger("django-q").addFilter(tracker)
        self.addCleanup(logging.getLogger("django-q").removeFilter, tracker)
        self.due("unreadable", args="<User: 1>")
        self.due("bad")
        self.on_enqueue_of("bad", recurse)

        self.assertEqual(len(self.run_with_errors()), 2)

        self.assertIn("bad", variables)
        for value in variables:
            self.assertNotIsInstance(value, (Schedule, BaseException))

    def test_a_task_is_not_queued_when_its_schedule_can_not_be_saved(self):
        self.due("bad", schedule_type=Schedule.HOURLY)
        self.due("last")
        save = Schedule.save

        def fail(schedule, *args, **kwargs):
            save(schedule, *args, **kwargs)
            raise RuntimeError(PERSONAL)

        with patch.object(Schedule, "save", fail):
            (message,) = self.run_with_errors()

        self.assertIn("schedule [bad]: RuntimeError\n", message)
        self.assertEqual(self.queued(), ["last"])
        self.assertLess(Schedule.objects.get(name="bad").next_run, timezone.now())

    def lose_connection(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")

    def test_one_that_always_loses_the_connection_does_not_stop_the_others(self):
        self.due("first")
        bad = self.due("bad")
        self.due("last")
        self.on_enqueue_of("bad", self.lose_connection)

        for _ in range(2):
            (message,) = self.run_with_errors()
            self.assertIn("schedule [bad]: django.db.utils.OperationalError", message)

        self.assertEqual(self.queued(), ["first", "last"])
        self.assertEqual(due_schedules(), [bad.pk])

    def test_a_connection_that_does_not_come_back_ends_the_round(self):
        nowhere = patch.dict(connection.settings_dict, {"HOST": "127.0.0.1", "PORT": 1})

        def lose_the_database():
            nowhere.start()
            self.lose_connection()

        for name in ("first", "second", "third", "last"):
            self.due(name)
        self.on_enqueue_of("second", lose_the_database)
        try:
            messages = self.run_with_errors()
        finally:
            nowhere.stop()

        # the second one could have been the cause, the third one tells that it is not
        self.assertEqual(len(messages), 2)
        third = Schedule.objects.get(name="third")
        self.assertIn("schedule [second]: django.db.utils.Operational", messages[0])
        self.assertIn(f"schedule [{third.pk}]: django.db.utils.Oper", messages[1])
        self.assertEqual(self.queued(), ["first"])
        # and only the round
        self.doCleanups()
        with self.assertNoLogs("django-q", "ERROR"):
            scheduler(broker=self.broker)
        self.assertEqual(self.queued(), ["first", "second", "third", "last"])

    def test_no_connection_ends_the_round_with_one_error(self):
        found = [self.due("first").pk, self.due("last").pk]
        connection.close()

        with (
            patch.object(scheduler_module, "due_schedules", return_value=found),
            patch.dict(connection.settings_dict, {"HOST": "127.0.0.1", "PORT": 1}),
        ):
            (message,) = self.run_with_errors()

        self.assertIn(
            f"schedule [{found[0]}]: django.db.utils.OperationalError", message
        )

    def test_an_error_with_the_connection_up_does_not_end_the_round(self):
        found = [self.due("first").pk, self.due("last").pk]
        due, errors = scheduler_module._due, iter([db.OperationalError, None])

        def fail_once(schedules):
            error = next(errors)
            if error:
                raise error
            return due(schedules)

        with (
            patch.object(scheduler_module, "due_schedules", return_value=found),
            patch.object(scheduler_module, "_due", fail_once),
        ):
            (message,) = self.run_with_errors()

        self.assertIn(f"schedule [{found[0]}]: ", message)
        self.assertEqual(self.queued(), ["last"])

    def test_a_connection_lost_after_the_commit_is_not_of_the_next_one(self):
        self.on_enqueue_of("bad", lambda: transaction.on_commit(self.lose_connection))
        self.due("bad")
        self.due("last")

        (message,) = self.run_with_errors()

        self.assertIn("schedule [bad]: ", message)
        self.assertEqual(self.queued(), ["bad", "last"])

    def test_a_failed_search_is_logged_as_before(self):
        with (
            patch.object(scheduler_module, "due_schedules", side_effect=RuntimeError),
            self.assertLogs("django-q", "ERROR") as logs,
        ):
            scheduler(broker=self.broker)

        (record,) = logs.records
        self.assertEqual(record.getMessage(), "Could not create task from schedule")
        self.assertIsNotNone(record.exc_info)


class BrokerOfTheProjectTests(ScheduleRowsTestCase):
    """`Cluster` and `scheduler` take a broker, which can be of a class of its own."""

    def test_one_that_takes_the_name_of_the_schedule(self):
        self.broker = CurrentBroker()
        self.due("named")
        self.due()

        scheduler(broker=self.broker)

        names = OrmQ.objects.order_by("pk").values_list("schedule_name", flat=True)
        self.assertEqual(list(names), ["named", None])
        self.assertEqual(due_schedules(), [])

    def test_one_that_does_not_take_it_only_fails_with_a_name(self):
        self.broker = OlderBroker()
        named = self.due("named")
        self.due()

        (message,) = self.run_with_errors()

        self.assertIn("schedule [named]: TypeError", message)
        self.assertEqual(OrmQ.objects.count(), 1)
        self.assertEqual(due_schedules(), [named.pk])


class QueueInAnotherDatabaseTests(ScheduleRowsTestCase):
    databases = {"default", "queue"}

    def test_each_schedule_runs_once(self):
        self.due("hourly", schedule_type=Schedule.HOURLY)
        self.due("once")
        with (
            patch.object(Conf, "ORM", "queue"),
            self.assertNoLogs("django-q", "ERROR"),
        ):
            for _ in range(3):
                scheduler(broker=self.broker)

        tasks = [
            SignedPackage.loads(q.payload)["group"]
            for q in OrmQ.objects.using("queue").order_by("pk")
        ]
        self.assertEqual(tasks, ["hourly", "once"])
        self.assertGreater(Schedule.objects.get().next_run, timezone.now())


class EndOfTheRoundTests(ScheduleRowsTestCase):
    def test_the_ones_that_are_left_stay_due(self):
        self.due("first")
        left = [self.due("second").pk, self.due("third").pk]
        go_on = Mock(side_effect=[True, False])

        scheduler(broker=self.broker, go_on=go_on)

        self.assertEqual(self.queued(), ["first"])
        self.assertEqual(due_schedules(), left)
        self.assertEqual(go_on.call_count, 2)

    def test_it_does_not_wait_for_the_locked_ones(self):
        locked = [self.due("a").pk, self.due("b").pk]
        is_locked, release = threading.Event(), threading.Event()

        def hold():
            with transaction.atomic():
                list(Schedule.objects.select_for_update())
                is_locked.set()
                release.wait(30)

        holder = in_thread(hold)
        self.addCleanup(holder.join, 30)
        self.addCleanup(release.set)
        self.assertTrue(is_locked.wait(30))
        # both were found locked, and now it would wait for the first of them
        go_on = Mock(side_effect=[True, True, False])

        with (
            patch.object(scheduler_module, "lock_within") as lock_within,
            self.assertNoLogs("django-q", "WARNING"),
        ):
            scheduler(broker=self.broker, go_on=go_on)

        lock_within.assert_not_called()
        self.assertEqual(due_schedules(), locked)


class DueSchedulesTests(ScheduleRowsTestCase):
    def test_only_searches(self):
        second = self.due("second")
        first = self.due("first", next_run=self.overdue - timedelta(hours=1))
        self.due("ended", repeats=0)
        self.due("future", next_run=timezone.now() + timedelta(hours=1))
        self.due("elsewhere", cluster="another")

        with self.assertNumQueries(1):
            self.assertEqual(due_schedules(), [first.pk, second.pk])

        self.assertEqual(self.queued(), [])

    def test_a_round_with_nothing_due_is_one_query(self):
        with self.assertNumQueries(1):
            scheduler(broker=self.broker)

    def test_a_schedule_that_changed_after_the_search_does_not_run(self):
        changed = [
            self.due("ended", repeats=0),
            self.due("moved", next_run=timezone.now() + timedelta(hours=1)),
            self.due("elsewhere", cluster="another"),
            self.due("deleted"),
        ]
        found = [schedule.pk for schedule in changed]
        changed[-1].delete()

        with (
            patch.object(scheduler_module, "due_schedules", return_value=found),
            self.assertNoLogs("django-q", "ERROR"),
        ):
            scheduler(broker=self.broker)

        self.assertEqual(self.queued(), [])


class ConcurrentSchedulersTests(ScheduleRowsTestCase):
    def test_two_schedulers_run_each_schedule_once(self):
        for number in range(20):
            self.due(f"hourly {number}", schedule_type=Schedule.HOURLY)
            self.due(f"once {number}")
        # both have found the same rows before any of them runs one
        both_searched = threading.Barrier(2, timeout=30)

        def search():
            found = due_schedules()
            both_searched.wait()
            self.assertEqual(len(found), 40)
            return found

        with (
            patch.object(scheduler_module, "due_schedules", search),
            self.assertNoLogs("django-q", "ERROR"),
        ):
            threads = [in_thread(lambda: scheduler(get_broker())) for _ in range(2)]
            for thread in threads:
                thread.join(60)
                self.assertFalse(thread.is_alive())

        names = self.queued()
        self.assertEqual(len(names), 40)
        self.assertEqual(len(set(names)), 40)
        self.assertEqual(due_schedules(), [])

    def test_a_locked_schedule_waits_for_the_next_round_and_holds_nothing(self):
        locked = self.due("locked")
        self.due("free")
        is_locked, release = threading.Event(), threading.Event()

        def hold():
            with transaction.atomic():
                Schedule.objects.select_for_update().get(pk=locked.pk)
                is_locked.set()
                release.wait(30)

        holder = in_thread(hold)
        self.assertTrue(is_locked.wait(30))
        try:
            with self.assertNoLogs("django-q", "ERROR"):
                scheduler(broker=self.broker)
            # the transaction that has the lock is still open
            self.assertTrue(holder.is_alive())
            self.assertEqual(self.queued(), ["free"])
        finally:
            release.set()
            holder.join(30)

        scheduler(broker=self.broker)
        self.assertEqual(self.queued(), ["free", "locked"])
