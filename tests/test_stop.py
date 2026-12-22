"""The stop procedure when workers leave with tasks still ahead of their pills."""

import os
import signal
import time
import uuid
from unittest.mock import Mock, patch

from django.core.cache import cache

from django_q.cluster import Sentinel
from django_q.conf import Conf
from tests.test_abnormal_death import (
    FakeProcess,
    RealClusterTestCase,
    SentinelUnitTestCase,
    wait_until,
)


class ReplaceWorkersTests(SentinelUnitTestCase):
    def test_only_who_left_to_recycle_or_after_a_timeout(self):
        alive = {"alive": True}
        recycled = {"exitcode": 0, "timer": -2}
        timed_out = {"exitcode": 0, "timer": 0}
        read_its_pill = {"exitcode": 0, "timer": -1}
        failed = {"exitcode": 1, "timer": 30}
        killed = {"exitcode": -signal.SIGKILL, "timer": 30}
        never_started = {"exitcode": None, "timer": -1}
        cases = (
            # the pool, which of them are replaced, and which are gone for good
            ([alive, recycled, timed_out], [1, 2], []),
            ([read_its_pill, recycled], [1], [0]),
            ([failed, recycled], [1], [0]),
            # the queue may be locked, and a new worker would wait for good
            ([recycled, killed], [], [0, 1]),
            ([recycled, never_started], [0], [1]),
            ([], [], []),
        )
        for pool, replaced, gone in cases:
            with self.subTest(pool=pool):
                self.spawn_worker.reset_mock()
                self.sentinel.worker_was_killed = False
                self.sentinel.pool = []
                workers = [self.add_worker(**worker) for worker in pool]

                left = self.sentinel.replace_workers()

                self.assertEqual(self.spawn_worker.call_count, len(replaced))
                self.assertEqual(left, [workers[number] for number in gone])
                for number, worker in enumerate(workers):
                    self.assertEqual(
                        worker in self.sentinel.pool, number not in replaced
                    )

    def test_who_leaves_during_the_check_is_left_for_the_next_one(self):
        worker = self.add_worker(exitcode=0, timer=-2)
        worker.is_alive = Mock(side_effect=[True, False, False])

        # not gone for good: it was not replaced yet
        self.assertEqual(self.sentinel.replace_workers(), [])
        self.spawn_worker.assert_not_called()

        self.sentinel.replace_workers()
        self.spawn_worker.assert_called_once_with()

    def test_a_killed_worker_is_remembered(self):
        self.sentinel.pool = [FakeProcess(exitcode=-signal.SIGKILL, timer=-1)]
        self.sentinel.replace_workers()
        self.sentinel.pool = [FakeProcess(exitcode=0, timer=-2)]

        self.sentinel.replace_workers()

        self.spawn_worker.assert_not_called()


class StopWithTasksTests(RealClusterTestCase):
    def setUp(self):
        super().setUp()
        self.patch_conf(GUARD_CYCLE=0.1, RECYCLE=1)

    def stop_while_busy(
        self, waiting, payload=None, seconds=3, waiting_seconds=0, **options
    ):
        """
        Stops a cluster whose workers are all in a task, with others waiting. Returns
        how many of these ran.
        """
        task = "tests.tasks.report_pid_and_sleep"
        cluster = self.start_cluster()
        busy = [f"{self.queue}:{uuid.uuid4().hex}" for _ in range(Conf.WORKERS)]
        for marker in busy:
            self.run_task(task, marker, seconds, **options)
        self.assertTrue(wait_until(lambda: all(map(cache.get, busy)), 10))
        markers = [f"{self.queue}:{uuid.uuid4().hex}" for _ in range(waiting)]
        for marker in markers:
            self.run_task(task, marker, waiting_seconds, payload)
        in_the_queue = min(waiting, Conf.QUEUE_LIMIT)
        self.stat(cluster, lambda stat: stat.task_q_size == in_the_queue)

        cluster.stop_event.set()

        self.assert_exits_in_time(cluster.sentinel, 0, 20)
        return len([marker for marker in markers if cache.get(marker)])

    def assert_every_task_runs(self, waiting, **kwargs):
        ran = self.stop_while_busy(waiting, **kwargs)

        # what the cluster took is done, and not left there until `retry`
        self.assertEqual(self.broker.lock_size(), 0)
        # the pusher may not have taken all of them from the broker
        self.assertEqual(ran + self.broker.queue_size(), waiting)
        self.assertGreater(ran, 0)

    def test_the_pusher_waits_for_room_in_the_queue(self):
        self.patch_conf(QUEUE_LIMIT=1)
        self.assert_every_task_runs(waiting=3)

    def test_the_pusher_waits_for_room_in_the_pipe(self):
        self.patch_conf(QUEUE_LIMIT=10)
        self.assert_every_task_runs(waiting=1, payload="x" * 200_000)

    def test_the_pill_waits_for_room_in_the_queue(self):
        self.patch_conf(QUEUE_LIMIT=1)
        self.assert_every_task_runs(waiting=1)

    def test_the_pill_waits_for_room_in_the_pipe(self):
        self.patch_conf(QUEUE_LIMIT=10)
        self.assert_every_task_runs(waiting=1, payload="x" * 62_500)

    def test_the_tasks_are_ahead_of_the_pill(self):
        self.patch_conf(QUEUE_LIMIT=10)
        self.assert_every_task_runs(waiting=4)

    def test_the_last_worker_leaves_right_after_the_check(self):
        self.patch_conf(QUEUE_LIMIT=10)
        check = Sentinel.replace_workers

        def check_and_wait_for_it_to_leave(sentinel):
            gone = check(sentinel)
            if not sentinel.pusher.is_alive():
                for process in list(sentinel.pool):
                    process.join(5)
            return gone

        with patch.object(Sentinel, "replace_workers", check_and_wait_for_it_to_leave):
            self.assert_every_task_runs(waiting=2)

    def test_the_tasks_run_at_the_same_time_up_to_the_end(self):
        """One after the other, the last ones could wait for longer than `retry`."""
        self.patch_conf(QUEUE_LIMIT=16, WORKERS=4)
        started = time.monotonic()

        self.assert_every_task_runs(waiting=12, waiting_seconds=1, seconds=4)

        # 4 seconds and then 3, instead of 12
        self.assertLess(time.monotonic() - started, 14)

    def test_an_idle_worker_is_killed_and_the_other_recycles(self):
        """The idle one had the lock of the queue: whoever takes its place waits."""
        self.patch_conf(QUEUE_LIMIT=10, WORKERS=2, EXIT_ON_ABNORMAL_DEATH=False)
        put = Sentinel.put_while_reporting

        def kill_the_idle_worker(sentinel, queue, item):
            for process in sentinel.pool:
                if process.is_alive() and process.timer.value == -1:
                    process.kill()
                    process.join()
            put(sentinel, queue, item)

        marker = f"{self.queue}:{uuid.uuid4().hex}"
        with patch.object(Sentinel, "put_while_reporting", kill_the_idle_worker):
            cluster = self.start_cluster()
        self.run_task("tests.tasks.report_pid_and_sleep", marker, 4, timeout=30)
        self.assertTrue(wait_until(lambda: cache.get(marker), 10))

        cluster.stop_event.set()

        self.assert_exits_in_time(cluster.sentinel, 0, 15)

    def test_more_pills_than_room_in_the_queue(self):
        self.patch_conf(QUEUE_LIMIT=1, WORKERS=3)
        self.assert_every_task_runs(waiting=2)

    def test_a_task_that_no_one_reads_does_not_hold_the_end(self):
        """It is in the pipe, with the pill, when the only worker is killed."""
        self.patch_conf(QUEUE_LIMIT=10, RECYCLE=500, EXIT_ON_ABNORMAL_DEATH=False)
        marker, waiting = (f"{self.queue}:{uuid.uuid4().hex}" for _ in range(2))
        cluster = self.start_cluster()
        self.run_task("tests.tasks.report_pid_and_sleep", marker, 60)
        self.assertTrue(wait_until(lambda: cache.get(marker), 10))
        self.run_task("tests.tasks.report_pid_and_sleep", waiting, 0)
        stat = self.stat(cluster, lambda stat: stat.task_q_size == 1)
        cluster.stop_event.set()
        # the task and the pill
        self.stat(cluster, lambda stat: stat.task_q_size == 2)

        os.kill(stat.workers[0], signal.SIGKILL)

        self.assert_exits_in_time(cluster.sentinel, 0, 5)
        # the broker hands both of them out again after `retry`
        self.assertIsNone(cache.get(waiting))
        self.assertEqual(self.broker.lock_size(), 2)

    def test_the_last_worker_leaves_after_a_timeout(self):
        self.patch_conf(QUEUE_LIMIT=1, RECYCLE=500)

        ran = self.stop_while_busy(waiting=1, seconds=60, timeout=2)

        self.assertEqual(ran, 1)
        # the one that timed out is tried again after `retry`, as always
        self.assertEqual(self.broker.lock_size(), 1)
