"""
`pre_enqueue` and `post_enqueue` bracket every call to `async_task`.

An observer opens something on the first and closes it on the second, so the
second has to come once for every first: when the task is queued, when it runs
inline in sync mode, and when the attempt fails.
"""

import asyncio
import contextlib
import functools
import gc
import logging
import sys
import threading
import traceback
import types
import weakref
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

import django_q.admin
from django_q.brokers import get_broker
from django_q.conf import Conf
from django_q.exceptions import TimeoutException
from django_q.humanhash import uuid
from django_q.models import Failure, OrmQ, Schedule, Task
from django_q.monitor import save_cached, save_task
from django_q.scheduler import scheduler
from django_q.signals import (
    post_chain_progress,
    post_enqueue,
    post_execute,
    pre_chain_progress,
    pre_enqueue,
    pre_execute,
)
from django_q.signing import SignedPackage
from django_q.tasks import (
    AsyncTask,
    Chain,
    Iter,
    async_chain,
    async_iter,
    async_task,
    schedule,
)
from tests.tasks import TaskError


class QueueIsGone(Exception):
    pass


class Interruption(BaseException):
    """Stands for what is not an `Exception`: a timeout raised into the thread."""


class DispatchBroke(Exception):
    """Stands for whatever `send_robust` itself may raise."""


def get_interrupted(by):
    """A task that does not get to its end."""
    raise by("the task was interrupted")


class EnqueueSignalsTestCase(TransactionTestCase):
    # where an attempt to queue a task can fail
    LANDINGS = (
        "a pre_enqueue receiver",
        "the signing",
        "the broker",
        "the inline run",
    )

    def setUp(self):
        self.broker = get_broker("enqueue_signals_test")
        # what each signal sent, in the order it arrived
        self.events = []
        self.sent = []
        self.keys = []
        self.tracebacks = []
        self.threads = []
        self.listen(pre_enqueue, self.on_pre_enqueue)
        self.listen(post_enqueue, self.on_post_enqueue)

    def listen(self, signal, receiver):
        signal.connect(receiver, weak=False)
        self.addCleanup(signal.disconnect, receiver)

    def on_pre_enqueue(self, **kwargs):
        self.record("pre_enqueue", kwargs)

    def on_post_enqueue(self, **kwargs):
        self.record("post_enqueue", kwargs)

    def record(self, name, kwargs):
        self.events.append((name, kwargs["task"]["id"]))
        self.sent.append(kwargs)
        self.keys.append(set(kwargs["task"]))
        # the traceback the failure has while the signal is being sent
        exc_info = kwargs.get("exc_info")
        self.tracebacks.append(exc_info[1].__traceback__ if exc_info else None)
        self.threads.append(threading.get_ident())

    def forget(self):
        """Drops what the signals sent so far."""
        for kept in (self.events, self.sent, self.keys, self.tracebacks):
            kept.clear()

    @contextlib.contextmanager
    def failing_in(self, landing, failure):
        """Makes an attempt raise `failure` at one of the `LANDINGS`."""

        # a function and not a mock, which would keep what it was called with
        def fail(*args, **kwargs):
            raise failure

        targets = {
            "a pre_enqueue receiver": lambda: self.receiving(pre_enqueue, fail),
            "the signing": lambda: patch.object(SignedPackage, "dumps", fail),
            "the broker": lambda: patch.object(self.broker, "enqueue", fail),
            "the inline run": lambda: patch("django_q.tasks._sync", fail),
        }
        with targets[landing]():
            yield

    def enqueue_that_fails_in(self, landing, failure):
        """Returns what reached the caller, traceback included."""
        options = {"sync": True} if landing == "the inline run" else {}
        with self.failing_in(landing, failure):
            try:
                async_task("math.copysign", 1, -1, broker=self.broker, **options)
            except BaseException as raised:
                return raised
        self.fail(f"nothing reached the caller from {landing}")

    def assert_frame_of_async_task_kept_nothing_of(self, raised):
        """
        The traceback refers to the frame of `async_task`. A local of that
        frame that refers to the failure closes a cycle.
        """
        entry = raised.__traceback__
        while entry.tb_frame.f_code is not async_task.__code__:
            entry = entry.tb_next
        kept = [
            name
            for name, value in entry.tb_frame.f_locals.items()
            if value is raised
            or (isinstance(value, (tuple, list)) and any(v is raised for v in value))
        ]
        self.assertEqual(kept, [])

    @contextlib.contextmanager
    def receiving(self, signal, receiver):
        """Connects a receiver for the length of a block."""
        signal.connect(receiver, weak=False)
        try:
            yield
        finally:
            signal.disconnect(receiver)

    def names(self):
        return [name for name, _ in self.events]

    def exc_info_of_the_last_pair(self):
        """
        Checks that the last signal is the post_enqueue of the task of the last
        pre_enqueue, sent the way it is documented, and returns its `exc_info`.
        """
        self.assertEqual(self.events[-1][0], "post_enqueue")
        before, after = self.sent[-2:]
        self.assertIs(before["signal"], pre_enqueue)
        self.assertEqual(set(after), {"signal", "sender", "task", "exc_info"})
        self.assertIs(after["signal"], post_enqueue)
        self.assertEqual(after["sender"], "django_q")
        self.assertIs(after["task"], before["task"])
        # nothing was added to the task in between
        self.assertEqual(self.keys[-1], self.keys[-2])
        return after["exc_info"]

    def assert_went_through(self):
        self.assertIsNone(self.exc_info_of_the_last_pair())

    def assert_reported(self, raised, exc_type):
        """The last pair carries the exception the caller got."""
        exc_info = self.exc_info_of_the_last_pair()
        self.assertIsInstance(exc_info, tuple)
        self.assertEqual(len(exc_info), 3)
        self.assertIs(exc_info[0], exc_type)
        self.assertIs(exc_info[1], raised)
        self.assertIsInstance(exc_info[2], types.TracebackType)
        # the traceback of the failure, which starts in async_task
        self.assertIs(exc_info[2], self.tracebacks[-1])
        self.assertIs(exc_info[2].tb_frame.f_code, async_task.__code__)

    def follow(self, signal, name):
        """Adds another signal to `self.events`."""

        def receiver(sender, task, **kwargs):
            self.assertEqual(sender, "django_q")
            self.events.append((name, task["id"]))

        self.listen(signal, receiver)

    def queued_tasks(self):
        return [SignedPackage.loads(row.payload) for row in OrmQ.objects.all()]

    def finished_task(self, **extra):
        """A task as the monitor gets it from a worker."""
        name, task_id = uuid()
        return {
            "id": task_id,
            "name": name,
            "func": "math.copysign",
            "args": (1, -1),
            "kwargs": {},
            "started": timezone.now(),
            "stopped": timezone.now(),
            "success": True,
            "result": -1.0,
            **extra,
        }


class QueuedTaskTests(EnqueueSignalsTestCase):
    def test_fires_once_after_the_task_is_in_the_queue(self):
        queue_sizes = []
        self.listen(pre_enqueue, lambda **kw: queue_sizes.append(OrmQ.objects.count()))
        self.listen(post_enqueue, lambda **kw: queue_sizes.append(OrmQ.objects.count()))

        task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual(
            self.events, [("pre_enqueue", task_id), ("post_enqueue", task_id)]
        )
        self.assertEqual(queue_sizes, [0, 1])

    def test_carries_the_task_pre_enqueue_received_and_no_failure(self):
        async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual(len(self.sent), 2)
        self.assert_went_through()

    def test_fires_when_nothing_listens_to_pre_enqueue(self):
        pre_enqueue.disconnect(self.on_pre_enqueue)

        task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual(self.events, [("post_enqueue", task_id)])

    def test_pre_enqueue_is_sent_as_before(self):
        async_task("math.copysign", 1, -1, broker=self.broker)

        before = self.sent[0]
        self.assertEqual(set(before), {"signal", "sender", "task"})
        self.assertIs(before["signal"], pre_enqueue)
        self.assertEqual(before["sender"], "django_q")

    def test_adds_no_key_to_the_task(self):
        keys = []
        self.listen(pre_enqueue, lambda task, **kw: keys.append(set(task)))
        self.listen(post_enqueue, lambda task, **kw: keys.append(set(task)))

        async_task("math.copysign", 1, -1, broker=self.broker)

        expected = {"id", "name", "func", "args", "kwargs", "started"}
        self.assertEqual(keys, [expected, expected])
        (queued,) = self.queued_tasks()
        self.assertEqual(set(queued), expected)

    def test_what_a_pre_enqueue_receiver_wrote_is_queued_and_seen_afterwards(self):
        def stamp(task, **kwargs):
            task["stamped_by_observer"] = "before the signing"

        self.listen(pre_enqueue, stamp)

        async_task("math.copysign", 1, -1, broker=self.broker)

        (queued,) = self.queued_tasks()
        self.assertEqual(queued["stamped_by_observer"], "before the signing")
        self.assertEqual(
            self.sent[-1]["task"]["stamped_by_observer"], "before the signing"
        )

    def test_reports_no_failure_when_queued_while_the_caller_handles_another(self):
        try:
            raise KeyError("the caller recovers from this by queueing a task")
        except KeyError:
            async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertIsNone(self.sent[-1]["exc_info"])

    def test_receivers_are_called_in_the_thread_that_queues(self):
        queued_from = []

        def queue():
            queued_from.append(threading.get_ident())
            try:
                async_task("math.copysign", 1, -1, broker=self.broker)
            finally:
                connection.close()

        thread = threading.Thread(target=queue)
        thread.start()
        thread.join()

        self.assertNotEqual(queued_from, [threading.get_ident()])
        self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
        self.assertEqual(self.threads, queued_from * 2)

    def test_receiver_that_queues_a_task_gets_a_pair_for_that_one_too(self):
        follow_ups = []

        def queue_a_follow_up(task, **kwargs):
            # not for the follow-up itself: that would never end
            if task["func"] == "math.copysign":
                follow_ups.append(async_task("math.floor", 1.5, broker=self.broker))

        self.listen(post_enqueue, queue_a_follow_up)

        first = async_task("math.copysign", 1, -1, broker=self.broker)

        (follow_up,) = follow_ups
        self.assertEqual(
            self.events,
            [
                ("pre_enqueue", first),
                ("post_enqueue", first),
                ("pre_enqueue", follow_up),
                ("post_enqueue", follow_up),
            ],
        )
        self.assertEqual(
            {task["id"] for task in self.queued_tasks()}, {first, follow_up}
        )

    def test_what_a_post_enqueue_receiver_writes_does_not_change_the_result(self):
        def rewrite(task, **kwargs):
            task["id"] = "rewritten by an observer"

        self.listen(post_enqueue, rewrite)

        task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        (queued,) = self.queued_tasks()
        self.assertEqual(task_id, queued["id"])

    def test_logs_the_enqueue_as_it_did_before_the_signal_existed(self):
        with self.assertLogs("django-q", level="DEBUG") as logs:
            task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        (row,) = OrmQ.objects.all()
        (queued,) = self.queued_tasks()
        self.assertEqual(
            [(record.levelname, record.getMessage()) for record in logs.records],
            [
                ("INFO", f"Enqueued [{self.broker.list_key}] {row.pk}"),
                ("DEBUG", f"Pushed {(queued['name'], task_id)}"),
            ],
        )

    def test_sends_neither_signal_when_it_fails_before_pre_enqueue(self):
        with patch("django_q.tasks.get_broker", side_effect=QueueIsGone):
            with self.assertRaises(QueueIsGone):
                async_task("math.copysign", 1, -1)

        self.assertEqual(self.events, [])


class FailedEnqueueTests(EnqueueSignalsTestCase):
    def test_reports_a_broker_that_fails_and_lets_the_caller_see_it(self):
        failure = QueueIsGone("no database to write the task to")

        with patch.object(self.broker, "enqueue", side_effect=failure):
            with self.assertRaises(QueueIsGone) as raised:
                async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertIs(raised.exception, failure)
        self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
        self.assert_reported(failure, QueueIsGone)
        self.assertEqual(self.queued_tasks(), [])

    def test_reports_a_task_that_can_not_be_signed(self):
        not_picklable = threading.Lock()

        with self.assertRaises(TypeError) as raised:
            async_task("math.copysign", not_picklable, broker=self.broker)

        self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
        self.assert_reported(raised.exception, TypeError)
        self.assertEqual(self.queued_tasks(), [])

    def test_reports_a_pre_enqueue_receiver_that_fails(self):
        failure = ValueError("an observer refused the task")
        told_before = []

        def refuse(**kwargs):
            raise failure

        # a receiver that raises keeps the ones after it from being called
        self.listen(pre_enqueue, refuse)
        self.listen(pre_enqueue, lambda task, **kw: told_before.append(task["id"]))

        with self.assertRaises(ValueError) as raised:
            async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertIs(raised.exception, failure)
        self.assert_reported(failure, ValueError)
        self.assertEqual(self.events.count(self.events[-1]), 1)
        self.assertEqual(told_before, [])
        self.assertEqual(self.queued_tasks(), [])

    def test_reports_whatever_ends_the_attempt_wherever_it_lands(self):
        kinds = (
            QueueIsGone,
            # what is not an Exception ends the attempt just the same
            Interruption,
            # how a worker stops a task that takes too long, and such a task
            # can be queueing another one when it is stopped
            TimeoutException,
            KeyboardInterrupt,
            SystemExit,
            GeneratorExit,
        )
        for landing in self.LANDINGS:
            for kind in kinds:
                with self.subTest(landing=landing, kind=kind.__name__):
                    self.forget()
                    failure = kind("it ended here")

                    raised = self.enqueue_that_fails_in(landing, failure)

                    self.assertIs(raised, failure)
                    self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
                    self.assert_reported(failure, kind)
                    self.assertEqual(self.queued_tasks(), [])
                    # it reached the caller as it was raised
                    self.assertEqual(failure.args, ("it ended here",))
                    self.assertIsNone(failure.__cause__)
                    self.assertIsNone(failure.__context__)
                    self.assertFalse(failure.__suppress_context__)
                    self.assertFalse(hasattr(failure, "__notes__"))
                    self.assert_frame_of_async_task_kept_nothing_of(failure)

    def test_reports_an_interrupt_that_lands_after_the_broker_took_the_task(self):
        # the first thing async_task does once the task is in the queue
        with patch("django_q.tasks.logger.info", side_effect=Interruption):
            with self.assertRaises(Interruption) as raised:
                async_task("math.copysign", 1, -1, broker=self.broker)

        self.assert_reported(raised.exception, Interruption)
        self.assertEqual(len(self.queued_tasks()), 1)

    def test_keeps_the_failure_before_the_thread_can_be_interrupted(self):
        """
        A signal handler that raises, which is how a worker stops a task that
        takes too long, runs where the interpreter looks for pending signals:
        when a call returns and when a loop jumps back. If `async_task` gets to
        one of these before it kept the failure for the signal, an enqueue that
        failed can be reported as one that went through.
        """
        for kind in (QueueIsGone, Interruption):
            with self.subTest(kind=kind.__name__):
                failure = kind("it ended here")

                kept = self.kept_where_async_task_can_first_be_interrupted(failure)

                self.assertIsInstance(kept, tuple)
                self.assertIs(kept[1], failure)

    def kept_where_async_task_can_first_be_interrupted(self, failure):
        """
        Fails an enqueue in the broker and returns what `async_task` holds in
        `exc_info` at its first call, or jump backwards, after that.
        """
        monitoring = sys.monitoring
        code = async_task.__code__
        failed = []
        kept = []

        def enqueue(pack):
            failed.append(True)
            raise failure

        def look(frame):
            if failed and not kept:
                kept.append(frame.f_locals["exc_info"])

        def on_call(code, offset, called, first_argument):
            look(sys._getframe(1))

        def on_jump(code, offset, destination):
            if destination < offset:
                look(sys._getframe(1))

        watched = {monitoring.events.CALL: on_call, monitoring.events.JUMP: on_jump}
        tool = next(i for i in range(6) if monitoring.get_tool(i) is None)
        monitoring.use_tool_id(tool, "enqueue signals tests")
        try:
            for event, callback in watched.items():
                monitoring.register_callback(tool, event, callback)
            monitoring.set_local_events(
                tool, code, monitoring.events.CALL | monitoring.events.JUMP
            )
            with patch.object(self.broker, "enqueue", enqueue):
                with self.assertRaises(type(failure)):
                    async_task("math.copysign", 1, -1, broker=self.broker)
        finally:
            monitoring.set_local_events(tool, code, monitoring.events.NO_EVENTS)
            for event in watched:
                monitoring.register_callback(tool, event, None)
            monitoring.free_tool_id(tool)
        return kept[0]

    def test_caller_sees_the_failure_exactly_as_it_was_raised(self):
        def enqueue(pack):
            try:
                raise ConnectionError("the connection dropped")
            except ConnectionError:
                raise QueueIsGone("no database to write the task to")

        self.broker.enqueue = enqueue

        try:
            async_task("math.copysign", 1, -1, broker=self.broker)
        except QueueIsGone as raised:
            seen_by_the_caller = raised.__traceback__
            went_through = [
                frame.name for frame in traceback.extract_tb(seen_by_the_caller)
            ]
            context, cause = raised.__context__, raised.__cause__
            args, notes = raised.args, getattr(raised, "__notes__", None)
        else:
            self.fail("the failure of the broker did not reach the caller")

        # one entry per frame: it was passed on, not raised a second time
        self.assertEqual(went_through, [self._testMethodName, "async_task", "enqueue"])
        self.assertIsInstance(context, ConnectionError)
        self.assertIsNone(cause)
        self.assertEqual(args, ("no database to write the task to",))
        self.assertIsNone(notes)
        # the receivers got that same traceback, from async_task inwards
        self.assertIs(self.sent[-1]["exc_info"][2], seen_by_the_caller.tb_next)

    def test_keeps_no_reference_to_the_failure(self):
        """
        The traceback refers to the frame of `async_task`. If that frame kept
        the failure, only the garbage collector could free the two, together
        with everything the frames of the caller hold.
        """

        def enqueue(pack):
            raise QueueIsGone

        self.broker.enqueue = enqueue
        gc.collect()
        gc.disable()
        self.addCleanup(gc.enable)

        try:
            async_task("math.copysign", 1, -1, broker=self.broker)
        except QueueIsGone as raised:
            failure = weakref.ref(raised)
        # the receivers of this test keep the failure too
        self.sent.clear()

        self.assertIsNone(failure())

    def test_keeps_no_reference_to_the_failure_when_a_receiver_is_interrupted(self):
        def enqueue(pack):
            raise QueueIsGone

        def interrupt(**kwargs):
            raise Interruption

        self.broker.enqueue = enqueue
        self.listen(post_enqueue, interrupt)
        gc.collect()
        gc.disable()
        self.addCleanup(gc.enable)

        try:
            async_task("math.copysign", 1, -1, broker=self.broker)
        except Interruption as raised:
            failure = weakref.ref(raised.__context__)
        self.sent.clear()

        self.assertIsNone(failure())


class FailingReceiverTests(EnqueueSignalsTestCase):
    def setUp(self):
        super().setUp()

        def fail(**kwargs):
            raise RuntimeError("an observer broke")

        self.told_after_the_failing_receiver = []
        self.listen(post_enqueue, fail)
        self.listen(
            post_enqueue,
            lambda task, **kw: self.told_after_the_failing_receiver.append(task["id"]),
        )

    def test_queued_task_is_not_turned_into_an_error(self):
        with self.assertLogs("django.dispatch", level="ERROR") as logs:
            task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual([task["id"] for task in self.queued_tasks()], [task_id])
        self.assertEqual(self.told_after_the_failing_receiver, [task_id])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("an observer broke", logs.output[0])

    def test_failure_of_the_enqueue_is_not_replaced_wherever_it_lands(self):
        for landing in self.LANDINGS:
            with self.subTest(landing=landing):
                self.told_after_the_failing_receiver.clear()
                failure = QueueIsGone("no database to write the task to")

                with self.assertLogs("django.dispatch", level="ERROR"):
                    raised = self.enqueue_that_fails_in(landing, failure)

                self.assertIs(raised, failure)
                self.assertEqual(len(self.told_after_the_failing_receiver), 1)

    def test_task_that_ran_inline_is_not_turned_into_an_error(self):
        with self.assertLogs("django.dispatch", level="ERROR"):
            task_id = async_task("tests.tasks.multiply", 2, 3, sync=True)

        self.assertEqual(Task.objects.get(id=task_id).result, 6)
        self.assertEqual(self.told_after_the_failing_receiver, [task_id])


class BrokenDispatchTests(EnqueueSignalsTestCase):
    """
    `send_robust` contains what a receiver raises and can still raise itself.
    That is no more the business of whoever queues a task than a receiver that
    fails: `async_task` logs it and goes on.
    """

    def break_the_dispatch(self):
        # a function and not a mock, which would keep what it was called with
        def send_robust(**kwargs):
            raise DispatchBroke("the dispatch broke")

        broken = patch.object(post_enqueue, "send_robust", send_robust)
        broken.start()
        self.addCleanup(broken.stop)

    def silence_the_logs(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def assert_logged_the_broken_dispatch(self, logs):
        (record,) = logs.records
        self.assertEqual(record.name, "django-q")
        self.assertEqual(record.levelname, "ERROR")
        self.assertEqual(record.getMessage(), "Could not send post_enqueue")
        self.assertEqual(str(record.exc_info[1]), "the dispatch broke")

    def test_queued_task_is_not_turned_into_an_error(self):
        self.break_the_dispatch()

        with self.assertLogs("django-q", level="ERROR") as logs:
            task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual([task["id"] for task in self.queued_tasks()], [task_id])
        self.assert_logged_the_broken_dispatch(logs)

    def test_task_that_ran_inline_is_not_turned_into_an_error(self):
        self.break_the_dispatch()

        with self.assertLogs("django-q", level="ERROR") as logs:
            task_id = async_task("tests.tasks.multiply", 2, 3, sync=True)

        self.assertEqual(Task.objects.get(id=task_id).result, 6)
        self.assert_logged_the_broken_dispatch(logs)

    def test_failure_of_the_enqueue_is_not_replaced_wherever_it_lands(self):
        self.break_the_dispatch()

        for landing in self.LANDINGS:
            with self.subTest(landing=landing):
                failure = QueueIsGone("no database to write the task to")

                with self.assertLogs("django-q", level="ERROR") as logs:
                    raised = self.enqueue_that_fails_in(landing, failure)

                self.assertIs(raised, failure)
                self.assertIsNone(raised.__context__)
                self.assert_logged_the_broken_dispatch(logs)

    def test_keeps_no_reference_to_the_failure_of_the_enqueue(self):
        def enqueue(pack):
            raise QueueIsGone

        self.broker.enqueue = enqueue
        self.break_the_dispatch()
        # a log record would keep the failure of the dispatch, and with it the
        # one of the enqueue, which is its __context__
        self.silence_the_logs()
        gc.collect()
        gc.disable()
        self.addCleanup(gc.enable)

        try:
            async_task("math.copysign", 1, -1, broker=self.broker)
        except QueueIsGone as raised:
            failure = weakref.ref(raised)
        self.sent.clear()

        self.assertIsNone(failure())

    def test_failing_receiver_that_django_can_not_name_in_its_log(self):
        def fail(reason, **kwargs):
            raise RuntimeError(reason)

        # Django reads __qualname__ to log a receiver that failed, and a
        # partial object has none
        self.listen(post_enqueue, functools.partial(fail, "an observer broke"))
        self.silence_the_logs()

        task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual([task["id"] for task in self.queued_tasks()], [task_id])

    def test_async_receiver_where_an_event_loop_is_running(self):
        async def observer(**kwargs):
            pass

        async def queue():
            # Django runs an async receiver through async_to_sync, which
            # refuses to start in the thread of a running event loop
            return async_task("math.copysign", 1, -1, broker=self.broker)

        self.listen(post_enqueue, observer)
        self.silence_the_logs()

        # the database can not be used from the thread of an event loop either
        with patch.object(self.broker, "enqueue", return_value=1):
            task_id = asyncio.run(queue())

        self.assertEqual(
            self.events, [("pre_enqueue", task_id), ("post_enqueue", task_id)]
        )


class InterruptedReceiverTests(EnqueueSignalsTestCase):
    """
    `send_robust` contains `Exception` and nothing else. What is not one gets
    through when it is raised by, or into, a receiver of `post_enqueue`. The
    documentation says so; these tests keep it from changing unnoticed.
    """

    def setUp(self):
        super().setUp()

        def interrupt(**kwargs):
            raise Interruption

        self.told_after_the_interrupted_receiver = []
        self.listen(post_enqueue, interrupt)
        self.listen(
            post_enqueue,
            lambda task, **kw: self.told_after_the_interrupted_receiver.append(
                task["id"]
            ),
        )

    def test_reaches_the_caller_although_the_task_is_queued(self):
        with self.assertRaises(Interruption):
            async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual(len(self.queued_tasks()), 1)

    def test_takes_the_place_of_the_failure_of_the_enqueue(self):
        failure = QueueIsGone("no database to write the task to")

        with patch.object(self.broker, "enqueue", side_effect=failure):
            with self.assertRaises(Interruption) as raised:
                async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertIs(raised.exception.__context__, failure)

    def test_receivers_after_the_interrupted_one_are_not_called(self):
        with self.assertRaises(Interruption):
            async_task("math.copysign", 1, -1, broker=self.broker)

        # the one of the test case is connected before, the other one after
        self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
        self.assertEqual(self.told_after_the_interrupted_receiver, [])


class SyncTaskTests(EnqueueSignalsTestCase):
    def setUp(self):
        super().setUp()
        self.follow(pre_execute, "pre_execute")
        self.follow(post_execute, "post_execute")

    def test_fires_after_the_task_ran_inline(self):
        task_id = async_task("tests.tasks.multiply", 2, 3, sync=True)

        self.assertEqual(
            self.events,
            [
                ("pre_enqueue", task_id),
                ("pre_execute", task_id),
                ("post_execute", task_id),
                ("post_enqueue", task_id),
            ],
        )
        self.assert_went_through()
        self.assertEqual(Task.objects.get(id=task_id).result, 6)

    def test_reports_no_failure_when_it_ran_inline_while_the_caller_handles_another(
        self,
    ):
        try:
            raise KeyError("the caller recovers from this by running a task")
        except KeyError:
            async_task("tests.tasks.multiply", 2, 3, sync=True)

        self.assert_went_through()

    def test_pre_enqueue_receiver_can_still_make_the_task_run_inline(self):
        def run_inline(task, **kwargs):
            task["sync"] = True

        self.listen(pre_enqueue, run_inline)

        task_id = async_task("tests.tasks.multiply", 2, 3, broker=self.broker)

        self.assertEqual(Task.objects.get(id=task_id).result, 6)
        self.assertEqual(self.queued_tasks(), [])
        self.assertIsNone(self.sent[-1]["exc_info"])

    def test_carries_the_task_as_it_was_queued_and_not_its_outcome(self):
        async_task("tests.tasks.multiply", 2, 3, sync=True)

        before, after = self.sent
        self.assertIs(after["task"], before["task"])
        self.assertNotIn("result", after["task"])
        self.assertNotIn("success", after["task"])

    def test_reports_the_failure_of_the_task_that_ran_inline(self):
        with self.assertRaises(TaskError) as raised:
            async_task("tests.tasks.raise_exception", sync=True)

        self.assertEqual(
            [name for name, _ in self.events],
            ["pre_enqueue", "pre_execute", "post_enqueue"],
        )
        self.assert_reported(raised.exception, TaskError)

    def test_reports_an_interrupt_of_the_task_that_ran_inline(self):
        for interruption in (Interruption, KeyboardInterrupt, TimeoutException):
            with self.subTest(interruption=interruption.__name__):
                with self.assertRaises(interruption) as raised:
                    async_task(get_interrupted, interruption, sync=True)

                self.assert_reported(raised.exception, interruption)

    def test_failure_of_a_later_link_of_an_inline_chain_is_reported_for_the_first(self):
        with self.assertRaises(TaskError) as raised:
            async_chain(["tests.tasks.hello", "tests.tasks.raise_exception"], sync=True)

        enqueues = [event for event in self.events if "enqueue" in event[0]]
        first, second = enqueues[0][1], enqueues[1][1]
        self.assertEqual(
            enqueues,
            [
                ("pre_enqueue", first),
                ("pre_enqueue", second),
                ("post_enqueue", second),
                ("post_enqueue", first),
            ],
        )
        of_the_second, of_the_first = self.sent[-2], self.sent[-1]
        self.assertIs(of_the_second["exc_info"][1], raised.exception)
        # the first link itself ran fine, or the second would not have started
        self.assertIs(of_the_first["exc_info"][1], raised.exception)

    def test_failure_of_a_later_link_of_a_cached_inline_chain_goes_no_further(self):
        def forget_the_group():
            broker = get_broker()
            broker.cache.delete(
                f"{broker.list_key}:{self.sent[0]['task']['group']}:keys"
            )

        self.addCleanup(forget_the_group)

        # the monitor logs what goes wrong while it saves a result to the cache
        with self.assertLogs("django-q", level="ERROR"):
            async_chain(
                ["tests.tasks.hello", "tests.tasks.raise_exception"],
                sync=True,
                # seconds a result stays in the cache
                cached=60,
            )

        enqueues = [event for event in self.events if "enqueue" in event[0]]
        self.assertEqual(
            [name for name, _ in enqueues],
            ["pre_enqueue", "pre_enqueue", "post_enqueue", "post_enqueue"],
        )
        of_the_second, of_the_first = self.sent[-2], self.sent[-1]
        self.assertIs(of_the_second["exc_info"][0], TaskError)
        self.assertIsNone(of_the_first["exc_info"])

    def test_task_that_queues_another_nests_the_two_pairs(self):
        outer = async_task(
            "tests.tasks.enqueue_another", "math.copysign", 1, -1, sync=True
        )

        inner = Task.objects.get(id=outer).result
        self.assertEqual([task["id"] for task in self.queued_tasks()], [inner])
        self.assertEqual(
            self.events,
            [
                ("pre_enqueue", outer),
                ("pre_execute", outer),
                ("pre_enqueue", inner),
                ("post_enqueue", inner),
                ("post_execute", outer),
                ("post_enqueue", outer),
            ],
        )

    def test_inline_task_that_runs_another_inline_nests_the_two_pairs(self):
        with patch.object(Conf, "SYNC", True):
            outer = async_task("tests.tasks.enqueue_another", "tests.tasks.hello")

        inner = Task.objects.get(id=outer).result
        self.assertEqual(Task.objects.get(id=inner).result, "hello")
        self.assertEqual(
            self.events,
            [
                ("pre_enqueue", outer),
                ("pre_execute", outer),
                ("pre_enqueue", inner),
                ("pre_execute", inner),
                ("post_execute", inner),
                ("post_enqueue", inner),
                ("post_execute", outer),
                ("post_enqueue", outer),
            ],
        )

    def test_nested_enqueue_that_fails_closes_both_pairs(self):
        with self.assertRaises(TypeError) as raised:
            async_task("tests.tasks.enqueue_what_can_not_be_signed", sync=True)

        names = [name for name, _ in self.events]
        self.assertEqual(
            names,
            [
                "pre_enqueue",
                "pre_execute",
                "pre_enqueue",
                "post_enqueue",
                "post_enqueue",
            ],
        )
        outer, inner = self.events[0][1], self.events[2][1]
        self.assertEqual(
            self.events[3:], [("post_enqueue", inner), ("post_enqueue", outer)]
        )
        before_outer, before_inner, after_inner, after_outer = self.sent
        self.assertIs(after_inner["task"], before_inner["task"])
        self.assertIs(after_outer["task"], before_outer["task"])
        self.assertIs(after_inner["exc_info"][1], raised.exception)
        self.assertIs(after_outer["exc_info"][1], raised.exception)


class EveryWayOfQueueingTests(EnqueueSignalsTestCase):
    """Whatever queues a task goes through `async_task`, so it sends the pair."""

    def assert_pairs(self, count):
        """`count` tasks, each with its pre_enqueue followed by its post_enqueue."""
        self.assertEqual(len(self.events), 2 * count)
        task_ids = [task_id for _, task_id in self.events[::2]]
        self.assertEqual(len(set(task_ids)), count)
        expected = []
        for task_id in task_ids:
            expected += [("pre_enqueue", task_id), ("post_enqueue", task_id)]
        self.assertEqual(self.events, expected)
        self.assertTrue(all(sent.get("exc_info") is None for sent in self.sent))
        return task_ids

    def forget_arguments_of(self, iter_group):
        """`async_iter` keeps its arguments in the cache, with no expiry."""
        self.broker.cache.delete(f"{self.broker.list_key}:{iter_group}:args")

    def test_async_iter(self):
        iter_group = async_iter("math.floor", [1.1, 2.2, 3.3], broker=self.broker)
        self.addCleanup(self.forget_arguments_of, iter_group)

        task_ids = self.assert_pairs(3)
        self.assertEqual({task["id"] for task in self.queued_tasks()}, set(task_ids))

    def test_iter(self):
        tasks = Iter("math.floor", broker=self.broker)
        tasks.append(1.1)
        tasks.append(2.2)

        tasks.run()
        self.addCleanup(self.forget_arguments_of, tasks.id)

        self.assert_pairs(2)

    def test_async_chain_queues_only_its_first_link(self):
        async_chain(
            [("math.copysign", (1, -1)), ("math.floor", (1.5,))], broker=self.broker
        )

        self.assert_pairs(1)

    def test_chain(self):
        links = Chain(broker=self.broker)
        links.append("math.copysign", 1, -1)
        links.append("math.floor", 1.5)

        links.run()

        self.assert_pairs(1)

    def test_async_task_class(self):
        task = AsyncTask("math.copysign", 1, -1, broker=self.broker)

        task.run()

        self.assertEqual(self.assert_pairs(1), [task.id])

    def test_scheduler(self):
        due = schedule(
            "math.copysign",
            1,
            -1,
            schedule_type=Schedule.ONCE,
            repeats=1,
            next_run=timezone.now() - timedelta(minutes=1),
        )

        scheduler(broker=self.broker)

        due.refresh_from_db()
        self.assertEqual(self.assert_pairs(1), [due.task])

    def test_scheduler_that_can_not_queue_the_task(self):
        schedule(
            "math.copysign",
            1,
            -1,
            schedule_type=Schedule.ONCE,
            repeats=1,
            next_run=timezone.now() - timedelta(minutes=1),
        )
        failure = QueueIsGone("no database to write the task to")

        with patch.object(self.broker, "enqueue", side_effect=failure):
            with self.assertLogs("django-q", level="ERROR"):
                scheduler(broker=self.broker)

        self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
        self.assertIs(self.sent[-1]["exc_info"][1], failure)

    def test_next_link_of_a_chain_inside_the_chain_progress_pair(self):
        self.follow(pre_chain_progress, "pre_chain_progress")
        self.follow(post_chain_progress, "post_chain_progress")
        finished = self.finished_task(
            chain=[("math.floor", (1.5,))],
            group="enqueue-signals-chain",
            cached=False,
            sync=False,
        )

        save_task(finished, self.broker)

        (next_link,) = self.queued_tasks()
        self.assertEqual(
            self.events,
            [
                ("pre_chain_progress", finished["id"]),
                ("pre_enqueue", next_link["id"]),
                ("post_enqueue", next_link["id"]),
                ("post_chain_progress", finished["id"]),
            ],
        )

    def test_next_link_of_a_cached_chain_inside_the_chain_progress_pair(self):
        self.follow(pre_chain_progress, "pre_chain_progress")
        self.follow(post_chain_progress, "post_chain_progress")
        finished = self.finished_task(
            chain=[("math.floor", (1.5,))],
            group="enqueue-signals-cached-chain",
            # seconds the result stays in the cache
            cached=60,
            sync=False,
        )

        save_cached(finished, self.broker)
        self.addCleanup(
            self.broker.cache.delete_many,
            [
                f"{self.broker.list_key}:enqueue-signals-cached-chain:keys",
                f"{self.broker.list_key}:{finished['id']}",
            ],
        )

        (next_link,) = self.queued_tasks()
        self.assertEqual(
            self.events,
            [
                ("pre_chain_progress", finished["id"]),
                ("pre_enqueue", next_link["id"]),
                ("post_enqueue", next_link["id"]),
                ("post_chain_progress", finished["id"]),
            ],
        )


class AdminActionTests(EnqueueSignalsTestCase):
    """
    `django_q.admin` binds `async_task` by name when it is imported. Something
    that replaces `django_q.tasks.async_task` later never sees this caller, the
    signals do.
    """

    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="password"
        )
        self.client.force_login(user)

    def saved_task(self, success):
        task = self.finished_task()
        return Task.objects.create(
            id=task["id"],
            name=task["name"],
            func=task["func"],
            args=task["args"],
            kwargs=task["kwargs"],
            started=task["started"],
            stopped=task["stopped"],
            success=success,
        )

    def resubmit(self, task):
        changelist = "success" if task.success else "failure"
        response = self.client.post(
            reverse(f"admin:django_q_{changelist}_changelist"),
            {"action": "resubmit_task", "_selected_action": [task.pk]},
        )
        self.assertEqual(response.status_code, 302)

    def assert_one_pair_for_the_queued_task(self):
        (queued,) = self.queued_tasks()
        self.assertEqual(queued["func"], "math.copysign")
        self.assertEqual(
            self.events,
            [("pre_enqueue", queued["id"]), ("post_enqueue", queued["id"])],
        )
        self.assertIsNone(self.sent[-1]["exc_info"])

    def test_resubmitting_a_task_sends_the_pair(self):
        self.resubmit(self.saved_task(success=True))

        self.assert_one_pair_for_the_queued_task()

    def test_resubmitting_a_failure_sends_the_pair(self):
        failed = self.saved_task(success=False)

        self.resubmit(failed)

        self.assert_one_pair_for_the_queued_task()
        self.assertFalse(Failure.objects.filter(pk=failed.pk).exists())

    def test_sends_the_pair_where_a_replaced_function_is_not_called(self):
        self.assertIs(django_q.admin.async_task, async_task)

        with patch("django_q.tasks.async_task") as replacement:
            self.resubmit(self.saved_task(success=True))

        replacement.assert_not_called()
        self.assertEqual(self.names(), ["pre_enqueue", "post_enqueue"])
