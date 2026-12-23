import json
import multiprocessing
import os
import signal
import subprocess
import sys
import uuid
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from django_q import cluster as cluster_module
from django_q import processes
from django_q.brokers import get_broker
from django_q.cluster import Cluster, Sentinel
from django_q.conf import Conf
from django_q.models import Task
from django_q.queues import Queue
from django_q.tasks import async_task

# The heap of Django alone has several times this number of objects. Without the
# setting only the few hundred the interpreter froze by itself are.
MANY_OBJECTS = 10_000

# Runs a whole cluster, and a task in sync mode, in a process that started nothing yet
RUN_CLUSTER = """
import gc, json, multiprocessing, os

import django
django.setup()
from django.core.management import call_command
from django_q.conf import Conf
from django_q.tasks import async_task

# what an application registers, so it runs in every process that forks
os.register_at_fork(
    before=lambda: os.write(1, f"fork {gc.get_freeze_count()}\\n".encode())
)
Conf.QSIZE
async_task("math.floor", 1.5, sync=True, cluster="another")
print("before", multiprocessing.get_start_method(allow_none=True))
call_command("qcluster", run_once=True)
print("after", multiprocessing.get_start_method(allow_none=True))
"""

# A supervisor that stops the cluster in the middle of the first fork
STOP_DURING_THE_FORK = """
import os, signal

import django
django.setup()
from django.core.management import call_command

parent = os.getpid()
def stop():
    if os.getpid() == parent:
        os.kill(parent, signal.SIGTERM)
os.register_at_fork(before=stop)
call_command("qcluster")
"""

# A process with something in its database session, such as a lock, starts a cluster
START_WITH_A_SESSION = """
import django
django.setup()
from django.core.management import call_command
from django.db import connection

with connection.cursor() as cursor:
    cursor.execute("SET application_name TO 'mine'")
    call_command("qcluster", run_once=True)
with connection.cursor() as cursor:
    cursor.execute("SHOW application_name")
    print("session", cursor.fetchone()[0] == "mine")
"""

# Everything a process that never starts a cluster does with the library
USE_LIBRARY = """
import django
django.setup()
from django_q.tasks import async_task
from django_q import admin, cluster, monitor, processes, scheduler, worker
from django_q.conf import Conf
async_task("math.floor", 1.5)
async_task("math.floor", 1.5, sync=True)
Conf.QSIZE
"""

EFFECTIVE_START_METHOD = """
import multiprocessing
import django
django.setup()
from django_q import processes
processes.check_settings()
print(processes.effective_start_method(), multiprocessing.get_start_method(allow_none=True))
multiprocessing.set_start_method("spawn")
print(processes.effective_start_method())
"""


class StandaloneTestCase(TransactionTestCase):
    """Runs code in an interpreter of its own, on the database of the tests."""

    def setUp(self):
        super().setUp()
        self.queue = f"start_method_{uuid.uuid4().hex}"
        self.broker = get_broker(self.queue)
        self.addCleanup(self.broker.delete_queue)

    def run_python(self, *args, **options):
        options = {"cluster_name": self.queue, "workers": 1, **options}
        return subprocess.run(
            [sys.executable, "-W", "ignore", *args],
            capture_output=True,
            text=True,
            timeout=60,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "tests.standalone_settings",
                "TEST_DATABASE_NAME": connection.settings_dict["NAME"],
                "TEST_Q_CLUSTER": json.dumps(options),
            },
        )


class RealStartMethodTests(StandaloneTestCase):
    def run_cluster(self, **options):
        """Run a task in a cluster. Returns its result and what was printed."""
        task_id = async_task("tests.tasks.report_process", broker=self.broker)
        process = self.run_python("-c", RUN_CLUSTER, **options)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn("Traceback", process.stderr)
        task = Task.objects.get(id=task_id)
        self.assertTrue(task.success, task.result)
        lines = [line.split() for line in process.stdout.splitlines()]
        return task.result, lines

    def test_every_object_comes_from_the_configured_method(self):
        # An object of another method is refused when the process that gets it starts,
        # and making one of the default method sets that default.
        default = multiprocessing.get_all_start_methods()[0]
        for method, process_class in (
            ("fork", "ForkProcess"),
            ("spawn", "SpawnProcess"),
            ("forkserver", "ForkServerProcess"),
        ):
            with self.subTest(method):
                (started_as, frozen), lines = self.run_cluster(start_method=method)

                self.assertEqual(started_as, process_class)
                self.assertLess(frozen, MANY_OBJECTS)
                self.assertIn(["before", "None"], lines)
                # Python itself sets it when it spawns a process
                self.assertIn(lines[-1], (["after", "None"], ["after", default]))
                # neither the sentinel nor what it starts is a fork of this process
                # with the other methods
                forks = [line for line in lines if line[0] == "fork"]
                self.assertEqual(len(forks), 4 if method == "fork" else 0)

    def test_only_a_fork_takes_the_database_session_of_who_starts_it(self):
        # with a fork the session can't be shared, and a new one takes its place
        for method, kept in (("fork", False), ("spawn", True), ("forkserver", True)):
            with self.subTest(method):
                process = self.run_python(
                    "-c", START_WITH_A_SESSION, start_method=method
                )

                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertIn(f"session {kept}", process.stdout)

    def test_the_heap_is_frozen_before_every_fork(self):
        (__, frozen), lines = self.run_cluster(start_method="fork", gc_freeze=True)

        self.assertGreater(frozen, MANY_OBJECTS)
        forks = [int(line[1]) for line in lines if line[0] == "fork"]
        # the sentinel, a worker, the monitor and the pusher
        self.assertEqual(len(forks), 4)
        # already done when the hooks of the application run
        self.assertGreater(min(forks), MANY_OBJECTS)

    def test_nothing_is_frozen_by_default(self):
        (started_as, frozen), lines = self.run_cluster()

        default = multiprocessing.get_all_start_methods()[0]
        self.assertIn(["before", default], lines)
        self.assertEqual(started_as, "Process")
        self.assertLess(frozen, MANY_OBJECTS)
        for line in lines:
            if line[0] == "fork":
                self.assertLess(int(line[1]), MANY_OBJECTS)

    def test_bad_settings_end_qcluster_and_nothing_else(self):
        for options, message in (
            ({"start_method": "thread"}, "The start_method 'thread' is not available"),
            (
                {"start_method": "spawn", "gc_freeze": True},
                "gc_freeze only works with the fork start method, and it is spawn",
            ),
        ):
            with self.subTest(options):
                process = self.run_python(
                    "manage.py", "qcluster", "--run-once", **options
                )
                self.assertEqual(process.returncode, 1)
                self.assertIn(f"ImproperlyConfigured: {message}", process.stderr)

                process = self.run_python("-c", USE_LIBRARY, **options)
                self.assertEqual(process.returncode, 0, process.stderr)

    def test_asking_for_the_method_does_not_set_it(self):
        process = self.run_python("-c", EFFECTIVE_START_METHOD)

        self.assertEqual(process.returncode, 0, process.stderr)
        default = multiprocessing.get_all_start_methods()[0]
        self.assertEqual(process.stdout.split("\n")[:2], [f"{default} None", "spawn"])


class SettingsTests(SimpleTestCase):
    def configure(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(Conf, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_both_are_off_by_default(self):
        self.assertIsNone(Conf.START_METHOD)
        self.assertIs(Conf.GC_FREEZE, False)
        self.assertIsInstance(
            processes.get_context().Process(), multiprocessing.Process
        )

    def test_a_queue_is_whole_in_the_configured_method(self):
        self.configure(START_METHOD="spawn")
        queue = Queue(maxsize=1)
        # raises for an object of another method
        with mock.patch("multiprocessing.context.assert_spawning"):
            for part in (queue._rlock, queue._wlock, queue._sem):
                part.__getstate__()
            queue.size.count.get_lock().__getstate__()

    def test_an_unknown_start_method_says_which_ones_there_are(self):
        for method in ("thread", "", 1, ["fork"]):
            with self.subTest(method):
                self.configure(START_METHOD=method)
                with self.assertRaises(ImproperlyConfigured) as raised:
                    processes.check_settings()
                message = str(raised.exception)
                self.assertIn(repr(method), message)
                for available in multiprocessing.get_all_start_methods():
                    self.assertIn(available, message)

    def test_freezing_follows_the_method_in_effect(self):
        self.configure(GC_FREEZE=True)
        # setting, chosen by the process, default of the platform
        for setting, chosen, platform, accepted in (
            ("fork", "spawn", "spawn", True),
            ("spawn", "fork", "fork", False),
            ("forkserver", None, "fork", False),
            (None, "fork", "forkserver", True),
            (None, "spawn", "fork", False),
            (None, None, "fork", True),
            (None, None, "forkserver", False),
        ):
            with (
                self.subTest(setting=setting, chosen=chosen, platform=platform),
                mock.patch.object(Conf, "START_METHOD", setting),
                mock.patch("multiprocessing.get_start_method", return_value=chosen),
                mock.patch(
                    "multiprocessing.get_all_start_methods", return_value=[platform]
                ),
            ):
                if accepted:
                    processes.check_settings()
                else:
                    method = setting or chosen or platform
                    with self.assertRaisesMessage(
                        ImproperlyConfigured, f"and it is {method} here"
                    ):
                        processes.check_settings()

    def test_garbage_is_collected_before_the_freeze(self):
        with mock.patch.object(processes, "gc") as gc:
            processes.freeze_heap()
            self.assertEqual(gc.mock_calls, [])

            self.configure(GC_FREEZE=True)
            processes.freeze_heap()
            self.assertEqual(gc.mock_calls, [mock.call.collect(), mock.call.freeze()])


class StopWhileStartingTests(StandaloneTestCase):
    def test_a_stop_requested_during_the_fork_is_not_lost(self):
        for exit_on_abnormal_death in (False, True):
            with self.subTest(exit_on_abnormal_death=exit_on_abnormal_death):
                process = self.run_python(
                    "-c",
                    STOP_DURING_THE_FORK,
                    start_method="fork",
                    exit_on_abnormal_death=exit_on_abnormal_death,
                )

                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertIn("has stopped", process.stderr)
                self.assertNotIn("Traceback", process.stderr)


class StartTests(TransactionTestCase):
    """What happens around the start of each process, without starting any."""

    def setUp(self):
        # both take over the signals of the process
        self.patch("signal.signal")
        self.context = self.patch("get_context").return_value

    def patch(self, name, **options):
        patcher = mock.patch(f"{cluster_module.__name__}.{name}", **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def configure(self, **values):
        for name, value in values.items():
            self.patch(f"Conf.{name}", new=value)

    def sentinel(self):
        return Sentinel(None, None, uuid.uuid4(), get_broker(), start=False)

    def test_the_heap_is_frozen_right_before_each_start(self):
        sentinel = self.sentinel()
        steps = mock.Mock()
        self.patch("freeze_heap", new=steps.freeze)
        self.context.Process.return_value.start = steps.start

        for start in (
            Cluster().start,
            sentinel.spawn_worker,
            sentinel.spawn_monitor,
            sentinel.spawn_pusher,
        ):
            with self.subTest(start.__qualname__):
                steps.reset_mock()
                start()
                self.assertEqual(
                    steps.mock_calls, [mock.call.freeze(), mock.call.start()]
                )

    def test_a_stop_requested_before_there_is_a_sentinel_is_not_lost(self):
        for step in ("check_settings", "freeze_heap"):
            with self.subTest(step):
                cluster = Cluster()
                sentinel = self.context.Process.return_value
                # what a process says before its start
                sentinel.is_alive.return_value = False
                sentinel.exitcode = None

                with (
                    mock.patch.object(
                        cluster_module,
                        step,
                        lambda cluster=cluster: cluster.sig_handler(
                            signal.SIGTERM, None
                        ),
                    ),
                    self.assertLogs("django-q", "INFO") as logs,
                ):
                    self.assertEqual(cluster.start(), cluster.pid)

                sentinel.start.assert_not_called()
                self.assertFalse(cluster.is_starting)
                self.assertTrue(cluster.has_stopped)
                self.assertEqual(
                    logs.output,
                    [f"INFO:django-q:Q Cluster {cluster.name} has stopped."],
                )
                self.assertEqual(cluster.wait(), 0)

    def test_a_cluster_that_can_not_work_starts_nothing(self):
        self.configure(START_METHOD="spawn", GC_FREEZE=True)
        with self.assertRaises(ImproperlyConfigured):
            Cluster().start()
        self.context.Process.assert_not_called()

    def test_neither_does_a_sentinel(self):
        # with spawn it loads the settings by itself, and an alternative cluster has
        # its own
        sentinel = self.sentinel()
        self.patch("Sentinel.guard")
        self.configure(START_METHOD="spawn", GC_FREEZE=True)
        with self.assertRaises(ImproperlyConfigured):
            sentinel.start()
        self.context.Process.assert_not_called()
