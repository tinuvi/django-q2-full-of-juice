import asyncio
import contextvars
import multiprocessing
import threading
from datetime import timedelta
from multiprocessing import Value
from unittest.mock import patch

from django.db import OperationalError, connection, connections
from django.db.models.signals import pre_delete
from django.test import TransactionTestCase
from django.utils import timezone

from django_q.brokers import get_broker
from django_q.conf import Conf, logger
from django_q.models import OrmQ, Schedule, Task
from django_q.monitor import monitor
from django_q.pusher import pusher
from django_q.queues import Queue
from django_q.scheduler import scheduler
from django_q.signals import (
    post_execute,
    post_execute_in_worker,
    pre_enqueue,
    pre_execute,
)
from django_q.tasks import (
    arm_schedule,
    async_task,
    end_schedule,
    has_pending_run,
    schedule,
)
from django_q.worker import worker
from tests.test_schedule_names import NamesTestCase

ANSWERS = []


def end(secret=None):
    ANSWERS.append(end_schedule())


def end_and_fail():
    end()
    raise RuntimeError("after the request")


def end_and_take_too_long():
    end()
    threading.Event().wait(30)


def end_from_a_coroutine():
    async def ask():
        end()

    asyncio.run(ask())


def run_another_inline():
    async_task(f"{__name__}.end", sync=True)


def end_after_another_inline():
    async_task(f"{__name__}.do_nothing", sync=True)
    end()


def run_another_with_a_hook():
    async_task(f"{__name__}.do_nothing", sync=True, hook=f"{__name__}.hook")


def hook(task):
    end()


def end_from_a_thread():
    thread = threading.Thread(target=end)
    thread.start()
    thread.join()


def end_with_context():
    thread = threading.Thread(target=contextvars.copy_context().run, args=(end,))
    thread.start()
    thread.join()


def end_from_a_fork():
    context = multiprocessing.get_context("fork")
    answer = context.SimpleQueue()
    process = context.Process(target=lambda: answer.put(end_schedule()))
    process.start()
    ANSWERS.append(answer.get())
    process.join()


def end_and_lose_the_idle_connection():
    end()
    connection.ensure_connection()
    # as with CONN_MAX_AGE
    connection.close_at = None
    pid = connection.connection.info.backend_pid

    def terminate():
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
        connections.close_all()

    thread = threading.Thread(target=terminate)
    thread.start()
    thread.join()


def keep_the_context():
    ANSWERS.append(contextvars.copy_context())


def lose_the_connection_and_end():
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")
    except OperationalError:
        end()


def do_nothing():
    pass


def end_without_the_package(secret):
    end()
    secret.task.pop("schedule")


class Forgetful:
    def __init__(self, task):
        self.task = task


class EndScheduleTestCase(TransactionTestCase):
    def setUp(self):
        self.broker = get_broker()
        self.past = timezone.now() - timedelta(minutes=30)
        ANSWERS.clear()

    def daily(self, func, name="a", **fields):
        fields = {"schedule_type": Schedule.DAILY, "next_run": self.past, **fields}
        return schedule(f"{__name__}.{func}", name=name, **fields)

    def run_worker(self):
        """From the queue to the results still to be saved."""
        task_queue, result_queue, stop = Queue(), Queue(), threading.Event()
        stop.set()
        while self.broker.queue_size():
            pusher(task_queue, stop, broker=self.broker)
        task_queue.put("STOP")
        worker(task_queue, result_queue, Value("f", -1))
        result_queue.put("STOP")
        return result_queue

    def run_all(self):
        scheduler(broker=self.broker)
        monitor(self.run_worker(), broker=self.broker)


class EndScheduleTests(EndScheduleTestCase):
    def test_the_schedule_ends_when_the_task_succeeds(self):
        self.daily("end")
        other = self.daily("do_nothing", name="other")

        with self.assertLogs("django-q", "INFO") as logs:
            self.run_all()

        self.assertEqual(ANSWERS, [True])
        self.assertEqual(Schedule.objects.get(), other)
        self.assertIn(
            "INFO:django-q:Ended schedule [a], as its task asked", logs.output
        )
        self.assertEqual(Task.objects.filter(success=True).count(), 2)
        self.assertFalse(OrmQ.objects.exists())

    def test_one_without_a_name(self):
        self.daily("end", name=None)
        self.run_all()
        self.assertFalse(Schedule.objects.exists())

    def test_whatever_happens_to_the_result(self):
        for options in ({"save": False}, {"cached": 30}, {"ack_failure": True}):
            with self.subTest(options):
                self.daily("end", q_options=options)
                self.run_all()
                self.assertFalse(Schedule.objects.exists())

    def test_a_failure_does_not_end_it_until_a_new_attempt_succeeds(self):
        self.daily("end_and_fail")
        self.run_all()
        self.assertEqual(ANSWERS, [True])
        self.assertTrue(Schedule.objects.exists())

        # the same run, tried again
        OrmQ.objects.update(lock=self.past)
        with patch(f"{__name__}.end_and_fail", end):
            monitor(self.run_worker(), broker=self.broker)
        self.assertFalse(Schedule.objects.exists())

    def test_a_timeout_does_not_end_it(self):
        self.daily("end_and_take_too_long", q_options={"timeout": 1})
        self.run_all()
        self.assertEqual(ANSWERS, [True])
        self.assertTrue(Schedule.objects.exists())

    def test_from_a_coroutine(self):
        self.daily("end_from_a_coroutine")
        self.run_all()
        self.assertFalse(Schedule.objects.exists())

    def test_there_is_nothing_to_end_out_of_a_schedule(self):
        self.assertIs(end_schedule(), False)
        self.daily("do_nothing")
        async_task(f"{__name__}.end", group="a", task_name="a")
        monitor(self.run_worker(), broker=self.broker)
        self.assertEqual(ANSWERS, [False])
        self.assertTrue(Schedule.objects.exists())

    def test_a_task_run_inline_by_another_does_not_mix_with_it(self):
        self.daily("run_another_inline", name="a")
        self.daily("end_after_another_inline", name="b")
        self.run_all()
        self.assertEqual(ANSWERS, [False, True])
        self.assertEqual(Schedule.objects.get().name, "a")

    def test_a_schedule_armed_again_in_the_meantime_goes_on(self):
        for on_existing in ("keep", "replace", "earliest"):
            for armed_before in (False, True):
                with self.subTest(on_existing, armed_before=armed_before):
                    Schedule.objects.all().delete()
                    self.daily("end")
                    arm = {"name": "a", "on_existing": on_existing}
                    if armed_before:
                        arm_schedule(f"{__name__}.end", name="a")
                    scheduler(broker=self.broker)

                    armed, _ = arm_schedule(f"{__name__}.do_nothing", **arm)
                    monitor(self.run_worker(), broker=self.broker)

                    self.assertEqual(Schedule.objects.get(), armed)

    def test_a_new_schedule_with_the_same_name_goes_on(self):
        self.daily("end")
        scheduler(broker=self.broker)
        Schedule.objects.all().delete()
        new = self.daily("do_nothing")

        monitor(self.run_worker(), broker=self.broker)

        self.assertEqual(Schedule.objects.get(), new)

    def test_in_sync_mode_the_schedule_does_not_come_back(self):
        for schedule_type in (Schedule.DAILY, Schedule.ONCE):
            with self.subTest(schedule_type), patch.object(Conf, "SYNC", True):
                self.daily("end", schedule_type=schedule_type, repeats=3)
                with self.assertNoLogs("django-q", "ERROR"):
                    scheduler(broker=self.broker)
                self.assertFalse(Schedule.objects.exists())

    def test_inline_the_schedule_does_not_come_back(self):
        def make_it_inline(sender, task, **kwargs):
            task["sync"] = True

        with self.subTest("as a keyword"):
            self.daily("end", sync=True)
            scheduler(broker=self.broker)
            self.assertEqual(ANSWERS, [True])
            self.assertFalse(Schedule.objects.exists())

        with self.subTest("because of a receiver"):
            self.daily("end")
            pre_enqueue.connect(make_it_inline)
            self.addCleanup(pre_enqueue.disconnect, make_it_inline)
            scheduler(broker=self.broker)
            self.assertEqual(ANSWERS, [True, True])
            self.assertFalse(Schedule.objects.exists())

    def test_what_surrounds_an_inline_task_does_not_reach_the_outer_one(self):
        def receiver(sender, **kwargs):
            if kwargs["task"]["func"].endswith("do_nothing"):
                end()

        for signal in (pre_execute, post_execute_in_worker, post_execute):
            signal.connect(receiver)
            self.addCleanup(signal.disconnect, receiver)
        self.daily("run_another_with_a_hook")
        self.run_all()
        self.assertEqual(ANSWERS, [False] * 4)
        self.assertTrue(Schedule.objects.exists())

    def test_from_a_thread_only_with_the_context_of_the_task(self):
        for func, answer in (("end_from_a_thread", False), ("end_with_context", True)):
            with self.subTest(func):
                ANSWERS.clear()
                self.daily(func, name=func)
                self.run_all()
                self.assertEqual(ANSWERS, [answer])
                self.assertEqual(
                    Schedule.objects.filter(name=func).exists(), not answer
                )

    def test_not_from_a_process_that_the_task_forks(self):
        self.daily("end_from_a_fork")
        self.run_all()
        self.assertEqual(ANSWERS, [False])
        self.assertTrue(Schedule.objects.exists())

    def test_a_request_after_the_function_is_over_is_not_accepted(self):
        self.daily("keep_the_context")
        self.run_all()
        self.assertIs(ANSWERS.pop().run(end_schedule), False)
        self.assertTrue(Schedule.objects.exists())

    def test_a_receiver_can_have_a_schedule_key_of_its_own(self):
        values = iter(["nightly", None, 7, {"start": 1, "end": True}, ["a", "b", "c"]])

        def receiver(sender, task, **kwargs):
            task["schedule"] = next(values)

        pre_enqueue.connect(receiver)
        self.addCleanup(pre_enqueue.disconnect, receiver)
        for _ in range(5):
            async_task(f"{__name__}.end")
        monitor(self.run_worker(), broker=self.broker)
        self.assertEqual(ANSWERS, [False] * 5)
        self.assertEqual(Task.objects.filter(success=True).count(), 5)
        self.assertFalse(OrmQ.objects.exists())

    def test_it_is_over_before_the_result_leaves_the_worker(self):
        # what comes later can be lost, and with max_attempts nobody would ask again
        self.daily("end")
        scheduler(broker=self.broker)
        self.run_worker()
        self.assertFalse(Schedule.objects.exists())
        self.assertFalse(Task.objects.exists())
        self.assertTrue(OrmQ.objects.exists())

    def test_the_package_is_the_same_as_without_the_request(self):
        seen = []

        def receiver(sender, task, **kwargs):
            seen.append(task["schedule"])

        post_execute.connect(receiver)
        self.addCleanup(post_execute.disconnect, receiver)
        s = self.daily("end")
        self.run_all()
        self.assertEqual(seen, [{"id": s.pk, "name": "a", "revision": None}])

    def test_the_later_links_of_a_chain_do_not_know_the_schedule(self):
        seen = []

        def receiver(sender, task, **kwargs):
            seen.append((task["func"].rsplit(".")[-1], task.get("schedule")))

        pre_enqueue.connect(receiver)
        self.addCleanup(pre_enqueue.disconnect, receiver)
        s = self.daily(
            "do_nothing",
            schedule_type=Schedule.ONCE,
            q_options={"chain": [(f"{__name__}.end", ())]},
        )
        scheduler(broker=self.broker)
        self.assertTrue(has_pending_run("a"))
        monitor(self.run_worker(), broker=self.broker)

        # the second one is in the queue now
        self.assertEqual(self.broker.queue_size(), 1)
        self.assertFalse(has_pending_run("a"))
        origin = {"id": s.pk, "name": "a", "revision": None}
        self.assertEqual(seen, [("do_nothing", origin), ("end", None)])
        self.run_worker()
        self.assertEqual(ANSWERS, [False])

    def test_runs_that_were_already_queued(self):
        self.daily("end", next_run=self.past - timedelta(days=2))
        for _ in range(3):
            scheduler(broker=self.broker)
        with self.assertLogs("django-q", "INFO") as logs:
            monitor(self.run_worker(), broker=self.broker)
        # they run, and there is nothing left to end
        self.assertEqual(ANSWERS, [True] * 3)
        self.assertEqual(Task.objects.filter(success=True).count(), 3)
        about_it = [line for line in logs.output if "chedule [a]" in line]
        self.assertEqual(
            about_it, ["INFO:django-q:Ended schedule [a], as its task asked"]
        )

    def test_an_error_is_only_logged(self):
        self.daily("end", secret="personal")
        self.daily("do_nothing", name="b")
        with (
            patch.object(Schedule, "delete", side_effect=RuntimeError("personal")),
            self.assertLogs("django-q", "ERROR") as logs,
        ):
            self.run_all()
        (record,) = logs.records
        self.assertRegex(
            record.getMessage(), r"^Could not end schedule \[a\]: RuntimeError\n  File"
        )
        self.assertNotIn("personal", record.getMessage())
        self.assertIsNone(record.exc_info)
        # both succeeded, were saved and taken out of the queue
        self.assertEqual(Task.objects.filter(success=True).count(), 2)
        self.assertFalse(OrmQ.objects.exists())

    def test_a_deletion_that_takes_too_long(self):
        def receiver(sender, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(30)")

        pre_delete.connect(receiver, sender=Schedule)
        self.addCleanup(pre_delete.disconnect, receiver, sender=Schedule)
        self.daily("end")
        with (
            patch("django_q.scheduler.WAIT", 0.1),
            self.assertLogs("django-q", "ERROR") as logs,
        ):
            self.run_all()
        self.assertIn("Could not end schedule [a]: ", logs.output[0])
        self.assertIn("QueryCanceled", logs.output[0])
        self.assertTrue(Task.objects.get().success)
        self.assertTrue(Schedule.objects.exists())

    def test_not_even_an_error_of_the_log_makes_the_task_fail(self):
        self.daily("end")
        info = logger.info

        def fail(message, *args, **kwargs):
            if message.startswith("Ended schedule"):
                raise RuntimeError
            info(message, *args, **kwargs)

        with patch.object(logger, "info", fail):
            self.run_all()
        self.assertTrue(Task.objects.get().success)

    def test_a_receiver_that_changes_the_package_while_the_function_runs(self):
        def receiver(sender, task, **kwargs):
            # the function is called with the arguments of the package
            task["kwargs"]["secret"] = Forgetful(task)

        pre_execute.connect(receiver)
        self.addCleanup(pre_execute.disconnect, receiver)
        self.daily("end_without_the_package")
        self.run_all()
        self.assertTrue(Task.objects.get().success)
        self.assertFalse(Schedule.objects.exists())

    def test_a_connection_that_was_lost_while_the_function_ran(self):
        for func in ("lose_the_connection_and_end", "end_and_lose_the_idle_connection"):
            with self.subTest(func):
                self.daily(func)
                with self.assertNoLogs("django-q", "ERROR"):
                    self.run_all()
                self.assertFalse(Schedule.objects.exists())


class EndWhileOthersWorkTests(EndScheduleTestCase, NamesTestCase):
    """The schedule is locked by another transaction when its run ends."""

    def setUp(self):
        NamesTestCase.setUp(self)
        EndScheduleTestCase.setUp(self)

    def lock(self, **kwargs):
        return self.transaction(
            lambda: Schedule.objects.select_for_update().get(name="a").pk, **kwargs
        ).wait()

    def arm(self, **kwargs):
        return self.transaction(
            lambda: arm_schedule(f"{__name__}.end", name="a"), **kwargs
        ).wait()

    def queue_a_run(self):
        self.daily("end")
        scheduler(broker=self.broker)

    def end_after(self, other):
        """The other transaction ends once the worker is waiting for it."""
        with patch("django_q.scheduler.WAIT", 20):
            mine = self.transaction(self.run_worker, atomic=False).wait_until_blocked()
            self.assertTrue(Schedule.objects.exists())
            other.commit()
            mine.wait().commit()
        self.assertIsNone(mine.error)
        self.assertEqual(ANSWERS, [True])

    def test_it_waits_for_the_other_one(self):
        self.queue_a_run()
        self.end_after(self.lock())
        self.assertFalse(Schedule.objects.exists())

    def test_who_arms_it_wins_even_before_the_commit(self):
        self.queue_a_run()
        with self.assertLogs("django-q", "INFO") as logs:
            self.end_after(self.arm())
        self.assertEqual(Schedule.objects.get().revision, 1)
        self.assertIn(
            "INFO:django-q:Schedule [a] goes on, as it was armed again after this run "
            "was created",
            logs.output,
        )

    def test_it_ends_when_who_was_arming_it_gives_up(self):
        self.queue_a_run()
        self.end_after(self.arm(rollback=True))
        self.assertFalse(Schedule.objects.exists())

    def test_who_arms_it_while_it_is_being_deleted_gets_a_new_one(self):
        self.queue_a_run()
        deleted, may_commit = threading.Event(), threading.Event()
        delete = Schedule.delete

        def delete_and_wait(s, *args, **kwargs):
            delete(s, *args, **kwargs)
            deleted.set()
            assert may_commit.wait(30)

        with patch.object(Schedule, "delete", delete_and_wait):
            mine = self.transaction(self.run_worker, atomic=False)
            self.assertTrue(deleted.wait(30))
            other = self.transaction(
                lambda: arm_schedule(f"{__name__}.end", name="a")
            ).wait_until_blocked()
            may_commit.set()
            mine.wait().commit()
        other.wait().commit()

        armed, outcome = other.result
        self.assertEqual(outcome, "created")
        self.assertEqual(Schedule.objects.get(), armed)

    def test_the_limit_is_for_all_those_ahead_together(self):
        """For the database, each one of them is a lock of its own to wait for."""
        self.queue_a_run()

        def refer():
            # what the database does for a foreign key to it
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 FROM django_q_schedule FOR KEY SHARE")

        ahead = [self.transaction(refer).wait() for _ in range(5)]
        with (
            patch("django_q.scheduler.WAIT", 0.6),
            self.assertLogs("django-q", "WARNING") as logs,
        ):
            mine = self.transaction(self.run_worker, atomic=False).wait_until_blocked()
            for other in ahead:
                # less than the limit
                mine.done.wait(0.4)
                other.commit()
            mine.wait().commit()
        self.assertIn("Could not end schedule [a]: it is locked", logs.output[0])
        self.assertTrue(Schedule.objects.exists())

    def test_the_commit_does_not_wait_either(self):
        """For a deferred foreign key it is there that the database looks for it."""

        def execute(statement):
            with connection.cursor() as cursor:
                cursor.execute(statement)

        execute(
            "CREATE TABLE refers (schedule_id int REFERENCES django_q_schedule "
            "DEFERRABLE INITIALLY DEFERRED)"
        )
        self.addCleanup(execute, "DROP TABLE refers")
        self.queue_a_run()
        execute("INSERT INTO refers SELECT id FROM django_q_schedule")
        other = self.transaction(lambda: execute("DELETE FROM refers")).wait()
        with (
            patch("django_q.scheduler.WAIT", 0.1),
            self.assertLogs("django-q", "ERROR") as logs,
        ):
            mine = self.transaction(self.run_worker, atomic=False)
            self.assertTrue(mine.done.wait(10))
        other.commit()
        mine.commit()
        self.assertIsNone(mine.error)
        self.assertIn("Could not end schedule [a]: ", logs.output[0])
        self.assertTrue(Schedule.objects.exists())

    def test_it_does_not_wait_forever(self):
        self.queue_a_run()
        async_task(f"{__name__}.do_nothing")
        self.lock()
        with (
            patch("django_q.scheduler.WAIT", 0.1),
            self.assertLogs("django-q", "WARNING") as logs,
        ):
            monitor(self.run_worker(), broker=self.broker)
        self.assertEqual(
            logs.output,
            [
                "WARNING:django-q:Could not end schedule [a]: it is locked by another "
                "transaction. Its next run, if any, can ask again"
            ],
        )
        self.assertTrue(Schedule.objects.exists())
        self.assertEqual(Task.objects.filter(success=True).count(), 2)
        self.assertFalse(OrmQ.objects.exists())
