# Standard
import contextlib
import logging
import os
import signal
import socket
import sys
import threading
import uuid
from multiprocessing import Process, current_process
from queue import Full
from time import monotonic, sleep
from typing import Any

# Django
from django import core, db
from django.apps.registry import apps

try:
    apps.check_apps_ready()
except core.exceptions.AppRegistryNotReady:
    import django

    django.setup()

from django.utils import timezone
from django.utils.translation import gettext_lazy as _

# Local
from django_q.brokers import Broker, get_broker
from django_q.conf import (
    Conf,
    get_ppid,
    logger,
    prometheus_multiprocess,
    psutil,
    setproctitle,
)
from django_q.heartbeat import Heartbeat
from django_q.humanhash import humanize
from django_q.monitor import monitor
from django_q.processes import (
    check_settings,
    effective_start_method,
    freeze_heap,
    get_context,
)
from django_q.pusher import pusher
from django_q.queues import Queue
from django_q.scheduler import scheduler
from django_q.status import Stat, Status
from django_q.utils import close_idle_connections
from django_q.worker import worker

# How a worker left the pool
WORKER_TIMEOUT = "timeout"
WORKER_RECYCLE = "recycle"
WORKER_DEATH = "death"

# Seconds `Cluster.wait` gives its own signal handler to report a requested stop
# after the sentinel was terminated by a signal
STOP_REQUEST_GRACE = 0.5

# Seconds between two rounds of the scheduler
SCHEDULER_INTERVAL = 30

# What the guard leaves in the timer of a worker whose time is up. Not 0, nor less: that
# is for the worker to write, and tells how it left
TIME_IS_UP = 2**-10

# Seconds the guard waits for a worker's timer lock before moving on
TIMER_LOCK_ACQUIRE_TIMEOUT = 0.1

# Seconds the sentinel waits for the write lock of the result queue before it
# stops a worker without it
RESULT_WRITE_LOCK_TIMEOUT = 2

# Seconds a worker gets to end after SIGTERM before it is killed
WORKER_TERMINATE_TIMEOUT = 1


def describe_exit(process) -> str:
    """
    Describes how a finished process ended: its exit code and, when it was killed
    by a signal, the name of that signal.
    """
    exitcode = process.exitcode
    if exitcode is None:
        return "exit code unknown"
    if exitcode < 0:
        signal_name = Conf.SIGNAL_NAMES.get(-exitcode, "UNKNOWN")
        return f"exit code {exitcode}, {signal_name}"
    return f"exit code {exitcode}"


def kill_processes(processes, timeout: float):
    """
    Sends SIGKILL to the processes and reaps them, waiting at most `timeout`
    seconds in total. Never touches the queues, so it works when one of the
    processes is stuck on a queue lock.
    """
    # nothing here may raise: the callers are already handling a failure
    for process in processes:
        with contextlib.suppress(Exception):
            process.kill()
    deadline = monotonic() + timeout
    for process in processes:
        with contextlib.suppress(Exception):
            process.join(max(0.0, deadline - monotonic()))


def flush_output():
    """
    Flushes the log handlers and the standard streams. `os._exit` skips all of
    them, so whoever calls it has to flush first.
    """
    with contextlib.suppress(Exception):
        logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


class Cluster:
    def __init__(self, broker: Broker = None):
        # Cluster do not need an init or default broker except for testing,
        # The sentinel will create a broker for cluster and utilize ALT_CLUSTERS config in Conf.
        self.broker = broker  # DON'T USE get_broker() to set a default broker here.
        self.sentinel: Any = None
        self.stop_event: Any = None
        self.start_event: Any = None
        self.pid = current_process().pid
        self.cluster_id = uuid.uuid4()
        self.host = socket.gethostname()
        self.timeout = None
        self.stop_requested = False
        signal.signal(signal.SIGTERM, self.sig_handler)
        signal.signal(signal.SIGINT, self.sig_handler)

    def start(self) -> int | None:
        if setproctitle:
            setproctitle.setproctitle(f"qcluster {current_process().name} {self.name}")
        self.stop_requested = False
        check_settings()
        # Start Sentinel
        context = get_context()
        self.stop_event = context.Event()
        self.start_event = context.Event()
        self.sentinel = context.Process(
            target=Sentinel,
            name=f"Process-{uuid.uuid4().hex}",
            args=(
                self.stop_event,
                self.start_event,
                self.cluster_id,
                self.broker,
                self.timeout,
            ),
        )
        freeze_heap()
        if self.stop_requested:
            # during the collection, which can take long with a large heap
            self.start_event = None
            self.stop_event = None
            logger.info(_("Q Cluster %(name)s has stopped.") % {"name": self.name})
            return self.pid
        if effective_start_method() == "fork":
            close_idle_connections()
        self.sentinel.start()
        if self.stop_requested:
            # during the fork, when the signal handler had no sentinel to stop yet
            self.stop()
            return self.pid
        logger.info(_("Q Cluster %(name)s starting.") % {"name": self.name})
        # a stop requested from the signal handler clears the events of the cluster
        start_event = self.start_event
        # a sentinel that ends before it is up, e.g. on an unreachable broker,
        # will never set the event
        while not start_event.is_set() and self.sentinel.is_alive():
            sleep(0.1)
        if not start_event.is_set() and not self.stop_requested:
            logger.critical(
                _("Q Cluster %(name)s could not start, its sentinel ended (%(exit)s)"),
                {"name": self.name, "exit": describe_exit(self.sentinel)},
            )
        return self.pid

    def stop(self) -> bool:
        self.stop_requested = True
        if self.sentinel is None or not self.sentinel.is_alive():
            return False
        logger.info(_("Q Cluster %(name)s stopping.") % {"name": self.name})
        self.stop_event.set()
        self.sentinel.join()
        logger.info(_("Q Cluster %(name)s has stopped.") % {"name": self.name})
        self.start_event = None
        self.stop_event = None
        return True

    def sig_handler(self, signum, frame):
        logger.debug(
            _("%(name)s got signal %(signal)s")
            % {
                "name": current_process().name,
                "signal": Conf.SIGNAL_NAMES.get(signum, "UNKNOWN"),
            }
        )
        self.stop()

    def wait(self) -> int:
        """
        Blocks until the sentinel exits.
        :return: the exit code the hosting process should end with. 0 after a
        requested stop, even if the sentinel was terminated by the same signal.
        Otherwise the exit code of the sentinel, with a death by signal mapped
        to 128 + signal number.
        """
        sentinel = self.sentinel
        while sentinel.is_alive():
            # short joins so a stop requested from the signal handler, which also
            # joins the sentinel, never leaves this call waiting on a reaped child
            sentinel.join(0.5)
        if sentinel.exitcode == 0 or self._stop_was_requested():
            return 0
        exit_code = sentinel.exitcode
        if exit_code < 0:
            exit_code = 128 - exit_code
        logger.critical(
            _(
                "Q Cluster %(name)s sentinel ended unexpectedly (%(exit)s), "
                "exiting with code %(code)s"
            ),
            {"name": self.name, "exit": describe_exit(sentinel), "code": exit_code},
        )
        return exit_code

    def _stop_was_requested(self) -> bool:
        # A supervisor that signals every process of the cluster may reach the
        # sentinel just before this one: give the signal handler a moment to run.
        if self.sentinel.exitcode == -signal.SIGTERM:
            deadline = monotonic() + STOP_REQUEST_GRACE
            while not self.stop_requested and monotonic() < deadline:
                sleep(0.05)
        return self.stop_requested

    @property
    def stat(self) -> Status | None:
        if self.sentinel:
            return Stat.get(pid=self.pid, cluster_id=self.cluster_id)
        return Status(pid=self.pid, cluster_id=self.cluster_id)

    @property
    def name(self) -> str:
        return humanize(self.cluster_id.hex)

    @property
    def is_starting(self) -> bool:
        return self.stop_event and self.start_event and not self.start_event.is_set()

    @property
    def is_running(self) -> bool:
        return self.stop_event and self.start_event and self.start_event.is_set()

    @property
    def is_stopping(self) -> bool:
        return (
            self.stop_event
            and self.start_event
            and self.start_event.is_set()
            and self.stop_event.is_set()
        )

    @property
    def has_stopped(self) -> bool:
        return self.start_event is None and self.stop_event is None and self.sentinel


class Sentinel:
    def __init__(
        self,
        stop_event,
        start_event,
        cluster_id,
        broker=None,
        timeout=None,
        start=True,
    ):
        # Make sure we catch signals for the pool
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        self.pid = current_process().pid
        self.cluster_id = cluster_id
        self.parent_pid = get_ppid()
        self.name = current_process().name
        self.broker = broker or get_broker()
        self.reincarnations = 0
        self.tob = timezone.now()
        self.stop_event = stop_event
        self.start_event = start_event
        self.pool_size = Conf.WORKERS
        self.pool = []
        self.timeout = timeout or Conf.TIMEOUT
        self.task_queue = (
            Queue(maxsize=Conf.QUEUE_LIMIT) if Conf.QUEUE_LIMIT else Queue()
        )
        self.result_queue = Queue()
        self.event_out = get_context().Event()
        self.monitor: Any = None
        self.pusher: Any = None
        self.heartbeat = Heartbeat(Conf.HEARTBEAT_FILE)
        self.guarded_at: Any = None
        self.worker_was_killed = False
        if start:
            self.start()

    def queue_name(self):
        # multi-queue: cluster name is (broker's) queue_name
        return self.broker.list_key if self.broker else "--"

    def start(self):
        # first of all: a leftover must not outlive a sentinel that fails to start
        self.heartbeat.prepare()
        # again: a process that is not a fork loads the settings by itself, and an
        # alternative cluster has its own
        check_settings()
        self.broker.ping()
        self.spawn_cluster()
        self.guard()

    def status(self):
        if not self.start_event.is_set() and not self.stop_event.is_set():
            return Conf.STARTING
        elif self.start_event.is_set() and not self.stop_event.is_set():
            if self.result_queue.empty() and self.task_queue.empty():
                return Conf.IDLE
            return Conf.WORKING
        elif self.stop_event.is_set() and self.start_event.is_set():
            if self.monitor.is_alive() or self.pusher.is_alive() or len(self.pool) > 0:
                return Conf.STOPPING
            return Conf.STOPPED

    def spawn_process(self, target, *args) -> Process:
        """
        :type target: function or class
        """
        p: Any = get_context().Process(
            target=target, args=args, name=f"Process-{uuid.uuid4().hex}"
        )
        p.daemon = True
        if target == worker:
            p.daemon = Conf.DAEMONIZE_WORKERS
            p.timer = args[2]
            p.handovers = args[4]
            p.handover_seen = None
            p.handover_seen_at = None
            p.stopped_safely = None
            p.task_name = ""
            self.pool.append(p)
        freeze_heap()
        p.start()
        return p

    def spawn_pusher(self) -> Process:
        return self.spawn_process(pusher, self.task_queue, self.event_out, self.broker)

    def spawn_worker(self):
        self.spawn_process(
            worker,
            self.task_queue,
            self.result_queue,
            get_context().Value("f", -1),
            self.timeout,
            # counts the result handovers of the worker, written without a lock
            get_context().Value("L", 0, lock=False),
        )

    def spawn_monitor(self) -> Process:
        return self.spawn_process(monitor, self.result_queue, self.broker)

    def reincarnate(self, process):
        """
        :param process: the process to reincarnate
        :type process: Process or None
        """
        # close connections before spawning new process
        if not Conf.SYNC:
            db.connections.close_all()
        if process == self.monitor:
            self.exit_on_abnormal_death("monitor", process, process.exitcode != 0)
            self.monitor = self.spawn_monitor()
            logger.critical(
                _("reincarnated monitor %(name)s after sudden death (%(exit)s)"),
                {"name": process.name, "exit": describe_exit(process)},
            )
        elif process == self.pusher:
            self.exit_on_abnormal_death("pusher", process, process.exitcode != 0)
            self.pusher = self.spawn_pusher()
            logger.critical(
                _("reincarnated pusher %(name)s after sudden death (%(exit)s)"),
                {"name": process.name, "exit": describe_exit(process)},
            )
        else:
            if process.is_alive():
                # the guard only hands over a living worker when its timer ran out
                self.stop_worker(process)
            reason = self.worker_exit_reason(process)
            # a recycling worker that did not end cleanly is an abnormal death too
            recycling = int(process.timer.get_obj().value) == -2
            self.exit_on_abnormal_death(
                "worker", process, reason == WORKER_DEATH, recycling
            )

            # check if prometheus is proper configurated
            prometheus_path = os.getenv(
                "PROMETHEUS_MULTIPROC_DIR", os.getenv("prometheus_multiproc_dir")
            )

            if prometheus_multiprocess and prometheus_path:
                prometheus_multiprocess.mark_process_dead(process.pid)

            self.pool.remove(process)
            self.spawn_worker()
            if reason == WORKER_TIMEOUT:
                if process.task_name:
                    msg = _(
                        "reincarnated worker %(name)s after timeout while processing task %(task_name)s"
                    ) % {"name": process.name, "task_name": process.task_name}
                else:
                    msg = _("reincarnated worker %(name)s after timeout") % {
                        "name": process.name
                    }
                logger.critical(msg)
            elif reason == WORKER_RECYCLE:
                logger.info(_("recycled worker %(name)s") % {"name": process.name})
            elif recycling:
                logger.critical(
                    _(
                        "reincarnated worker %(name)s after death while recycling "
                        "(%(exit)s)"
                    ),
                    {"name": process.name, "exit": describe_exit(process)},
                )
            else:
                logger.critical(
                    _("reincarnated worker %(name)s after death (%(exit)s)"),
                    {"name": process.name, "exit": describe_exit(process)},
                )

        self.reincarnations += 1

    @staticmethod
    def worker_exit_reason(process) -> str:
        """
        Tells why a worker that is gone left the pool. A worker that ended on its
        own did so cleanly only when it exited with code 0 after flagging a timeout
        (timer 0) or a recycle (timer -2). Anything else is an abnormal death.
        """
        if process.stopped_safely is not None:
            # the sentinel stopped it: a timeout, unless the worker may have been
            # writing to the result queue when it died
            return WORKER_TIMEOUT if process.stopped_safely else WORKER_DEATH
        # read without the lock: a dead worker may have died holding it
        timer_value = process.timer.get_obj().value
        if process.exitcode == 0 and timer_value == 0:
            return WORKER_TIMEOUT
        if process.exitcode == 0 and int(timer_value) == -2:
            return WORKER_RECYCLE
        return WORKER_DEATH

    @staticmethod
    def task_name_of(process) -> str:
        """Name of the task a living worker is processing, if it can be told."""
        if not psutil:
            return ""
        try:
            name_splits = psutil.Process(process.pid).name().split(" ")
        except psutil.NoSuchProcess:
            return ""
        if len(name_splits) >= 4 and name_splits[2] == "processing":
            return name_splits[3]
        return ""

    def stop_worker(self, process):
        """
        Stops a living worker the sentinel gave up on, either because its timer
        ran out or because it takes too long to hand over a result.

        The write lock of the result queue is held meanwhile, so the worker can
        not die in the middle of writing a result and leave that lock held. When
        the lock is not available in time, the worker is stopped anyway and
        `stopped_safely` tells that it may have been the one writing.
        """
        process.task_name = self.task_name_of(process)
        # there is no such lock on Windows
        write_lock = getattr(self.result_queue, "_wlock", None)
        locked = write_lock is not None and write_lock.acquire(
            timeout=RESULT_WRITE_LOCK_TIMEOUT
        )
        try:
            process.terminate()
            process.join(WORKER_TERMINATE_TIMEOUT)
            if process.is_alive():
                kill_processes([process], WORKER_TERMINATE_TIMEOUT)
        finally:
            if locked:
                write_lock.release()
        process.stopped_safely = locked or write_lock is None
        if not process.stopped_safely:
            logger.critical(
                _(
                    "worker %(name)s was stopped while the result queue had been "
                    "written to for more than %(seconds)s seconds, it may have "
                    "been the one writing"
                ),
                {"name": process.name, "seconds": RESULT_WRITE_LOCK_TIMEOUT},
            )

    def exit_on_death_while_stopping(self):
        """
        The stop procedure waits on the same queues an abnormal death may have
        left locked, and nothing else looks at how a process ended once the guard
        loop is over.
        """
        processes = [("pusher", self.pusher), ("monitor", self.monitor)]
        processes += [("worker", process) for process in self.pool]
        for role, process in processes:
            if not process.is_alive():
                self.exit_on_abnormal_death(role, process, process.exitcode != 0)

    def replace_workers(self) -> list:
        """
        During the stop too, a worker that leaves to recycle or after a timeout is
        replaced: the tasks are ahead of the poison pills, and there is one pill for
        each worker of the pool. Returns the ones that are gone for good.
        """
        gone = [process for process in self.pool if not process.is_alive()]
        # one that could not be started has no exit code
        if any((process.exitcode or 0) < 0 for process in gone):
            # killed, it may have left the queue locked: a new one would wait forever
            self.worker_was_killed = True
        if not self.worker_was_killed:
            for process in gone:
                # leaving with a pill is neither of the two, and looks like a death
                if self.worker_exit_reason(process) != WORKER_DEATH:
                    self.reincarnate(process)
        return [process for process in gone if process in self.pool]

    def exit_on_abnormal_death(self, role, process, abnormal, recycling=False):
        """
        Ends the whole cluster with a non-zero exit code when `process` died
        abnormally and `exit_on_abnormal_death` is enabled. Returns otherwise.

        A process killed while reading or writing one of the queues leaves the
        lock of that queue held forever, so its replacement would never consume.
        Exiting lets an external supervisor restart the cluster on fresh queues.
        The graceful stop is not an option here: it needs those same queues.
        """
        if not abnormal or not Conf.EXIT_ON_ABNORMAL_DEATH:
            return
        exit_code = Conf.ABNORMAL_DEATH_EXIT_CODE
        children = [p for p in (*self.pool, self.monitor, self.pusher) if p is not None]

        def force_exit():
            # the regular path below got stuck, e.g. on a log handler that blocks
            kill_processes(children, 0)
            os._exit(exit_code)

        watchdog = threading.Timer(Conf.ABNORMAL_DEATH_EXIT_TIMEOUT, force_exit)
        watchdog.daemon = True
        watchdog.start()
        with contextlib.suppress(Exception):
            logger.critical(
                _(
                    "%(role)s %(name)s died%(context)s (%(exit)s), stopping the "
                    "cluster with exit code %(code)s because exit_on_abnormal_death "
                    "is enabled"
                ),
                {
                    "role": role,
                    "name": process.name,
                    "context": " while recycling" if recycling else "",
                    "exit": describe_exit(process),
                    "code": exit_code,
                },
            )
        kill_processes(children, Conf.ABNORMAL_DEATH_EXIT_TIMEOUT / 2)
        # the line above is what explains the exit, make sure it gets out
        flush_output()
        watchdog.cancel()
        os._exit(exit_code)

    def spawn_cluster(self):
        self.pool = []
        Stat(self).save()
        # close connections before spawning new process
        if not Conf.SYNC:
            db.connections.close_all()
        # spawn worker pool
        for __ in range(self.pool_size):
            self.spawn_worker()
        # spawn auxiliary
        self.monitor = self.spawn_monitor()
        self.pusher = self.spawn_pusher()
        # set worker cpu affinity if needed
        if psutil and Conf.CPU_AFFINITY:
            set_cpu_affinity(Conf.CPU_AFFINITY, [w.pid for w in self.pool])

    def report(self):
        """Tells that the sentinel is alive, and what the cluster is doing."""
        self.heartbeat.beat()
        Stat(self).save()
        self.guarded_at = monotonic()

    def go_on_with_the_round(self) -> bool:
        """
        Between two schedules of a round of the scheduler. With thousands of them due
        a round takes minutes, and the guard loop waits for it: do its work here.
        """
        if monotonic() - self.guarded_at >= Conf.GUARD_CYCLE:
            self.check_processes()
            self.report()
        return not self.stop_event.is_set()

    def check_processes(self):
        """Replaces the processes that are gone, and the workers that timed out."""
        for p in list(self.pool):
            self.check_worker(p, Conf.GUARD_CYCLE)
        if not self.monitor.is_alive():
            self.reincarnate(self.monitor)
        if not self.pusher.is_alive():
            self.reincarnate(self.pusher)
        # each check counts a whole cycle down from the time that a task has left
        self.guarded_at = monotonic()

    def guard(self):
        logger.info(
            _("%(name)s guarding cluster %(cluster_name)s")
            % {
                "name": current_process().name,
                "cluster_name": humanize(self.cluster_id.hex)
                + f" [{self.queue_name()}]",
            }
        )
        self.start_event.set()
        self.report()
        logger.info(
            _("Q Cluster %(cluster_name)s running.")
            % {
                "cluster_name": humanize(self.cluster_id.hex)
                + f" [{self.queue_name()}]"
            }
        )
        counter = 0
        cycle = Conf.GUARD_CYCLE  # guard loop sleep in seconds
        # Guard loop. Runs at least once
        while True:
            self.check_processes()
            # Call scheduler once a minute (or so)
            counter += cycle
            if counter >= SCHEDULER_INTERVAL and Conf.SCHEDULER:
                counter = 0
                scheduler(broker=self.broker, go_on=self.go_on_with_the_round)
            # Save current status
            self.report()
            sleep(cycle)
            if self.stop_event.is_set():
                break
        self.stop()

    def check_worker(self, process, cycle):
        """
        Reincarnates the worker when it died or timed out, otherwise counts down
        its timer. Never blocks on the timer lock: a worker killed while holding
        it would otherwise freeze the guard loop for good.
        """
        # Are you alive?
        if not process.is_alive():
            self.reincarnate(process)
            return
        lock = process.timer.get_lock()
        if not lock.acquire(timeout=min(cycle, TIMER_LOCK_ACQUIRE_TIMEOUT)):
            self.check_handover(process)
            return
        try:
            process.handover_seen = None
            if 0 <= process.timer.value <= TIME_IS_UP:
                self.reincarnate(process)
            # Decrement timer if work is being done
            elif process.timer.value > 0:
                process.timer.value = max(TIME_IS_UP, process.timer.value - cycle)
        finally:
            lock.release()

    def check_handover(self, process):
        """
        Handles a living worker whose timer lock could not be acquired. The worker
        keeps that lock while it hands over a result, including the receivers of
        `post_execute_in_worker`, and its timeout can not be counted down in the
        meantime. The worker counts its handovers: one that is still the same
        after `Conf.HANDOVER_TIMEOUT` seconds is stuck, and the worker is stopped.
        A busy worker that is merely found in another handover each time is not.
        """
        handover = process.handovers.value
        now = monotonic()
        if process.handover_seen != handover:
            process.handover_seen = handover
            process.handover_seen_at = now
            return
        if now - process.handover_seen_at < Conf.HANDOVER_TIMEOUT:
            return
        logger.critical(
            _(
                "worker %(name)s kept its timer lock for more than %(seconds)s "
                "seconds while handing over a result, stopping it"
            ),
            {"name": process.name, "seconds": Conf.HANDOVER_TIMEOUT},
        )
        self.stop_worker(process)
        self.reincarnate(process)

    def stop(self):
        self.report()
        name = current_process().name
        logger.info(_("%(name)s stopping cluster processes") % {"name": name})
        # a death the guard loop did not get to see
        self.exit_on_death_while_stopping()
        # Stopping pusher
        self.event_out.set()
        # Wait for it to stop
        while self.pusher.is_alive():
            sleep(0.1)
            # it can not leave while it has tasks to hand over and no one takes them
            self.exit_on_death_while_stopping()
            self.replace_workers()
            self.report()
        self.exit_on_death_while_stopping()
        # Put poison pills in the queue
        for __ in range(len(self.pool)):
            self.put_while_reporting(self.task_queue, "STOP")
        # Wait for all the workers to exit
        while len(self.pool):
            self.exit_on_death_while_stopping()
            for p in self.replace_workers():
                # it can have died since the line above
                self.exit_on_abnormal_death("worker", p, p.exitcode != 0)
                self.pool.remove(p)
            sleep(0.1)
            self.report()
        # only now: a worker that is forked from here can not read a closed queue
        self.task_queue.close()
        # wait for the task queue to empty
        self.join_while_reporting(self.task_queue)
        # Finally stop the monitor
        self.result_queue.put("STOP")
        self.result_queue.close()
        # Wait for the result queue to empty
        self.join_while_reporting(self.result_queue)
        logger.info(_("%(name)s waiting for the monitor.") % {"name": name})
        # Wait for everything to close or time out
        count = 0
        if not self.timeout:
            self.timeout = 30
        while self.status() == Conf.STOPPING and count < self.timeout * 10:
            sleep(0.1)
            self.report()
            count += 1
        # the loop also ends when the monitor dies with results still to save
        self.exit_on_death_while_stopping()
        # Final status
        self.report()

    def put_while_reporting(self, queue, item):
        """
        Puts the item in the queue. A queue that is at its limit has no room for
        it until a worker is done with its task, which can take minutes.
        """
        while True:
            try:
                return queue.put(item, timeout=0.1)
            except Full:
                self.exit_on_death_while_stopping()
                self.replace_workers()
                self.report()

    def join_while_reporting(self, queue):
        """
        Waits until everything put in the queue is in its pipe. A full pipe takes
        nothing more until whoever reads it is done with a task or a result.
        """
        feeder = getattr(queue, "_thread", None)
        while feeder is not None and feeder.is_alive():
            feeder.join(0.1)
            # dead, whoever reads it would leave the pipe full for good
            self.exit_on_death_while_stopping()
            self.report()
        queue.join_thread()


def set_cpu_affinity(n: int, process_ids: list, actual: bool = not Conf.TESTING):
    """
    Sets the cpu affinity for the supplied processes.
    Requires the optional psutil module.
    :param int n: affinity
    :param list process_ids: a list of pids
    :param bool actual: Test workaround for Travis not supporting cpu affinity
    """
    # check if we have the psutil module
    if not psutil:
        logger.warning(_("Skipping cpu affinity because psutil was not found."))
        return
    # check if the platform supports cpu_affinity
    if actual and not hasattr(psutil.Process(process_ids[0]), "cpu_affinity"):
        logger.warning(
            _("Faking cpu affinity because it is not supported on this platform")
        )
        actual = False
    # get the available processors
    cpu_list = list(range(psutil.cpu_count()))  # type: ignore
    # affinities of 0 or gte cpu_count, equals to no affinity
    if not n or n >= len(cpu_list):
        return
    # spread the workers over the available processors.
    index = 0
    for pid in process_ids:
        affinity = []
        for k in range(n):
            if index == len(cpu_list):
                index = 0
            affinity.append(cpu_list[index])
            index += 1
        if psutil.pid_exists(pid):
            p = psutil.Process(pid)
            if actual:
                p.cpu_affinity(affinity)
            logger.info(
                _("%(pid)s will use cpu %(affinity)s")
                % {"pid": pid, "affinity": affinity}
            )
