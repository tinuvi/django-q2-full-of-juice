import multiprocessing
import os
import shutil
import signal
import tempfile
import time
import uuid
from datetime import timedelta
from multiprocessing import Event
from pathlib import Path
from unittest import mock

from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from django_q import cluster as cluster_module
from django_q.brokers import get_broker
from django_q.cluster import Sentinel
from django_q.conf import Conf
from django_q.heartbeat import Heartbeat
from django_q.models import OrmQ, Schedule, Task
from django_q.scheduler import due_schedules
from django_q.signals import pre_enqueue
from django_q.status import Stat
from tests.test_abnormal_death import (
    LOGGER_NAME,
    RealClusterTestCase,
    SentinelUnitTestCase,
    is_running,
    run_qcluster_command,
    wait_until,
)

LONG_AGO = 1_000_000_000


class HeartbeatDirectoryMixin:
    def setUp(self):
        super().setUp()
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.path = self.directory / "heartbeat"

    def leave_from_a_previous_run(self):
        self.path.touch()
        os.utime(self.path, (LONG_AGO, LONG_AGO))


class HeartbeatTests(HeartbeatDirectoryMixin, SimpleTestCase):
    def test_does_nothing_without_a_path(self):
        for path in (None, ""):
            with self.subTest(path=path):
                heartbeat = Heartbeat(path)
                heartbeat.prepare()
                heartbeat.beat()
        self.assertEqual(os.listdir(self.directory), [])

    def test_is_off_by_default(self):
        self.assertIsNone(Conf.HEARTBEAT_FILE)

    def test_a_beat_creates_the_file_and_then_updates_its_date(self):
        heartbeat = Heartbeat(str(self.path))
        heartbeat.beat()
        self.assertEqual(self.path.stat().st_size, 0)
        os.utime(self.path, (LONG_AGO, LONG_AGO))

        heartbeat.beat()

        self.assertAlmostEqual(self.path.stat().st_mtime, time.time(), delta=5)

    def test_prepare_removes_the_file_of_a_previous_run(self):
        self.leave_from_a_previous_run()

        Heartbeat(self.path).prepare()

        self.assertEqual(os.listdir(self.directory), [])

    def test_prepare_never_shows_the_file(self):
        # not even while it tests whether it can be written
        with mock.patch("os.open", wraps=os.open) as opened:
            Heartbeat(self.path).prepare()

        paths = [str(call.args[0]) for call in opened.call_args_list]
        self.assertTrue(paths, "the directory was not tested")
        self.assertNotIn(str(self.path), paths)
        self.assertEqual(os.listdir(self.directory), [])

    def test_prepare_refuses_a_directory_that_does_not_exist(self):
        path = self.directory / "missing" / "heartbeat"

        with self.assertRaisesMessage(ImproperlyConfigured, str(path)):
            Heartbeat(path).prepare()

    def test_prepare_refuses_a_directory_it_can_not_write_to(self):
        # the suite may run as root, whom permissions do not stop
        denied = PermissionError(13, "Permission denied")
        with (
            mock.patch("django_q.heartbeat.tempfile.TemporaryFile", side_effect=denied),
            self.assertRaisesMessage(ImproperlyConfigured, "Permission denied"),
        ):
            Heartbeat(self.path).prepare()

    def test_prepare_refuses_a_leftover_it_can_not_remove(self):
        self.leave_from_a_previous_run()
        denied = PermissionError(1, "Operation not permitted")
        with (
            mock.patch.object(Path, "unlink", side_effect=denied),
            self.assertRaisesMessage(ImproperlyConfigured, "Operation not permitted"),
        ):
            Heartbeat(self.path).prepare()

    def test_prepare_never_deletes_what_is_not_a_heartbeat(self):
        document = self.directory / "document"
        document.write_text("important")
        folder = self.directory / "folder"
        folder.mkdir()
        link = self.directory / "link"
        link.symlink_to(document)

        for path in (document, folder, link):
            with (
                self.subTest(path=path.name),
                self.assertRaisesMessage(ImproperlyConfigured, "not an empty file"),
            ):
                Heartbeat(path).prepare()

        self.assertEqual(document.read_text(), "important")
        self.assertEqual(
            sorted(os.listdir(self.directory)), ["document", "folder", "link"]
        )

    def test_a_streak_of_failures_is_logged_once(self):
        heartbeat = Heartbeat(self.directory / "folder" / "heartbeat")

        with self.assertLogs(LOGGER_NAME, "INFO") as logs:
            for __ in range(3):
                heartbeat.beat()
            heartbeat.path.parent.mkdir()
            for __ in range(3):
                heartbeat.beat()
            shutil.rmtree(heartbeat.path.parent)
            for __ in range(3):
                heartbeat.beat()

        self.assertEqual(
            [(record.levelname, record.args[0]) for record in logs.records],
            [
                ("ERROR", heartbeat.path),
                ("INFO", heartbeat.path),
                ("ERROR", heartbeat.path),
            ],
        )
        self.assertIn("No such file or directory", logs.output[0])


class SentinelHeartbeatTests(HeartbeatDirectoryMixin, TransactionTestCase):
    """Runs the sentinel in this process, with real workers."""

    def setUp(self):
        super().setUp()
        self.broker = get_broker(f"heartbeat_{uuid.uuid4().hex}")
        self.addCleanup(self.broker.delete_queue)
        for name, value in {
            "HEARTBEAT_FILE": str(self.path),
            "WORKERS": 1,
            "SCHEDULER": False,
            "GUARD_CYCLE": 0.05,
        }.items():
            patcher = mock.patch.object(Conf, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        self.start_event = Event()
        self.stop_event = Event()

    def run_sentinel(self):
        Sentinel(
            self.stop_event, self.start_event, uuid.uuid4(), self.broker, start=True
        )

    def test_the_file_shows_up_only_once_the_cluster_is_up(self):
        self.leave_from_a_previous_run()
        seen = {}
        ping, spawn = type(self.broker).ping, Sentinel.spawn_process

        def record_ping(broker):
            seen["ping"] = self.path.exists()
            return ping(broker)

        def record_spawn(sentinel, target, *args):
            process = spawn(sentinel, target, *args)
            seen[f"{target.__name__} started"] = self.path.exists()
            return process

        def record_running(sentinel, *args):
            seen["running"] = self.path.exists()
            self.stop_event.set()

        with (
            mock.patch.object(type(self.broker), "ping", record_ping),
            mock.patch.object(Sentinel, "spawn_process", record_spawn),
            mock.patch.object(Sentinel, "check_worker", record_running),
        ):
            self.run_sentinel()

        self.assertEqual(
            seen,
            {
                "ping": False,
                "worker started": False,
                "monitor started": False,
                "pusher started": False,
                "running": True,
            },
        )

    def test_every_guard_cycle_updates_the_date(self):
        dates = []

        def count_cycles(sentinel, *args):
            dates.append(self.path.stat().st_mtime)
            os.utime(self.path, (LONG_AGO, LONG_AGO))
            if len(dates) == 5:
                self.stop_event.set()

        with mock.patch.object(Sentinel, "check_worker", count_cycles):
            self.run_sentinel()

        self.assertEqual(len(dates), 5)
        for date in dates:
            self.assertAlmostEqual(date, time.time(), delta=30)

    def count_laps_until_the_stop(self, laps):
        """How many times the guard loop runs when it is told to stop in this lap."""
        ran = []

        def stop_in_time(sentinel, *args):
            ran.append(1)
            if len(ran) >= laps:
                self.stop_event.set()
            if len(ran) > laps + 5:
                raise AssertionError("the guard loop does not end")

        with mock.patch.object(Sentinel, "check_worker", stop_in_time):
            self.run_sentinel()
        return len(ran)

    def test_the_guard_loop_ends_in_the_lap_of_the_stop(self):
        # with a guard cycle as long as the interval, every lap runs the scheduler
        for interval in (30, Conf.GUARD_CYCLE):
            for laps in (1, 3):
                with (
                    self.subTest(interval=interval, laps=laps),
                    mock.patch.object(cluster_module, "SCHEDULER_INTERVAL", interval),
                    mock.patch.object(cluster_module, "scheduler") as scheduler,
                    mock.patch.object(Conf, "SCHEDULER", True),
                ):
                    self.stop_event.clear()
                    self.assertEqual(self.count_laps_until_the_stop(laps), laps)
                    self.assertEqual(
                        scheduler.call_count, 0 if interval == 30 else laps
                    )

    def test_the_guard_loop_runs_once_even_when_already_told_to_stop(self):
        self.stop_event.set()

        self.assertEqual(self.count_laps_until_the_stop(1), 1)

    def test_a_write_error_does_not_end_the_cluster(self):
        cycles = []

        def lose_the_directory(sentinel, *args):
            cycles.append(sentinel.pusher.is_alive())
            shutil.rmtree(self.directory, ignore_errors=True)
            if len(cycles) == 5:
                self.stop_event.set()

        with (
            mock.patch.object(Sentinel, "check_worker", lose_the_directory),
            self.assertLogs(LOGGER_NAME, "ERROR") as logs,
        ):
            self.run_sentinel()

        self.assertEqual(cycles, [True] * 5)
        self.assertEqual(len(logs.records), 1)
        self.assertIn(str(self.path), logs.output[0])

    def test_a_leftover_is_removed_even_if_the_cluster_does_not_start(self):
        self.leave_from_a_previous_run()
        unreachable = ConnectionError("unreachable")
        with (
            mock.patch.object(type(self.broker), "ping", side_effect=unreachable),
            self.assertRaises(ConnectionError),
        ):
            self.run_sentinel()

        self.assertFalse(self.path.exists())


class ClusterHeartbeatTests(HeartbeatDirectoryMixin, RealClusterTestCase):
    def setUp(self):
        super().setUp()
        self.patch_conf(HEARTBEAT_FILE=str(self.path), GUARD_CYCLE=0.1)

    def longest_silence(self, is_over, timeout=30):
        """Seconds the file went without a new date until `is_over`."""
        longest = 0
        deadline = time.monotonic() + timeout
        while not is_over():
            self.assertLess(time.monotonic(), deadline, "the cluster did not stop")
            longest = max(longest, time.time() - self.path.stat().st_mtime)
            time.sleep(0.02)
        return longest

    def stop_during_a_task(self, waiting_tasks, payload=None, seconds=3):
        """A cluster that was told to stop, with its only worker in a task."""
        cluster = self.start_cluster()
        started = f"{self.queue}:{uuid.uuid4().hex}"
        task = "tests.tasks.report_pid_and_sleep"
        self.run_task(task, started, seconds)
        self.assertTrue(wait_until(lambda: cache.get(started), 10))
        for number in range(waiting_tasks):
            self.run_task(task, f"{self.queue}:{number}", 0, payload)
        self.assertTrue(
            wait_until(
                lambda: self.stat(cluster).task_q_size
                == min(waiting_tasks, Conf.QUEUE_LIMIT),
                10,
            ),
            "the pusher did not pick up the tasks",
        )
        cluster.stop_event.set()
        return cluster

    def assert_goes_on(self, cluster):
        silence = self.longest_silence(lambda: not cluster.sentinel.is_alive())
        self.assertEqual(cluster.sentinel.exitcode, 0)
        self.assertLess(silence, 1.5)

    def assert_exits_when_killed(self, cluster, pusher_is_gone=True):
        """Kill the worker once the stop procedure is waiting, and not before."""
        stat = self.find_stat(cluster)
        if pusher_is_gone:
            self.assertTrue(wait_until(lambda: not is_running(stat.pusher), 10))
        time.sleep(1)
        self.assertTrue(cluster.sentinel.is_alive())
        self.assertEqual(is_running(stat.pusher), not pusher_is_gone)

        os.kill(stat.workers[0], signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, Conf.ABNORMAL_DEATH_EXIT_CODE)

    def test_goes_on_while_the_cluster_waits_for_a_task_to_stop(self):
        self.assert_goes_on(self.stop_during_a_task(waiting_tasks=0))

    def test_goes_on_while_the_task_queue_is_full(self):
        # no room for what tells the workers to stop until one of them is done
        self.patch_conf(QUEUE_LIMIT=1)
        self.assert_goes_on(self.stop_during_a_task(waiting_tasks=1))

    def test_a_death_while_the_task_queue_is_full_ends_the_cluster(self):
        self.patch_conf(QUEUE_LIMIT=1, EXIT_ON_ABNORMAL_DEATH=True)
        self.assert_exits_when_killed(self.stop_during_a_task(1, seconds=60))

    def test_goes_on_while_the_pipe_of_the_task_queue_is_full(self):
        # there is room in the queue, but the task takes the 16 pages of its pipe
        self.patch_conf(QUEUE_LIMIT=10)
        self.assert_goes_on(self.stop_during_a_task(1, payload="x" * 62_500))

    def test_a_death_while_the_pipe_of_the_task_queue_is_full_ends_the_cluster(self):
        self.patch_conf(QUEUE_LIMIT=10, EXIT_ON_ABNORMAL_DEATH=True)
        self.assert_exits_when_killed(
            self.stop_during_a_task(1, payload="x" * 62_500, seconds=60)
        )

    def test_goes_on_while_the_pusher_is_still_handing_over_tasks(self):
        # three times what the pipe takes: the pusher can not leave
        self.patch_conf(QUEUE_LIMIT=10)
        self.assert_goes_on(self.stop_during_a_task(1, payload="x" * 200_000))

    def test_a_death_while_the_pusher_hands_over_tasks_ends_the_cluster(self):
        # the pusher waits for room in the queue, or at its exit for room in the pipe
        for limit, waiting, payload in ((1, 3, None), (10, 1, "x" * 200_000)):
            with self.subTest(queue_limit=limit):
                self.patch_conf(QUEUE_LIMIT=limit, EXIT_ON_ABNORMAL_DEATH=True)
                cluster = self.stop_during_a_task(waiting, payload, seconds=60)
                self.assert_exits_when_killed(cluster, pusher_is_gone=False)
                self.broker.delete_queue()

    def test_a_death_is_seen_up_to_the_removal_of_the_worker(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        # as if it always died right after the check of the stop procedure
        with mock.patch.object(Sentinel, "exit_on_death_while_stopping"):
            cluster = self.stop_during_a_task(0, seconds=60)
        self.assert_exits_when_killed(cluster)

    def test_a_death_of_the_monitor_with_results_to_save_ends_the_cluster(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        self.track_saved_results(slow_task_name="slow-to-save", slow_seconds=60)
        cluster = self.start_cluster()
        self.run_task("math.floor", 1.5, task_name="slow-to-save")
        self.assert_processed(f"{self.queue}:saved:slow-to-save")
        monitor = self.find_stat(cluster).monitor
        cluster.stop_event.set()
        self.assertTrue(
            wait_until(lambda: "waiting for the monitor" in self.logs(), 10)
        )

        os.kill(monitor, signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, Conf.ABNORMAL_DEATH_EXIT_CODE)

    def test_goes_on_while_the_monitor_saves_the_last_result(self):
        self.track_saved_results(slow_task_name="slow-to-save", slow_seconds=3)
        cluster = self.start_cluster()
        self.run_task("math.floor", 1.5, task_name="slow-to-save")
        self.assert_processed(f"{self.queue}:saved:slow-to-save")

        cluster.stop_event.set()

        self.assert_goes_on(cluster)

    def start_a_long_round(self, schedules):
        """A cluster whose scheduler takes 0.1 seconds for each of these schedules."""
        self.patch_conf(SCHEDULER=True)
        patcher = mock.patch.object(cluster_module, "SCHEDULER_INTERVAL", 0.1)
        patcher.start()
        self.addCleanup(patcher.stop)

        def take_a_moment(sender, task, **kwargs):
            time.sleep(0.1)

        pre_enqueue.connect(take_a_moment)
        self.addCleanup(pre_enqueue.disconnect, take_a_moment)
        Schedule.objects.bulk_create(
            Schedule(func="math.floor", args="1.5", cluster=self.queue)
            for _ in range(schedules)
        )
        # not to be shared with the processes of the cluster
        connection.close()
        runner = self.start_qcluster_command()
        self.assertTrue(wait_until(lambda: len(due_schedules()) < schedules - 5, 10))
        return runner

    def test_goes_on_during_a_long_round_of_the_scheduler(self):
        runner = self.start_a_long_round(300)
        over = time.monotonic() + 3
        before = self.stat(runner).timestamp

        silence = self.longest_silence(lambda: time.monotonic() > over)

        self.assertLess(silence, 1)
        # the status too, and it is still the same round
        self.assertGreater(self.stat(runner).timestamp, before + timedelta(seconds=2))
        self.assertGreater(len(due_schedules()), 100)

    def test_a_long_round_of_the_scheduler_does_not_leave_the_cluster_without_workers(
        self,
    ):
        self.patch_conf(RECYCLE=1)
        self.start_a_long_round(300)

        # each of them by a new worker
        self.assertTrue(wait_until(lambda: Task.objects.count() >= 10, 15))
        self.assertGreater(len(due_schedules()), 100)

    def test_a_death_during_a_long_round_of_the_scheduler_ends_the_cluster(self):
        self.patch_conf(EXIT_ON_ABNORMAL_DEATH=True)
        runner = self.start_a_long_round(300)

        os.kill(self.stat(runner).workers[0], signal.SIGKILL)

        self.assert_exits_in_time(runner, Conf.ABNORMAL_DEATH_EXIT_CODE)
        self.assertGreater(len(due_schedules()), 100)

    def test_a_long_round_of_the_scheduler_ends_when_the_cluster_stops(self):
        runner = self.start_a_long_round(300)

        os.kill(runner.pid, signal.SIGTERM)

        self.assert_exits_in_time(runner, 0, 10)
        left = len(due_schedules())
        self.assertGreater(left, 200)
        # nothing was lost on the way
        self.assertEqual(left, Schedule.objects.count())
        ran = Task.objects.count() + OrmQ.objects.filter(key=self.queue).count()
        self.assertEqual(ran + left, 300)

    def test_qcluster_fails_when_the_file_can_not_be_written(self):
        path = self.directory / "missing" / "heartbeat"
        self.patch_conf(HEARTBEAT_FILE=str(path))
        runner = multiprocessing.Process(target=run_qcluster_command)
        runner.start()
        self.pids.add(runner.pid)

        self.assert_exits_in_time(runner, 1)
        self.assertIn("could not start, its sentinel ended (exit code 1)", self.logs())

    def test_works_with_qcluster(self):
        self.leave_from_a_previous_run()
        runner = self.start_qcluster_command()

        self.assertAlmostEqual(self.path.stat().st_mtime, time.time(), delta=5)
        self.assert_cluster_works()

        os.kill(runner.pid, signal.SIGTERM)
        self.assert_exits_in_time(runner, 0, 30)


class BetweenSchedulesTests(SentinelUnitTestCase):
    def test_does_the_work_of_the_guard_at_most_once_in_a_guard_cycle(self):
        self.patch_conf(GUARD_CYCLE=0.5)
        clock = self.patch(cluster_module, "monotonic", return_value=100)
        beat = self.patch(self.sentinel.heartbeat, "beat")
        save = self.patch(Stat, "save")
        check = self.patch(self.sentinel, "check_processes")
        self.sentinel.report()

        for seconds, reports in ((0, 1), (0.4, 1), (0.5, 2), (0.9, 2), (1.1, 3)):
            clock.return_value = 100 + seconds
            self.assertTrue(self.sentinel.go_on_with_the_round())
            self.assertEqual(beat.call_count, reports, seconds)
            self.assertEqual(save.call_count, reports, seconds)
            self.assertEqual(check.call_count, reports - 1, seconds)

    def test_a_slow_check_does_not_ask_for_another_one_right_after(self):
        self.patch_conf(GUARD_CYCLE=0.5)
        clock = self.patch(cluster_module, "monotonic", return_value=100)

        def take_two_seconds(process, cycle):
            clock.return_value += 2

        check = self.patch(self.sentinel, "check_worker", side_effect=take_two_seconds)
        self.add_worker(alive=True)
        self.sentinel.check_processes()

        self.assertTrue(self.sentinel.go_on_with_the_round())

        check.assert_called_once()

    def test_a_request_to_stop_ends_the_round(self):
        self.sentinel.report()
        self.sentinel.stop_event.set()

        self.assertFalse(self.sentinel.go_on_with_the_round())


class TimeoutOfTheGuardTests(SentinelUnitTestCase):
    """The real guard loop, with a clock that only moves when the loop waits."""

    # what the worker adds to the timeout, so that its own alarm comes first
    BUFFER = 3

    def seconds_until_replaced(self, timeout, guard_cycle, schedules, seconds_each):
        """How long a worker that is stuck in a task lasts, with schedules always due."""
        self.sentinel.stop_event.clear()
        self.sentinel.pool = []
        worker = self.add_worker(alive=True, timer=timeout + self.BUFFER)
        now = [1000.0]
        replaced_after = []
        long_enough = 3 * (timeout + 2 * guard_cycle)

        def wait(seconds):
            now[0] += seconds
            if now[0] > 1000 + long_enough:
                self.sentinel.stop_event.set()
            if now[0] > 1000 + 2 * long_enough:
                self.fail("the guard loop does not end")

        def run_the_schedules(broker, go_on):
            for __ in range(schedules):
                if not go_on():
                    return
                wait(seconds_each)

        def replace(process):
            self.assertIs(process, worker)
            replaced_after.append(now[0] - 1000)
            self.sentinel.pool = []
            self.sentinel.stop_event.set()

        with (
            mock.patch.object(Conf, "GUARD_CYCLE", guard_cycle),
            mock.patch.object(Conf, "SCHEDULER", True),
            mock.patch.object(cluster_module, "monotonic", lambda: now[0]),
            mock.patch.object(cluster_module, "sleep", wait),
            mock.patch.object(cluster_module, "scheduler", run_the_schedules),
            mock.patch.object(self.sentinel, "reincarnate", replace),
            mock.patch.object(self.sentinel, "stop"),
            # the cache and the disk take their time too
            mock.patch.object(Stat, "save", lambda stat: wait(0.002)),
        ):
            self.sentinel.guard()
        return replaced_after[0] if replaced_after else None

    def test_a_stuck_worker_is_replaced_after_its_timeout_and_never_before(self):
        # one that is over at once, and one that takes longer than most timeouts
        rounds = ((1, 0.01), (10_000, 0.01))
        for timeout in (57, 60, 300):
            for guard_cycle in (0.1, 0.2, 0.3, 0.5, 0.7, 2, 5, 7, 10, 15, 30, 45):
                for schedules, seconds_each in rounds:
                    with self.subTest(
                        timeout=timeout, guard_cycle=guard_cycle, schedules=schedules
                    ):
                        seconds = self.seconds_until_replaced(
                            timeout, guard_cycle, schedules, seconds_each
                        )

                        self.assertIsNotNone(seconds, "it is never replaced")
                        # the timer is a 32 bits float
                        self.assertGreater(seconds, timeout + self.BUFFER - 0.1)
                        self.assertLess(
                            seconds,
                            1.25 * (timeout + self.BUFFER) + 2 * guard_cycle,
                        )


class StatValidityTests(TransactionTestCase):
    def test_follows_the_guard_cycle(self):
        sentinel = Sentinel(Event(), Event(), uuid.uuid4(), get_broker(), start=False)
        for guard_cycle, validity in ((0.5, 11), (5, 20), (0.7, 12), (59, 128)):
            with (
                self.subTest(guard_cycle=guard_cycle),
                mock.patch.object(Conf, "GUARD_CYCLE", guard_cycle),
                mock.patch.object(type(sentinel.broker), "set_stat") as set_stat,
            ):
                Stat(sentinel).save()
                self.assertEqual(set_stat.call_args.args[2], validity)
