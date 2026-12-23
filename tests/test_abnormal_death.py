import logging
import logging.handlers
import multiprocessing
import os
import signal
import tempfile
import threading
import time
import uuid
from multiprocessing import Event, Value
from unittest import mock

import psutil
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from django_q import cluster as cluster_module
from django_q.brokers import get_broker
from django_q.cluster import (
    WORKER_DEATH,
    WORKER_RECYCLE,
    WORKER_TIMEOUT,
    Cluster,
    Sentinel,
    describe_exit,
    flush_output,
    kill_processes,
)
from django_q.conf import Conf
from django_q.signals import post_execute, post_execute_in_worker
from django_q.status import Stat
from django_q.tasks import async_task
from django_q.worker import worker as worker_function

LOGGER_NAME = "django-q"
BLOCKING_TASK_NAME = "block-while-handing-over-the-result"
QCLUSTER_COMMAND_CLUSTER = "django_q.management.commands.qcluster.Cluster"


def is_running(pid) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def wait_until(predicate, timeout, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


class FakeProcess:
    """Stands in for a child process of the sentinel."""

    def __init__(self, exitcode=None, timer=-1, alive=False, name="Process-fake"):
        self.name = name
        self.pid = 2**22 + 1  # above the default pid_max, so never a real process
        self.exitcode = exitcode
        self.alive = alive
        self.timer = Value("f", timer)
        self.handovers = Value("L", 0, lock=False)
        self.handover_seen = None
        self.handover_seen_at = None
        self.stopped_safely = None
        self.task_name = ""
        self.ignores_sigterm = False
        self.killed = False
        self.terminated = False
        self.joined = False

    def is_alive(self):
        return self.alive

    def kill(self):
        self.killed = True
        if self.alive:
            self.alive = False
            self.exitcode = -signal.SIGKILL

    def terminate(self):
        self.terminated = True
        if self.alive and not self.ignores_sigterm:
            self.alive = False
            self.exitcode = -signal.SIGTERM

    def join(self, timeout=None):
        self.joined = True


def hold_lock(test, lock):
    """Keeps `lock` from another thread until the test is over."""
    acquired = threading.Event()
    release = threading.Event()

    def holder():
        with lock:
            acquired.set()
            release.wait()

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    acquired.wait()

    def let_go():
        release.set()
        thread.join()

    test.addCleanup(let_go)


class DescribeExitTests(SimpleTestCase):
    def test_describes_exit_code_and_signal_name(self):
        cases = (
            (None, "exit code unknown"),
            (0, "exit code 0"),
            (1, "exit code 1"),
            (-signal.SIGKILL, "exit code -9, SIGKILL"),
            (-signal.SIGSEGV, "exit code -11, SIGSEGV"),
            (-250, "exit code -250, UNKNOWN"),
        )
        for exitcode, expected in cases:
            with self.subTest(exitcode=exitcode):
                self.assertEqual(describe_exit(FakeProcess(exitcode)), expected)


class ConfDefaultsTests(SimpleTestCase):
    def test_exit_on_abnormal_death_is_opt_in(self):
        self.assertIs(Conf.EXIT_ON_ABNORMAL_DEATH, False)
        self.assertEqual(Conf.ABNORMAL_DEATH_EXIT_CODE, 70)
        self.assertEqual(Conf.ABNORMAL_DEATH_EXIT_TIMEOUT, 10)
        self.assertEqual(Conf.HANDOVER_TIMEOUT, 60)


class ProcessHelpersTests(SimpleTestCase):
    def test_kill_processes_kills_and_reaps_every_process(self):
        processes = [FakeProcess(alive=True), FakeProcess(alive=True)]

        kill_processes(processes, 1)

        self.assertTrue(all(p.killed and p.joined for p in processes))

    def test_kill_processes_goes_on_when_a_process_fails(self):
        broken = mock.Mock()
        broken.kill.side_effect = OSError("kill failed")
        broken.join.side_effect = AssertionError("join failed")
        healthy = FakeProcess(alive=True)

        kill_processes([broken, healthy], 1)

        self.assertTrue(healthy.killed)
        self.assertTrue(healthy.joined)

    def test_flush_output_shuts_logging_down_and_flushes_the_streams(self):
        stdout, stderr = mock.Mock(), mock.Mock()
        with (
            mock.patch.object(cluster_module.logging, "shutdown") as shutdown,
            mock.patch.object(cluster_module.sys, "stdout", stdout),
            mock.patch.object(cluster_module.sys, "stderr", stderr),
        ):
            flush_output()

        shutdown.assert_called_once_with()
        stdout.flush.assert_called_once_with()
        stderr.flush.assert_called_once_with()

    def test_flush_output_never_raises(self):
        stream = mock.Mock()
        stream.flush.side_effect = ValueError("closed file")
        with (
            mock.patch.object(
                cluster_module.logging, "shutdown", side_effect=RuntimeError
            ),
            mock.patch.object(cluster_module.sys, "stdout", stream),
            mock.patch.object(cluster_module.sys, "stderr", None),
        ):
            flush_output()


class SentinelUnitTestCase(SimpleTestCase):
    """Exercises the sentinel in this process, with fake children."""

    # the broker of the sentinel opens a connection to the database of the queue
    databases = {"default"}

    def setUp(self):
        super().setUp()
        with mock.patch.object(cluster_module.signal, "signal"):
            self.sentinel = Sentinel(
                Event(), Event(), cluster_id=uuid.uuid4(), start=False
            )
        for name in ("spawn_worker", "spawn_monitor", "spawn_pusher"):
            patcher = mock.patch.object(self.sentinel, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        # the sentinel under test is this very process: it must not exit, lose
        # its log handlers or keep a timer that would end it later
        self.os_exit = self.patch(cluster_module.os, "_exit")
        self.flush_output = self.patch(cluster_module, "flush_output")
        self.watchdog_class = self.patch(cluster_module.threading, "Timer")
        self.monitor = self.sentinel.monitor = FakeProcess(alive=True, name="monitor")
        self.pusher = self.sentinel.pusher = FakeProcess(alive=True, name="pusher")

    def patch(self, target, attribute, *args, **kwargs):
        patcher = mock.patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def patch_conf(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(Conf, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_worker(self, **kwargs):
        process = FakeProcess(**kwargs)
        self.sentinel.pool.append(process)
        return process

    def reincarnate(self, process, level="INFO"):
        with self.assertLogs(LOGGER_NAME, level=level) as logs:
            self.sentinel.reincarnate(process)
        return logs.output


class WorkerExitReasonTests(SentinelUnitTestCase):
    def test_classifies_how_the_worker_left(self):
        cases = (
            # exitcode, timer, expected
            (0, 0, WORKER_TIMEOUT),
            (0, -2, WORKER_RECYCLE),
            (1, 0, WORKER_DEATH),
            (-15, 0, WORKER_DEATH),
            (3, -2, WORKER_DEATH),
            (-9, -2, WORKER_DEATH),
            (0, -1, WORKER_DEATH),
            (1, -1, WORKER_DEATH),
            (-9, -1, WORKER_DEATH),
            (-9, 30, WORKER_DEATH),
        )
        for exitcode, timer, expected in cases:
            with self.subTest(exitcode=exitcode, timer=timer):
                process = FakeProcess(exitcode=exitcode, timer=timer)
                self.assertEqual(Sentinel.worker_exit_reason(process), expected)

    def test_worker_stopped_by_the_sentinel_is_a_timeout_only_when_stopped_safely(
        self,
    ):
        for stopped_safely, expected in ((True, WORKER_TIMEOUT), (False, WORKER_DEATH)):
            with self.subTest(stopped_safely=stopped_safely):
                process = FakeProcess(exitcode=-signal.SIGTERM, timer=30)
                process.stopped_safely = stopped_safely

                self.assertEqual(Sentinel.worker_exit_reason(process), expected)

    def test_does_not_wait_for_a_timer_lock_nobody_will_release(self):
        process = FakeProcess(exitcode=-9, timer=-1)
        hold_lock(self, process.timer.get_lock())
        reasons = []
        caller = threading.Thread(
            target=lambda: reasons.append(Sentinel.worker_exit_reason(process)),
            daemon=True,
        )

        caller.start()
        caller.join(5)

        self.assertEqual(reasons, [WORKER_DEATH])


class ReincarnateTests(SentinelUnitTestCase):
    def test_logs_exit_code_and_signal_of_a_dead_monitor(self):
        self.monitor.alive, self.monitor.exitcode = False, -signal.SIGKILL
        output = self.reincarnate(self.monitor, level="CRITICAL")

        self.assertEqual(
            output,
            [
                "CRITICAL:django-q:reincarnated monitor monitor after sudden death "
                "(exit code -9, SIGKILL)"
            ],
        )
        self.spawn_monitor.assert_called_once_with()
        self.os_exit.assert_not_called()

    def test_logs_exit_code_of_a_dead_pusher(self):
        self.pusher.alive, self.pusher.exitcode = False, 0

        output = self.reincarnate(self.pusher, level="CRITICAL")

        self.assertEqual(
            output,
            [
                "CRITICAL:django-q:reincarnated pusher pusher after sudden death "
                "(exit code 0)"
            ],
        )
        self.spawn_pusher.assert_called_once_with()

    def test_logs_exit_code_and_signal_of_a_dead_worker(self):
        worker = self.add_worker(exitcode=-signal.SIGSEGV, name="worker")

        output = self.reincarnate(worker, level="CRITICAL")

        self.assertEqual(
            output,
            [
                "CRITICAL:django-q:reincarnated worker worker after death "
                "(exit code -11, SIGSEGV)"
            ],
        )
        self.assertEqual(self.sentinel.pool, [])
        self.spawn_worker.assert_called_once_with()
        self.assertEqual(self.sentinel.reincarnations, 1)

    def test_recycled_worker_stays_an_info_line(self):
        worker = self.add_worker(exitcode=0, timer=-2, name="worker")

        output = self.reincarnate(worker)

        self.assertEqual(output, ["INFO:django-q:recycled worker worker"])
        self.spawn_worker.assert_called_once_with()

    def test_recycling_worker_with_non_zero_exit_code_is_logged_as_a_death(self):
        worker = self.add_worker(exitcode=3, timer=-2, name="worker")

        output = self.reincarnate(worker)

        self.assertEqual(
            output,
            [
                "CRITICAL:django-q:reincarnated worker worker after death while "
                "recycling (exit code 3)"
            ],
        )
        self.spawn_worker.assert_called_once_with()
        self.os_exit.assert_not_called()

    def test_timed_out_worker_is_terminated(self):
        worker = self.add_worker(alive=True, timer=0, name="worker")

        output = self.reincarnate(worker, level="CRITICAL")

        self.assertEqual(
            output, ["CRITICAL:django-q:reincarnated worker worker after timeout"]
        )
        self.assertTrue(worker.terminated and worker.joined)
        self.assertFalse(worker.killed)
        self.assertIs(worker.stopped_safely, True)
        self.spawn_worker.assert_called_once_with()

    def test_timed_out_worker_is_named_after_the_task_it_was_processing(self):
        worker = self.add_worker(alive=True, timer=0, name="worker")
        self.patch(self.sentinel, "task_name_of", return_value="a-task")

        output = self.reincarnate(worker, level="CRITICAL")

        self.assertEqual(
            output,
            [
                "CRITICAL:django-q:reincarnated worker worker after timeout while "
                "processing task a-task"
            ],
        )

    def test_timed_out_worker_that_ignores_sigterm_is_killed(self):
        worker = self.add_worker(alive=True, timer=0)
        worker.ignores_sigterm = True
        self.patch(cluster_module, "WORKER_TERMINATE_TIMEOUT", 0)

        self.reincarnate(worker, level="CRITICAL")

        self.assertTrue(worker.terminated and worker.killed)
        self.assertIs(worker.stopped_safely, True)

    def test_timed_out_worker_is_stopped_holding_the_result_queue_write_lock(self):
        worker = self.add_worker(alive=True, timer=0)
        write_lock = self.sentinel.result_queue._wlock
        held = []
        worker.terminate = lambda: held.append(not write_lock.acquire(block=False))

        self.reincarnate(worker, level="CRITICAL")

        self.assertEqual(held, [True])
        # and released again
        self.assertTrue(write_lock.acquire(block=False))
        write_lock.release()

    def test_worker_stopped_without_the_result_queue_write_lock_is_a_death(self):
        worker = self.add_worker(alive=True, timer=0, name="worker")
        hold_lock(self, self.sentinel.result_queue._wlock)
        self.patch(cluster_module, "RESULT_WRITE_LOCK_TIMEOUT", 0.1)

        output = self.reincarnate(worker, level="CRITICAL")

        self.assertEqual(
            output,
            [
                "CRITICAL:django-q:worker worker was stopped while the result queue "
                "had been written to for more than 0.1 seconds, it may have been "
                "the one writing",
                "CRITICAL:django-q:reincarnated worker worker after death "
                "(exit code -15, SIGTERM)",
            ],
        )
        self.assertIs(worker.stopped_safely, False)
        self.os_exit.assert_not_called()

    def test_worker_is_stopped_right_away_where_queues_have_no_write_lock(self):
        worker = self.add_worker(alive=True, timer=0)
        self.sentinel.result_queue = mock.Mock(spec=[])

        self.reincarnate(worker, level="CRITICAL")

        self.assertTrue(worker.terminated)
        self.assertIs(worker.stopped_safely, True)


class TaskNameOfTests(SimpleTestCase):
    def test_reads_the_task_name_from_the_process_title(self):
        cases = (
            ("qcluster Process-1 processing a-task 'tests.tasks.multiply'", "a-task"),
            ("qcluster Process-1 idle", ""),
            ("python", ""),
        )
        for title, expected in cases:
            with (
                self.subTest(title=title),
                mock.patch.object(cluster_module.psutil, "Process") as process_class,
            ):
                process_class.return_value.name.return_value = title

                self.assertEqual(Sentinel.task_name_of(FakeProcess()), expected)

    def test_is_empty_when_the_process_is_gone_or_psutil_is_missing(self):
        self.assertEqual(Sentinel.task_name_of(FakeProcess()), "")
        with mock.patch.object(cluster_module, "psutil", None):
            self.assertEqual(Sentinel.task_name_of(FakeProcess()), "")


class ExitOnAbnormalDeathTests(SentinelUnitTestCase):
    def setUp(self):
        super().setUp()
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)

    def test_dead_worker_ends_the_cluster(self):
        dead = self.add_worker(exitcode=-signal.SIGKILL, name="dead")
        other = self.add_worker(alive=True, name="other")

        output = self.reincarnate(dead, level="CRITICAL")

        self.assertEqual(
            output[0],
            "CRITICAL:django-q:worker dead died (exit code -9, SIGKILL), stopping "
            "the cluster with exit code 70 because exit_on_abnormal_death is enabled",
        )
        self.assertTrue(other.killed and self.monitor.killed and self.pusher.killed)
        self.assertTrue(other.joined and self.monitor.joined and self.pusher.joined)
        self.flush_output.assert_called_once_with()
        self.os_exit.assert_called_once_with(70)

    def test_watchdog_bounds_the_exit(self):
        dead = self.add_worker(exitcode=-signal.SIGKILL)
        self.patch_conf(ABNORMAL_DEATH_EXIT_TIMEOUT=4)

        self.reincarnate(dead, level="CRITICAL")

        (timeout, force_exit), _ = self.watchdog_class.call_args
        watchdog = self.watchdog_class.return_value
        self.assertEqual(timeout, 4)
        self.assertIs(watchdog.daemon, True)
        watchdog.start.assert_called_once_with()
        watchdog.cancel.assert_called_once_with()

    def test_watchdog_kills_the_children_and_exits(self):
        dead = self.add_worker(exitcode=-signal.SIGKILL)
        other = self.add_worker(alive=True)
        self.reincarnate(dead, level="CRITICAL")
        force_exit = self.watchdog_class.call_args.args[1]
        other.killed = self.monitor.killed = self.pusher.killed = False
        self.os_exit.reset_mock()

        force_exit()

        self.assertTrue(other.killed and self.monitor.killed and self.pusher.killed)
        self.os_exit.assert_called_once_with(70)

    def test_a_failing_log_handler_does_not_prevent_the_exit(self):
        dead = self.add_worker(exitcode=-signal.SIGKILL)
        other = self.add_worker(alive=True)

        with mock.patch.object(
            cluster_module.logger, "critical", side_effect=RuntimeError
        ):
            self.sentinel.exit_on_abnormal_death("worker", dead, True)

        self.assertTrue(other.killed)
        self.os_exit.assert_called_once_with(70)

    def test_recycling_worker_with_non_zero_exit_code_ends_the_cluster(self):
        worker = self.add_worker(exitcode=3, timer=-2, name="worker")

        output = self.reincarnate(worker, level="CRITICAL")

        self.assertEqual(
            output[0],
            "CRITICAL:django-q:worker worker died while recycling (exit code 3), "
            "stopping the cluster with exit code 70 because exit_on_abnormal_death "
            "is enabled",
        )
        self.os_exit.assert_called_once_with(70)

    def test_monitor_and_pusher_end_the_cluster_only_on_non_zero_exit_code(self):
        cases = (
            ("monitor", 0, False),
            ("monitor", -signal.SIGKILL, True),
            ("monitor", 1, True),
            ("pusher", 0, False),
            ("pusher", -signal.SIGKILL, True),
            ("pusher", 1, True),
        )
        for role, exitcode, exits in cases:
            with self.subTest(role=role, exitcode=exitcode):
                self.os_exit.reset_mock()
                process = FakeProcess(exitcode=exitcode, name=role)
                setattr(self.sentinel, role, process)

                output = self.reincarnate(process, level="CRITICAL")

                self.assertEqual(self.os_exit.called, exits)
                self.assertEqual(f"{role} {role} died" in output[0], exits)

    def test_worker_stopped_without_the_result_queue_write_lock_ends_the_cluster(
        self,
    ):
        worker = self.add_worker(alive=True, timer=0, name="worker")
        hold_lock(self, self.sentinel.result_queue._wlock)
        self.patch(cluster_module, "RESULT_WRITE_LOCK_TIMEOUT", 0.1)

        output = self.reincarnate(worker, level="CRITICAL")

        self.assertIn("worker worker died (exit code -15, SIGTERM)", output[1])
        self.os_exit.assert_called_once_with(70)

    def test_stop_procedure_ends_the_cluster_on_a_death_the_guard_did_not_see(self):
        cases = (
            ("worker", -signal.SIGKILL, True),
            ("worker", 1, True),
            ("worker", 0, False),
            ("monitor", -signal.SIGKILL, True),
            ("monitor", 0, False),
            ("pusher", -signal.SIGKILL, True),
            ("pusher", 0, False),
        )
        for role, exitcode, exits in cases:
            with self.subTest(role=role, exitcode=exitcode):
                self.os_exit.reset_mock()
                self.sentinel.pool = [FakeProcess(alive=True)]
                self.sentinel.monitor = FakeProcess(alive=True)
                self.sentinel.pusher = FakeProcess(alive=True)
                dead = FakeProcess(exitcode=exitcode, name="dead")
                if role == "worker":
                    self.sentinel.pool.append(dead)
                else:
                    setattr(self.sentinel, role, dead)

                if exits:
                    with self.assertLogs(LOGGER_NAME, level="CRITICAL") as logs:
                        self.sentinel.exit_on_death_while_stopping()
                    self.assertIn(f"{role} dead died", logs.output[0])
                else:
                    self.sentinel.exit_on_death_while_stopping()

                self.assertEqual(self.os_exit.called, exits)

    def test_stop_procedure_looks_for_deaths_before_it_touches_the_queues(self):
        self.add_worker(exitcode=-signal.SIGKILL)
        self.sentinel.task_queue = mock.Mock()
        self.os_exit.side_effect = SystemExit

        with self.assertRaises(SystemExit), self.assertLogs(LOGGER_NAME):
            self.sentinel.stop()

        self.sentinel.task_queue.put.assert_not_called()

    def test_stop_procedure_does_not_end_the_cluster_when_disabled(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=False)
        self.add_worker(exitcode=-signal.SIGKILL)

        self.sentinel.exit_on_death_while_stopping()

        self.os_exit.assert_not_called()

    def test_timeout_and_recycle_do_not_end_the_cluster(self):
        cases = (
            {"alive": True, "timer": 0},
            {"exitcode": 0, "timer": 0},
            {"exitcode": 0, "timer": -2},
        )
        for kwargs in cases:
            with self.subTest(**kwargs):
                self.reincarnate(self.add_worker(**kwargs))

                self.os_exit.assert_not_called()
                self.assertFalse(self.monitor.killed or self.pusher.killed)


class CheckWorkerTests(SentinelUnitTestCase):
    def setUp(self):
        super().setUp()
        self.reincarnated = self.patch(self.sentinel, "reincarnate")

    def test_dead_worker_is_reincarnated_without_touching_its_timer_lock(self):
        worker = self.add_worker(exitcode=-9)
        hold_lock(self, worker.timer.get_lock())

        self.sentinel.check_worker(worker, 0.5)

        self.reincarnated.assert_called_once_with(worker)

    def test_timed_out_worker_is_reincarnated(self):
        worker = self.add_worker(alive=True, timer=0)

        self.sentinel.check_worker(worker, 0.5)

        self.reincarnated.assert_called_once_with(worker)

    def test_busy_worker_has_its_timer_counted_down(self):
        worker = self.add_worker(alive=True, timer=5)
        worker.handover_seen = 3

        self.sentinel.check_worker(worker, 0.5)

        self.assertEqual(worker.timer.value, 4.5)
        self.assertIsNone(worker.handover_seen)
        self.reincarnated.assert_not_called()

    def test_a_worker_whose_time_is_up_is_reincarnated_in_the_next_check(self):
        for timer in (5, 4, 3, 2.5):
            with self.subTest(timer=timer):
                self.reincarnated.reset_mock()
                worker = self.add_worker(alive=True, timer=timer)

                self.sentinel.check_worker(worker, 5)
                self.reincarnated.assert_not_called()

                self.sentinel.check_worker(worker, 5)
                self.reincarnated.assert_called_once_with(worker)

    def test_the_guard_does_not_write_how_a_worker_left(self):
        """A task that calls sys.exit() ends its worker with 0, as a timeout does."""
        for timer in (5, 4, 3, 2.5):
            with self.subTest(timer=timer):
                worker = self.add_worker(alive=True, timer=timer)
                self.sentinel.check_worker(worker, 5)

                worker.alive, worker.exitcode = False, 0

                self.assertEqual(
                    self.sentinel.worker_exit_reason(worker),
                    cluster_module.WORKER_DEATH,
                )

    def test_idle_worker_is_left_alone(self):
        worker = self.add_worker(alive=True, timer=-1)

        self.sentinel.check_worker(worker, 0.5)

        self.assertEqual(worker.timer.value, -1)
        self.reincarnated.assert_not_called()

    def test_worker_may_take_its_time_to_hand_over_a_result_within_the_budget(self):
        worker = self.add_worker(alive=True, timer=5)
        hold_lock(self, worker.timer.get_lock())

        self.sentinel.check_worker(worker, 0.5)
        self.sentinel.check_worker(worker, 0.5)

        self.assertEqual(worker.handover_seen, 0)
        self.assertFalse(worker.terminated)
        self.reincarnated.assert_not_called()

    def test_worker_stuck_in_the_same_handover_past_the_budget_is_stopped(self):
        self.patch_conf(HANDOVER_TIMEOUT=30)
        worker = self.add_worker(alive=True, timer=5, name="worker")
        hold_lock(self, worker.timer.get_lock())
        self.sentinel.check_worker(worker, 0.5)
        worker.handover_seen_at -= 30

        with self.assertLogs(LOGGER_NAME, level="CRITICAL") as logs:
            self.sentinel.check_worker(worker, 0.5)

        self.assertEqual(
            logs.output,
            [
                "CRITICAL:django-q:worker worker kept its timer lock for more than "
                "30 seconds while handing over a result, stopping it"
            ],
        )
        self.assertTrue(worker.terminated and worker.joined)
        self.assertIs(worker.stopped_safely, True)
        self.reincarnated.assert_called_once_with(worker)

    def test_worker_found_in_another_handover_each_time_is_not_stopped(self):
        self.patch_conf(HANDOVER_TIMEOUT=30)
        worker = self.add_worker(alive=True, timer=5)
        hold_lock(self, worker.timer.get_lock())
        self.sentinel.check_worker(worker, 0.5)

        # the lock is never found free, yet it is not the same handover
        for _ in range(3):
            worker.handover_seen_at -= 30
            worker.handovers.value += 1
            self.sentinel.check_worker(worker, 0.5)

        self.assertFalse(worker.terminated)
        self.reincarnated.assert_not_called()


class ClusterWaitTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        with mock.patch.object(cluster_module.signal, "signal"):
            self.cluster = Cluster()
        self.cluster.sentinel = FakeProcess(exitcode=0, name="sentinel")
        patcher = mock.patch.object(cluster_module, "STOP_REQUEST_GRACE", 0.1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_waits_for_the_sentinel_to_exit(self):
        sentinel = self.cluster.sentinel
        sentinel.is_alive = mock.Mock(side_effect=[True, True, False])
        sentinel.join = mock.Mock()

        self.assertEqual(self.cluster.wait(), 0)

        self.assertEqual(sentinel.join.call_args_list, [mock.call(0.5)] * 2)

    def test_returns_the_exit_code_of_a_sentinel_that_ended_on_its_own(self):
        self.cluster.sentinel.exitcode = 70

        with self.assertLogs(LOGGER_NAME, level="CRITICAL") as logs:
            exit_code = self.cluster.wait()

        self.assertEqual(exit_code, 70)
        self.assertIn(
            "sentinel ended unexpectedly (exit code 70), exiting with code 70",
            logs.output[0],
        )

    def test_maps_a_sentinel_killed_by_a_signal_to_128_plus_the_signal(self):
        self.cluster.sentinel.exitcode = -signal.SIGKILL

        with self.assertLogs(LOGGER_NAME, level="CRITICAL") as logs:
            exit_code = self.cluster.wait()

        self.assertEqual(exit_code, 137)
        self.assertIn("(exit code -9, SIGKILL), exiting with code 137", logs.output[0])

    def test_requested_stop_is_a_success_whatever_the_sentinel_exit_code(self):
        for exitcode in (-signal.SIGTERM, 70):
            with self.subTest(exitcode=exitcode):
                self.cluster.sentinel.exitcode = exitcode
                self.cluster.stop_requested = True

                with self.assertNoLogs(LOGGER_NAME, level="CRITICAL"):
                    self.assertEqual(self.cluster.wait(), 0)

    def test_stop_requested_right_after_the_sentinel_ended_is_a_success(self):
        self.cluster.sentinel.exitcode = -signal.SIGTERM

        def request_stop(seconds):
            self.cluster.stop_requested = True

        with mock.patch.object(cluster_module, "sleep", side_effect=request_stop):
            self.assertEqual(self.cluster.wait(), 0)

    def test_only_a_sentinel_ended_by_sigterm_is_given_time_for_a_stop_request(self):
        for exitcode, waits in (
            (-signal.SIGTERM, True),
            (-signal.SIGKILL, False),
            (70, False),
        ):
            with self.subTest(exitcode=exitcode):
                self.cluster.sentinel.exitcode = exitcode

                with (
                    mock.patch.object(cluster_module, "sleep") as sleep,
                    self.assertLogs(LOGGER_NAME, level="CRITICAL"),
                ):
                    self.assertNotEqual(self.cluster.wait(), 0)

                self.assertEqual(sleep.called, waits)

    def test_start_returns_when_the_sentinel_ends_before_it_is_up(self):
        self.cluster.stop_requested = True
        with (
            mock.patch("multiprocessing.Process") as process_class,
            self.assertLogs(LOGGER_NAME, level="CRITICAL") as logs,
        ):
            process_class.return_value.is_alive.return_value = False
            process_class.return_value.exitcode = 1

            self.cluster.start()

        self.assertIn(
            "could not start, its sentinel ended (exit code 1)", logs.output[0]
        )
        self.assertFalse(self.cluster.is_running)
        # a new start forgets the stop requested for the previous one
        self.assertIs(self.cluster.stop_requested, False)
        self.assertEqual(self.cluster.wait(), 1)

    def test_start_survives_a_stop_requested_while_it_waits_for_the_sentinel(self):
        def stop_from_the_signal_handler(seconds):
            # the sentinel comes up, then the stop clears the events
            self.cluster.start_event.set()
            self.cluster.stop_requested = True
            self.cluster.start_event = self.cluster.stop_event = None

        with (
            mock.patch("multiprocessing.Process") as process_class,
            mock.patch.object(
                cluster_module, "sleep", side_effect=stop_from_the_signal_handler
            ),
            self.assertNoLogs(LOGGER_NAME, level="CRITICAL"),
        ):
            process_class.return_value.is_alive.return_value = True

            self.cluster.start()

        self.assertFalse(self.cluster.is_running)

    def test_stop_requested_before_the_sentinel_is_up_is_not_a_failed_start(self):
        def stop_from_the_signal_handler(seconds):
            self.cluster.stop_requested = True
            self.cluster.sentinel.is_alive.return_value = False

        with (
            mock.patch("multiprocessing.Process"),
            mock.patch.object(
                cluster_module, "sleep", side_effect=stop_from_the_signal_handler
            ),
            self.assertNoLogs(LOGGER_NAME, level="CRITICAL"),
        ):
            self.cluster.start()

    def test_stop_marks_the_request_even_when_the_sentinel_is_gone(self):
        self.assertIs(self.cluster.stop_requested, False)

        self.assertIs(self.cluster.stop(), False)

        self.assertIs(self.cluster.stop_requested, True)


class WorkerHandoverCounterTests(SimpleTestCase):
    def run_worker(self, tasks, *extra_args):
        task_queue, result_queue = mock.Mock(), mock.Mock()
        task_queue.get.side_effect = [*tasks, "STOP"]
        worker_function(task_queue, result_queue, Value("f", -1), None, *extra_args)
        return result_queue

    def task(self):
        return {
            "id": uuid.uuid4().hex,
            "name": "a-task",
            "func": "tests.tasks.multiply",
            "args": (2, 2),
            "kwargs": {},
        }

    def test_worker_counts_each_result_it_starts_to_hand_over(self):
        handovers = Value("L", 0, lock=False)
        seen = []

        def receiver(sender, **kwargs):
            seen.append(handovers.value)

        post_execute_in_worker.connect(receiver)
        self.addCleanup(post_execute_in_worker.disconnect, receiver)

        result_queue = self.run_worker([self.task(), self.task()], handovers)

        # counted before the receivers run, where a worker may get stuck
        self.assertEqual(seen, [1, 2])
        self.assertEqual(result_queue.put.call_count, 2)

    def test_worker_runs_without_a_counter(self):
        result_queue = self.run_worker([self.task()])

        self.assertEqual(result_queue.put.call_count, 1)


class QclusterCommandTests(SimpleTestCase):
    def test_exits_with_the_exit_code_of_the_cluster_when_enabled(self):
        with (
            mock.patch.object(Conf, "EXIT_ON_ABNORMAL_DEATH", True),
            mock.patch(QCLUSTER_COMMAND_CLUSTER) as cluster_class,
        ):
            cluster_class.return_value.wait.return_value = 70

            with self.assertRaises(SystemExit) as raised:
                call_command("qcluster")

        self.assertEqual(raised.exception.code, 70)

    def test_returns_after_a_requested_stop_when_enabled(self):
        with (
            mock.patch.object(Conf, "EXIT_ON_ABNORMAL_DEATH", True),
            mock.patch(QCLUSTER_COMMAND_CLUSTER) as cluster_class,
        ):
            cluster_class.return_value.wait.return_value = 0

            call_command("qcluster")

        cluster_class.return_value.wait.assert_called_once_with()

    def test_exits_with_the_exit_code_of_a_cluster_that_could_not_start(self):
        cases = (
            # setting, exit code reported by the cluster, exit code of the command
            (False, 1, 1),
            (True, 1, 1),
            (False, 137, 137),
            (False, 0, 1),
        )
        for enabled, reported, expected in cases:
            with (
                self.subTest(enabled=enabled, reported=reported),
                mock.patch.object(Conf, "EXIT_ON_ABNORMAL_DEATH", enabled),
                mock.patch(QCLUSTER_COMMAND_CLUSTER) as cluster_class,
            ):
                cluster_class.return_value.is_running = False
                cluster_class.return_value.stop_requested = False
                cluster_class.return_value.wait.return_value = reported

                with self.assertRaises(SystemExit) as raised:
                    call_command("qcluster", run_once=True)

                self.assertEqual(raised.exception.code, expected)
                cluster_class.return_value.stop.assert_not_called()

    def test_stop_requested_while_starting_is_a_success(self):
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                mock.patch.object(Conf, "EXIT_ON_ABNORMAL_DEATH", enabled),
                mock.patch(QCLUSTER_COMMAND_CLUSTER) as cluster_class,
            ):
                # what a cluster looks like after SIGTERM reached it in start()
                cluster_class.return_value.is_running = False
                cluster_class.return_value.stop_requested = True
                cluster_class.return_value.wait.return_value = 0

                call_command("qcluster")

    def test_does_not_wait_for_the_cluster_when_disabled(self):
        with mock.patch(QCLUSTER_COMMAND_CLUSTER) as cluster_class:
            call_command("qcluster")

        cluster_class.return_value.start.assert_called_once_with()
        cluster_class.return_value.wait.assert_not_called()

    def test_run_once_does_not_wait_for_the_cluster_when_enabled(self):
        with (
            mock.patch.object(Conf, "EXIT_ON_ABNORMAL_DEATH", True),
            mock.patch(QCLUSTER_COMMAND_CLUSTER) as cluster_class,
        ):
            call_command("qcluster", run_once=True)

        cluster_class.return_value.stop.assert_called_once_with()
        cluster_class.return_value.wait.assert_not_called()


class BufferingHandler(logging.handlers.MemoryHandler):
    """Keeps every record in memory until it is flushed or closed."""

    def __init__(self, target):
        super().__init__(capacity=10**6, flushLevel=logging.CRITICAL + 1, target=target)


class BlockedFlushHandler(logging.Handler):
    """A handler whose flush never returns in any process but the one that made it."""

    def __init__(self):
        super().__init__()
        self.owner = os.getpid()
        self.closed = False

    def emit(self, record):
        pass

    def flush(self):
        if os.getpid() != self.owner and not self.closed:
            time.sleep(3600)

    def close(self):
        self.closed = True
        super().close()


def run_qcluster_command():
    # own process group, like a cluster started by a supervisor
    os.setsid()
    call_command("qcluster")


class RealClusterTestCase(TransactionTestCase):
    """
    Runs a real cluster, forked from the test process, and kills its processes.
    The children inherit everything patched here before the cluster starts.
    """

    def exit_deadline(self):
        """
        Seconds within which the cluster must be gone after an abnormal death:
        the guard loop notices it in its next cycle, then the declared bound.
        """
        return 2 * Conf.GUARD_CYCLE + Conf.ABNORMAL_DEATH_EXIT_TIMEOUT

    def setUp(self):
        super().setUp()
        self.queue = f"abnormal_death_{uuid.uuid4().hex}"
        self.patch_conf(
            CLUSTER_NAME=self.queue,
            WORKERS=1,
            SCHEDULER=False,
        )
        self.broker = get_broker()
        self.addCleanup(self.broker.delete_queue)
        self.pids = set()
        self.addCleanup(self.kill_leftovers)
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        handle, self.log_path = tempfile.mkstemp(suffix=".log")
        os.close(handle)
        self.addCleanup(os.remove, self.log_path)
        self.log_handler = logging.FileHandler(self.log_path)
        self.log_handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self.add_log_handler(self.log_handler)

    def patch_conf(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(Conf, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_log_handler(self, handler):
        logger = logging.getLogger(LOGGER_NAME)
        logger.addHandler(handler)
        self.addCleanup(handler.close)
        self.addCleanup(logger.removeHandler, handler)

    def buffer_logs(self):
        """From now on a log line only reaches the file once it is flushed."""
        logging.getLogger(LOGGER_NAME).removeHandler(self.log_handler)
        self.add_log_handler(BufferingHandler(self.log_handler))

    def logs(self) -> str:
        with open(self.log_path) as log_file:
            return log_file.read()

    def kill_leftovers(self):
        for pid in self.pids:
            if is_running(pid):
                os.kill(pid, signal.SIGKILL)
        for process in multiprocessing.active_children():
            process.join(5)

    def start_cluster(self) -> Cluster:
        cluster = Cluster(broker=self.broker)
        cluster.start()
        self.pids.add(cluster.sentinel.pid)
        self.stat(cluster)
        return cluster

    def start_qcluster_command(self):
        runner = multiprocessing.Process(target=run_qcluster_command)
        runner.start()
        self.pids.add(runner.pid)
        self.stat(runner)
        return runner

    def find_stat(self, owner):
        for stat in Stat.get_all(broker=self.broker):
            if isinstance(owner, Cluster):
                owned = stat.cluster_id == owner.cluster_id
            else:
                # the sentinel reports the process that started it
                owned = stat.pid == owner.pid
            if owned and stat.workers and stat.monitor and stat.pusher:
                self.pids.update([stat.sentinel, stat.monitor, stat.pusher])
                self.pids.update(stat.workers)
                return stat
        return None

    def stat(self, owner, matching=lambda stat: True, timeout=10):
        """
        The status saved by the sentinel of `owner`, a Cluster or the process
        running the qcluster command.
        """

        def find():
            stat = self.find_stat(owner)
            return stat if stat and matching(stat) else None

        stat = wait_until(find, timeout)
        self.assertIsNotNone(stat, "the cluster did not report the expected status")
        return stat

    def wait_for_the_queue(self, owner, size):
        """
        Waits until so many tasks are in the task queue. For when the workers are busy
        already: a status from before that can have the same size, because their own
        tasks went through the queue.
        """
        now = timezone.now()
        return self.stat(
            owner, lambda stat: stat.timestamp > now and stat.task_q_size == size
        )

    def run_task(self, func="tests.tasks.set_cache_marker", *args, **kwargs) -> str:
        """Queues a task and returns the cache key `set_cache_marker` leaves."""
        marker = f"{self.queue}:{uuid.uuid4().hex}"
        if func == "tests.tasks.set_cache_marker":
            args = (marker,)
        async_task(func, *args, broker=self.broker, **kwargs)
        return marker

    def assert_processed(self, marker, timeout=10):
        self.assertTrue(
            wait_until(lambda: cache.get(marker), timeout), "the task did not run"
        )

    def assert_cluster_works(self):
        self.assert_processed(self.run_task())

    def idle_worker(self, owner) -> int:
        """Pid of the only worker, once it waits for a task on the task queue."""
        self.assert_cluster_works()
        # the worker reads the next task right after handing over the result
        time.sleep(0.5)
        return self.stat(owner).workers[0]

    def assert_all_gone(self, stat):
        pids = [stat.sentinel, stat.monitor, stat.pusher, *stat.workers]
        self.assertTrue(
            wait_until(lambda: not any(is_running(pid) for pid in pids), 5),
            "processes of the cluster are still running",
        )

    def assert_exits_in_time(self, process, exit_code, timeout=None):
        timeout = timeout or self.exit_deadline()
        started = time.monotonic()
        process.join(timeout)
        elapsed = time.monotonic() - started
        self.assertEqual(
            process.exitcode,
            exit_code,
            f"exit code after {elapsed:.1f}s, expected within {timeout}s",
        )
        return elapsed

    def block_while_handing_over_the_result(self) -> str:
        """
        Makes the worker that runs BLOCKING_TASK_NAME stay forever inside
        `post_execute_in_worker`, where it holds its timer lock.
        """
        marker = f"{self.queue}:blocked"

        def block(sender, task, **kwargs):
            if task["name"] == BLOCKING_TASK_NAME:
                cache.set(marker, True, 300)
                time.sleep(3600)

        post_execute_in_worker.connect(block, weak=False)
        self.addCleanup(post_execute_in_worker.disconnect, block)
        return marker

    def track_saved_results(self, slow_task_name=None, slow_seconds=0):
        """
        Leaves a mark for every result the monitor gets from the result queue,
        and keeps the monitor busy after the result of `slow_task_name`.
        """

        def saved(sender, task, **kwargs):
            cache.set(f"{self.queue}:saved:{task['name']}", True, 300)
            if task["name"] == slow_task_name:
                time.sleep(slow_seconds)

        post_execute.connect(saved, weak=False)
        self.addCleanup(post_execute.disconnect, saved)

    def assert_saved(self, task_name, timeout=10):
        self.assertTrue(
            wait_until(lambda: cache.get(f"{self.queue}:saved:{task_name}"), timeout),
            f"the result of {task_name} did not reach the monitor",
        )


class IdleWorkerDeathTests(RealClusterTestCase):
    def test_disabled_cluster_keeps_running_and_never_consumes_again(self):
        cluster = self.start_cluster()
        worker = self.idle_worker(cluster)

        os.kill(worker, signal.SIGKILL)

        self.stat(cluster, lambda stat: stat.workers != [worker])
        marker = self.run_task()
        self.assertFalse(wait_until(lambda: cache.get(marker), 5))
        # nothing tells this cluster apart from a healthy one
        self.assertTrue(cluster.sentinel.is_alive())
        self.assertEqual(self.stat(cluster).reincarnations, 1)
        self.assertRegex(
            self.logs(),
            r"CRITICAL reincarnated worker \S+ after death \(exit code -9, SIGKILL\)",
        )

    def test_enabled_cluster_exits_with_70_within_the_deadline(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        self.buffer_logs()
        cluster = self.start_cluster()
        worker = self.idle_worker(cluster)
        stat = self.stat(cluster)

        os.kill(worker, signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, 70)
        self.assert_all_gone(stat)
        # the handler only writes what was flushed before the exit
        self.assertRegex(
            self.logs(),
            r"CRITICAL worker \S+ died \(exit code -9, SIGKILL\), stopping the "
            r"cluster with exit code 70 because exit_on_abnormal_death is enabled",
        )

    def test_enabled_cluster_exits_even_when_a_log_handler_never_flushes(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True, ABNORMAL_DEATH_EXIT_TIMEOUT=2)
        self.add_log_handler(BlockedFlushHandler())
        cluster = self.start_cluster()
        worker = self.idle_worker(cluster)
        stat = self.stat(cluster)

        os.kill(worker, signal.SIGKILL)

        elapsed = self.assert_exits_in_time(cluster.sentinel, 70)
        self.assertGreater(elapsed, 1.5, "the flush was expected to block")
        self.assert_all_gone(stat)

    def test_enabled_cluster_with_more_workers_kills_the_busy_ones(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True, WORKERS=2)
        cluster = self.start_cluster()
        stat = self.stat(cluster, lambda stat: len(stat.workers) == 2)
        busy_marker = f"{self.queue}:busy"
        self.run_task("tests.tasks.report_pid_and_sleep", busy_marker, 3600)
        busy = wait_until(lambda: cache.get(busy_marker), 10)
        self.assertIn(busy, stat.workers)
        (idle,) = [pid for pid in stat.workers if pid != busy]

        os.kill(idle, signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, 70)
        # the task of the busy worker is gone with it, the broker redelivers it
        self.assertFalse(is_running(busy))
        self.assert_all_gone(stat)

    def test_enabled_cluster_exits_when_a_stop_follows_the_death_at_once(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        cluster = self.start_cluster()
        worker = self.idle_worker(cluster)
        stat = self.stat(cluster)

        os.kill(worker, signal.SIGKILL)
        cluster.stop_event.set()

        self.assert_exits_in_time(cluster.sentinel, 70)
        self.assert_all_gone(stat)


class StartupTests(RealClusterTestCase):
    def test_start_returns_when_the_broker_can_not_be_reached(self):
        self.broker.ping = mock.Mock(side_effect=ConnectionError("unreachable"))
        cluster = Cluster(broker=self.broker)

        cluster.start()

        self.assertFalse(cluster.is_running)
        self.assertEqual(cluster.wait(), 1)
        self.assertIn("could not start, its sentinel ended (exit code 1)", self.logs())


class TimeoutWithLargeResultTests(RealClusterTestCase):
    """
    A result larger than the pipe of the result queue is still being written
    when the sentinel comes for the worker that timed out.
    """

    SLOW = "keep-the-monitor-busy"

    def time_out_while_the_monitor_is_busy(self, busy_seconds):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True, WORKERS=2)
        self.track_saved_results(self.SLOW, busy_seconds)
        cluster = self.start_cluster()
        started = f"{self.queue}:started"
        self.run_task(
            "tests.tasks.report_pid_and_sleep",
            started,
            3600,
            "x" * 300_000,
            timeout=1,
            task_name="large",
        )
        self.assertTrue(wait_until(lambda: cache.get(started), 10))
        self.run_task("tests.tasks.multiply", 2, 2, task_name=self.SLOW)
        return cluster

    def test_worker_is_stopped_only_after_its_result_is_written(self):
        cluster = self.time_out_while_the_monitor_is_busy(1.5)

        self.assert_saved("large", 15)
        self.stat(cluster, lambda stat: stat.reincarnations == 1)
        # the result queue is still usable
        self.run_task("tests.tasks.multiply", 2, 2, task_name="later")
        self.assert_saved("later")
        self.assertTrue(cluster.sentinel.is_alive())
        logs = self.logs()
        self.assertIn("after timeout", logs)
        self.assertNotIn("exit_on_abnormal_death", logs)

    def test_cluster_exits_when_the_result_is_not_written_in_time(self):
        cluster = self.time_out_while_the_monitor_is_busy(3600)
        stat = self.stat(cluster)

        self.assert_exits_in_time(
            cluster.sentinel,
            70,
            # the task times out, then the sentinel waits for the write lock
            1 + cluster_module.RESULT_WRITE_LOCK_TIMEOUT + self.exit_deadline() + 2,
        )
        self.assert_all_gone(stat)
        logs = self.logs()
        self.assertRegex(
            logs,
            r"CRITICAL worker \S+ was stopped while the result queue had been "
            r"written to for more than 2 seconds",
        )
        self.assertRegex(logs, r"CRITICAL worker \S+ died \(exit code -15, SIGTERM\)")


class MonitorAndPusherDeathTests(RealClusterTestCase):
    def test_enabled_cluster_exits_with_70_when_the_monitor_is_killed(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        cluster = self.start_cluster()
        self.idle_worker(cluster)
        stat = self.stat(cluster)

        os.kill(stat.monitor, signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, 70)
        self.assert_all_gone(stat)
        self.assertRegex(self.logs(), r"CRITICAL monitor \S+ died \(exit code -9")

    def test_enabled_cluster_exits_with_70_when_the_pusher_is_killed(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        cluster = self.start_cluster()
        self.idle_worker(cluster)
        stat = self.stat(cluster)

        os.kill(stat.pusher, signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, 70)
        self.assert_all_gone(stat)
        self.assertRegex(self.logs(), r"CRITICAL pusher \S+ died \(exit code -9")

    def test_enabled_cluster_reincarnates_a_pusher_that_left_on_a_broker_error(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        fail_once = f"{self.queue}:fail-dequeue"
        dequeue = self.broker.dequeue

        def failing_dequeue():
            if cache.get(fail_once):
                cache.delete(fail_once)
                raise ConnectionError("broker unavailable")
            return dequeue()

        self.broker.dequeue = failing_dequeue
        # the pusher waits 10 seconds before leaving, no need for that here
        patcher = mock.patch("django_q.pusher.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        cluster = self.start_cluster()
        pusher = self.stat(cluster).pusher

        cache.set(fail_once, True, 300)

        self.stat(cluster, lambda stat: stat.pusher != pusher)
        self.assert_cluster_works()
        self.assertTrue(cluster.sentinel.is_alive())
        self.assertRegex(
            self.logs(),
            r"CRITICAL reincarnated pusher \S+ after sudden death \(exit code 0\)",
        )


class TimerLockTests(RealClusterTestCase):
    def start_cluster_with_blocked_worker(self):
        blocked = self.block_while_handing_over_the_result()
        cluster = self.start_cluster()
        worker = self.stat(cluster).workers[0]
        self.run_task("tests.tasks.multiply", 2, 2, task_name=BLOCKING_TASK_NAME)
        self.assert_processed(blocked)
        return cluster, worker

    def test_disabled_cluster_survives_a_worker_killed_holding_its_timer_lock(self):
        cluster, worker = self.start_cluster_with_blocked_worker()

        os.kill(worker, signal.SIGKILL)

        # the guard loop used to wait for that lock forever
        self.stat(cluster, lambda stat: stat.workers != [worker])
        self.assert_cluster_works()
        self.assertIn("after death (exit code -9, SIGKILL)", self.logs())

    def test_enabled_cluster_exits_when_a_worker_is_killed_holding_its_timer_lock(
        self,
    ):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        cluster, worker = self.start_cluster_with_blocked_worker()
        stat = self.stat(cluster)

        os.kill(worker, signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, 70)
        self.assert_all_gone(stat)

    def assert_stuck_worker_is_replaced(self):
        self.patch_conf(HANDOVER_TIMEOUT=2)
        cluster, worker = self.start_cluster_with_blocked_worker()

        # the sentinel keeps saving its status while the worker is stuck...
        time.sleep(1)
        self.assertEqual(self.stat(cluster).workers, [worker])
        # ...and gets rid of the worker once the budget is spent
        self.assertTrue(wait_until(lambda: not is_running(worker), 10))
        self.stat(cluster, lambda stat: stat.workers != [worker])
        self.assert_cluster_works()
        # nothing was being written to the result queue: no reason to exit
        self.assertTrue(cluster.sentinel.is_alive())
        logs = self.logs()
        self.assertRegex(
            logs,
            r"CRITICAL worker \S+ kept its timer lock for more than 2 seconds "
            r"while handing over a result, stopping it",
        )
        self.assertRegex(logs, r"CRITICAL reincarnated worker \S+ after timeout")
        self.assertNotIn("exit_on_abnormal_death", logs)

    def test_disabled_cluster_replaces_a_living_worker_stuck_in_a_handover(self):
        self.assert_stuck_worker_is_replaced()

    def test_enabled_cluster_replaces_a_living_worker_stuck_in_a_handover(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        self.assert_stuck_worker_is_replaced()

    def test_busy_workers_with_slow_receivers_are_not_stopped(self):
        # every handover takes a good part of the budget and the workers always
        # have another task waiting, so the timer lock is rarely found free
        self.patch_conf(HANDOVER_TIMEOUT=1, WORKERS=2)

        def slow(sender, **kwargs):
            time.sleep(0.4)

        post_execute_in_worker.connect(slow, weak=False)
        self.addCleanup(post_execute_in_worker.disconnect, slow)
        cluster = self.start_cluster()

        markers = [self.run_task() for _ in range(16)]

        for marker in markers:
            self.assert_processed(marker, 30)
        self.assertEqual(self.stat(cluster).reincarnations, 0)
        self.assertNotIn("kept its timer lock", self.logs())


class ExpectedWorkerExitTests(RealClusterTestCase):
    def setUp(self):
        super().setUp()
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)

    def assert_reincarnated_and_working(self, cluster, worker):
        self.stat(
            cluster,
            lambda stat: stat.workers != [worker] and stat.reincarnations == 1,
        )
        self.assert_cluster_works()
        self.assertTrue(cluster.sentinel.is_alive())
        self.assertNotIn("exit_on_abnormal_death", self.logs())

    def test_task_that_times_out_does_not_end_the_cluster(self):
        cluster = self.start_cluster()
        worker = self.idle_worker(cluster)

        self.run_task("time.sleep", 3600, timeout=1)

        self.assert_reincarnated_and_working(cluster, worker)
        self.assertIn("after timeout", self.logs())

    def test_worker_terminated_on_timeout_does_not_end_the_cluster(self):
        cluster = self.start_cluster()
        worker = self.idle_worker(cluster)

        self.run_task("tests.tasks.sleep_ignoring_alarm", 3600, timeout=1)

        self.assert_reincarnated_and_working(cluster, worker)
        self.assertIn("after timeout", self.logs())

    def test_recycled_worker_does_not_end_the_cluster(self):
        self.patch_conf(RECYCLE=2)
        cluster = self.start_cluster()
        # that was the first task of the worker
        worker = self.idle_worker(cluster)

        self.assert_cluster_works()

        self.stat(
            cluster,
            lambda stat: stat.workers != [worker] and stat.reincarnations == 1,
        )
        self.assert_cluster_works()
        self.assertTrue(cluster.sentinel.is_alive())
        self.assertIn("INFO recycled worker", self.logs())
        self.assertNotIn("exit_on_abnormal_death", self.logs())


class RecycleWithNonZeroExitCodeTests(RealClusterTestCase):
    def start_cluster_and_recycle_with_exit_code_3(self):
        self.patch_conf(RECYCLE=1)
        cluster = self.start_cluster()
        worker = self.stat(cluster).workers[0]
        self.run_task("tests.tasks.exit_nonzero_at_shutdown", 3)
        return cluster, worker

    def test_disabled_cluster_logs_it_as_a_death_and_keeps_working(self):
        cluster, worker = self.start_cluster_and_recycle_with_exit_code_3()

        self.stat(cluster, lambda stat: stat.workers != [worker])
        self.assert_cluster_works()
        logs = self.logs()
        self.assertRegex(
            logs,
            r"CRITICAL reincarnated worker \S+ after death while recycling "
            r"\(exit code 3\)",
        )
        self.assertNotIn("INFO recycled worker", logs.split("while recycling")[0])

    def test_enabled_cluster_exits_with_70(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        cluster, _ = self.start_cluster_and_recycle_with_exit_code_3()

        self.assert_exits_in_time(cluster.sentinel, 70, 10 + self.exit_deadline())
        self.assertRegex(
            self.logs(),
            r"CRITICAL worker \S+ died while recycling \(exit code 3\), stopping",
        )


class QclusterCommandExitCodeTests(RealClusterTestCase):
    def setUp(self):
        super().setUp()
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)

    def test_exits_with_70_and_logs_the_death_when_a_worker_is_killed(self):
        self.buffer_logs()
        runner = self.start_qcluster_command()
        worker = self.idle_worker(runner)
        stat = self.stat(runner)

        os.kill(worker, signal.SIGKILL)

        self.assert_exits_in_time(runner, 70)
        self.assert_all_gone(stat)
        self.assertRegex(
            self.logs(),
            r"CRITICAL worker \S+ died \(exit code -9, SIGKILL\), stopping the "
            r"cluster with exit code 70",
        )

    def test_exits_with_0_when_the_whole_process_group_gets_sigterm(self):
        runner = self.start_qcluster_command()
        self.idle_worker(runner)
        stat = self.stat(runner)

        os.killpg(runner.pid, signal.SIGTERM)

        self.assert_exits_in_time(runner, 0)
        self.assert_all_gone(stat)

    def test_exits_with_0_when_sigterm_reaches_the_sentinel_first(self):
        runner = self.start_qcluster_command()
        self.idle_worker(runner)
        stat = self.stat(runner)

        os.kill(stat.sentinel, signal.SIGTERM)
        # late enough for the command to see its sentinel gone first
        time.sleep(0.2)
        os.kill(runner.pid, signal.SIGTERM)

        self.assert_exits_in_time(runner, 0)

    def test_exits_with_0_when_sigterm_follows_the_death_of_a_worker_at_once(self):
        runner = self.start_qcluster_command()
        worker = self.idle_worker(runner)
        stat = self.stat(runner)

        os.kill(worker, signal.SIGKILL)
        os.kill(runner.pid, signal.SIGTERM)

        # the stop procedure would wait forever for a worker to read its pill
        self.assert_exits_in_time(runner, 0)
        self.assert_all_gone(stat)

    def assert_exits_with_0_when_it_dies_during_the_stop(self, victim):
        self.buffer_logs()
        runner = self.start_qcluster_command()
        self.idle_worker(runner)
        self.run_task("time.sleep", 60)
        self.stat(runner, lambda stat: self.broker.lock_size() == 1)
        # taken from the broker, and a moment later by the worker
        time.sleep(0.5)

        os.kill(runner.pid, signal.SIGTERM)
        stat = self.stat(runner, lambda stat: stat.status == Conf.STOPPING)
        # the guard loop is over: the stop procedure starts with the pusher
        self.assertTrue(wait_until(lambda: not is_running(stat.pusher), 10))
        os.kill(victim(stat), signal.SIGKILL)

        # a stop was requested, so nobody has to start the cluster again
        self.assert_exits_in_time(runner, 0)
        self.assert_all_gone(stat)
        self.assertRegex(
            self.logs(),
            r"CRITICAL .+ died \(exit code -9, SIGKILL\), stopping the "
            r"cluster with exit code 70",
        )

    def test_exits_with_0_when_a_worker_dies_during_the_stop(self):
        self.assert_exits_with_0_when_it_dies_during_the_stop(
            lambda stat: stat.workers[0]
        )

    def test_exits_with_0_when_the_monitor_dies_during_the_stop(self):
        self.assert_exits_with_0_when_it_dies_during_the_stop(lambda stat: stat.monitor)

    def assert_exits_with_1_when_the_sentinel_ends_before_it_is_up(self):
        patcher = mock.patch.object(
            type(self.broker), "ping", side_effect=ConnectionError("unreachable")
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        runner = multiprocessing.Process(target=run_qcluster_command)
        runner.start()
        self.pids.add(runner.pid)

        self.assert_exits_in_time(runner, 1)
        self.assertIn("could not start, its sentinel ended (exit code 1)", self.logs())

    def test_exits_with_1_when_the_sentinel_ends_before_it_is_up(self):
        self.assert_exits_with_1_when_the_sentinel_ends_before_it_is_up()

    def test_exits_with_1_when_the_sentinel_ends_before_it_is_up_while_disabled(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=False)
        self.assert_exits_with_1_when_the_sentinel_ends_before_it_is_up()

    def test_exits_with_0_on_sigterm_and_stops_the_cluster_gracefully(self):
        runner = self.start_qcluster_command()
        self.idle_worker(runner)
        stat = self.stat(runner)

        os.kill(runner.pid, signal.SIGTERM)

        self.assert_exits_in_time(runner, 0, 30)
        self.assert_all_gone(stat)
        self.assertIn("has stopped", self.logs())

    def test_exits_with_137_when_the_sentinel_is_killed_and_leaves_its_children(self):
        runner = self.start_qcluster_command()
        self.idle_worker(runner)
        stat = self.stat(runner)

        os.kill(stat.sentinel, signal.SIGKILL)

        self.assert_exits_in_time(runner, 137)
        # known limitation: nobody is left to stop the children of the sentinel
        self.assertTrue(is_running(stat.workers[0]))
        self.assertTrue(is_running(stat.pusher))
        self.assertTrue(is_running(stat.monitor))
