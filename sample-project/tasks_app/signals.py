"""Wire django-q2 lifecycle signals to file-cache counters for E2E.

The signals fire in different processes:

- pre_enqueue / post_enqueue: wherever `async_task` is called. That is the web
  process for what the E2E endpoints queue, and also the monitor (next link of
  a chain), the scheduler, and a worker whose task queues another one
- pre_execute: worker process (one of N)
- post_execute: monitor process (singleton)
- post_execute_in_worker: worker process (one of N)
- pre_chain_progress / post_chain_progress: monitor process (singleton)

Because the workers run in separate processes from the web container, we need
a cross-process counter. The file-backed Django cache (configured in
sample/settings.py) is the simplest shared store available; we store one set
of seen task ids per signal, so that the count is `len(set)` and a signal seen
twice for one task counts once. Several processes change those sets with a
read followed by a write, so they do it under a file lock.

Three further artifacts pertain to the newer signals:

- A per-task **exception snapshot** captured from the live `exc_info` triple
  passed to `post_execute_in_worker`. We can't pickle the exception object
  across the file cache reliably, so we store the structured pieces — the
  class name, message, and a boolean for "did we receive a traceback object"
  — proving the kwarg flowed through with a live exception (not just the
  formatted string from ``task["result"]``).
- A **chain progress log** of `(signal_name, task_id, group_id)` tuples
  appended in order each time pre/post_chain_progress fires. The E2E suite
  asserts the pre/post pairs straddle each link transition of a chain.
- A per-task **enqueue record**: `pre_enqueue` and `post_enqueue` appended in
  the order they fired for that task, the second one with whether it carried
  a failure. The E2E suite asserts every queued task gets the pair, whichever
  process queued it.
"""

import contextlib
import logging

try:
    import fcntl
except ImportError:  # Windows has none: the per-signal sets are best effort there
    fcntl = None

from django.conf import settings
from django.core.cache import cache

from django_q.signals import (
    post_chain_progress,
    post_enqueue,
    post_execute,
    post_execute_in_worker,
    pre_chain_progress,
    pre_enqueue,
    pre_execute,
)

_logger = logging.getLogger("tasks_app")

SIGNAL_NAMES = (
    "pre_enqueue",
    "pre_execute",
    "post_execute",
    "post_execute_in_worker",
    "pre_chain_progress",
    "post_chain_progress",
)
SIGNAL_KEY_PREFIX = "signal-seen"
SIGNAL_KEY_TIMEOUT = 600
EXCEPTION_KEY_PREFIX = "exception-snapshot"
EXCEPTION_KEY_TIMEOUT = 600
CHAIN_LOG_KEY = "chain-progress-log"
CHAIN_LOG_TIMEOUT = 600
ATTEMPT_KEY_PREFIX = "task-attempt-ladder"
ATTEMPT_KEY_TIMEOUT = 600
ENQUEUE_RECORD_KEY_PREFIX = "enqueue-record"
ENQUEUE_RECORD_KEY_TIMEOUT = 600
SHARED_KEYS_LOCK_FILE = "shared-keys.lock"


def _seen_key(signal_name):
    return f"{SIGNAL_KEY_PREFIX}:{signal_name}"


@contextlib.contextmanager
def _shared_keys_locked():
    """Let one process at a time change the keys that are not per task.

    Web, workers and monitor update the per-signal sets and the chain progress
    log with a read followed by a write. Two workers recording the same signal
    at the same moment would otherwise lose one of the ids. The lock file sits
    in the data directory they all share.
    """
    if fcntl is None:
        yield
        return
    with open(settings.DATA_DIR / SHARED_KEYS_LOCK_FILE, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _record(signal_name, task_id):
    if not task_id:
        return
    key = _seen_key(signal_name)
    with _shared_keys_locked():
        seen = cache.get(key) or set()
        if task_id in seen:
            return
        seen.add(task_id)
        cache.set(key, seen, timeout=SIGNAL_KEY_TIMEOUT)


def _exception_key(task_id):
    return f"{EXCEPTION_KEY_PREFIX}:{task_id}"


def _record_exception_snapshot(task, exc_info):
    """Persist a JSON-safe summary of a live exc_info triple keyed by task id."""
    task_id = task.get("id")
    if not task_id or not exc_info:
        return
    exc_type, exc_value, exc_tb = exc_info
    snapshot = {
        "task_id": task_id,
        "task_name": task.get("name"),
        "exception_type": getattr(exc_type, "__name__", repr(exc_type)),
        "exception_module": getattr(exc_type, "__module__", None),
        "exception_message": str(exc_value) if exc_value is not None else None,
        "has_traceback": exc_tb is not None,
        "exception_repr": repr(exc_value),
    }
    cache.set(_exception_key(task_id), snapshot, timeout=EXCEPTION_KEY_TIMEOUT)


def _attempt_key(task_id):
    return f"{ATTEMPT_KEY_PREFIX}:{task_id}"


def _record_attempt(task):
    """Append the attempt number observed in pre_execute to a per-task ladder.

    The pusher stamps ``task["attempt"]`` before sending the payload to the
    worker, so subscribers of pre_execute see the running attempt number for
    each delivery. Recording the ladder (rather than the latest value alone)
    lets the E2E suite assert the full sequence 1, 2, ... up to the retry
    cap.
    """
    task_id = task.get("id")
    if not task_id:
        return
    attempt = task.get("attempt", 1)
    key = _attempt_key(task_id)
    ladder = cache.get(key) or []
    ladder.append(attempt)
    cache.set(key, ladder, timeout=ATTEMPT_KEY_TIMEOUT)


def _append_chain_event(signal_name, task):
    """Append an event tuple to the chain progress log.

    We use a small list rather than a set because order matters — the E2E
    suite asserts pre/post pairing. The monitor is the only process that
    appends, and a reset comes from the web process: the lock keeps an append
    in flight from writing back what the reset dropped.
    """
    event = {
        "signal": signal_name,
        "task_id": task.get("id"),
        "task_name": task.get("name"),
        "group": task.get("group"),
        "remaining_chain_length": len(task.get("chain") or []),
    }
    with _shared_keys_locked():
        log = cache.get(CHAIN_LOG_KEY) or []
        log.append(event)
        cache.set(CHAIN_LOG_KEY, log, timeout=CHAIN_LOG_TIMEOUT)


def _enqueue_record_key(task_id):
    return f"{ENQUEUE_RECORD_KEY_PREFIX}:{task_id}"


def _append_to_enqueue_record(signal_name, task, **details):
    """Append one of the two enqueue signals to the record of its task.

    The key is per task id, and the two signals of a task are sent one after
    the other by the same call to ``async_task``. So this read-modify-write
    has a single writer, and specs that read it need no isolation.
    """
    task_id = task.get("id")
    if not task_id:
        return
    key = _enqueue_record_key(task_id)
    events = cache.get(key) or []
    events.append({"signal": signal_name, **details})
    cache.set(key, events, timeout=ENQUEUE_RECORD_KEY_TIMEOUT)


def _on_pre_enqueue(sender, task, **kwargs):
    _record("pre_enqueue", task.get("id"))
    _append_to_enqueue_record("pre_enqueue", task)


def _on_post_enqueue(sender, task, exc_info=None, **kwargs):
    _append_to_enqueue_record("post_enqueue", task, failed=exc_info is not None)


def _on_pre_execute(sender, func, task, **kwargs):
    _record("pre_execute", task.get("id"))
    _record_attempt(task)


def _on_post_execute(sender, task, **kwargs):
    _record("post_execute", task.get("id"))


def _on_post_execute_in_worker(sender, func, task, exc_info=None, **kwargs):
    _record("post_execute_in_worker", task.get("id"))
    if exc_info is not None:
        _record_exception_snapshot(task, exc_info)


def _on_pre_chain_progress(sender, task, **kwargs):
    _record("pre_chain_progress", task.get("id"))
    _append_chain_event("pre_chain_progress", task)


def _on_post_chain_progress(sender, task, **kwargs):
    _record("post_chain_progress", task.get("id"))
    _append_chain_event("post_chain_progress", task)


def connect():
    """Connect all handlers. Idempotent thanks to `dispatch_uid`."""
    pre_enqueue.connect(_on_pre_enqueue, dispatch_uid="tasks_app.pre_enqueue")
    post_enqueue.connect(_on_post_enqueue, dispatch_uid="tasks_app.post_enqueue")
    pre_execute.connect(_on_pre_execute, dispatch_uid="tasks_app.pre_execute")
    post_execute.connect(_on_post_execute, dispatch_uid="tasks_app.post_execute")
    post_execute_in_worker.connect(
        _on_post_execute_in_worker,
        dispatch_uid="tasks_app.post_execute_in_worker",
    )
    pre_chain_progress.connect(
        _on_pre_chain_progress,
        dispatch_uid="tasks_app.pre_chain_progress",
    )
    post_chain_progress.connect(
        _on_post_chain_progress,
        dispatch_uid="tasks_app.post_chain_progress",
    )
    _logger.info("django-q2 lifecycle signals connected")


def signal_counts():
    """Return current per-signal counts. Used by the /api/signal-counts/ endpoint."""
    return {name: len(cache.get(_seen_key(name)) or set()) for name in SIGNAL_NAMES}


def reset_signal_counts():
    # under the lock, so that a record in flight does not write back what was
    # there before the reset
    with _shared_keys_locked():
        for name in SIGNAL_NAMES:
            cache.delete(_seen_key(name))
        cache.delete(CHAIN_LOG_KEY)


def exception_snapshot(task_id):
    """Return the stored exc_info snapshot for a task, or None."""
    return cache.get(_exception_key(task_id))


def chain_progress_log():
    """Return the ordered list of chain progress events."""
    return cache.get(CHAIN_LOG_KEY) or []


def reset_chain_progress_log():
    with _shared_keys_locked():
        cache.delete(CHAIN_LOG_KEY)


def enqueue_record(task_id):
    """Return the enqueue signals recorded for a task, in the order they fired."""
    return cache.get(_enqueue_record_key(task_id)) or []


def task_attempt_ladder(task_id):
    """Return the ordered list of attempt numbers observed for a task, or []."""
    return cache.get(_attempt_key(task_id)) or []
