# Signals

## Available signals

Django Q2 emits the following signals during its lifecycle.

### Before enqueuing a task

The `django_q.signals.pre_enqueue` signal is emitted before a task is
enqueued. The task dictionary is given as the `task` argument.

The task is signed after this signal, so what a receiver writes into the
dictionary travels with the task. A receiver that raises stops the enqueue: the
exception reaches the caller of `async_task` and nothing is queued.

### After enqueuing a task

The `django_q.signals.post_enqueue` signal is paired with `pre_enqueue`: it is
emitted once for every `pre_enqueue`, when the call to `async_task` that sent
it is about to return or to raise. Together they let an observer time the
enqueue, or open something before it and close it afterwards, without wrapping
`async_task`. That matters because a wrapper put around
`django_q.tasks.async_task` is never called by code that imported the function
before the wrapper was installed. This signal provides two arguments:

- `task`: the same dictionary object `pre_enqueue` received, including what its
  receivers wrote into it. It is the task as it was queued, not its outcome.
- `exc_info`: `None` when `async_task` is about to return, or a `(type, value,
  traceback)` tuple mirroring `sys.exc_info()` when an exception is leaving it.
  Do not keep the tuple after the receiver returns.

When it is emitted:

| Situation | `post_enqueue` is emitted | `exc_info` |
| --- | --- | --- |
| The task was handed to the broker | after the task is in the queue | `None` |
| The task ran inline, in [sync](configure.md#sync) mode | after the task ran | `None` |
| A `pre_enqueue` receiver raised | right away, nothing was queued | that exception |
| The task could not be signed, e.g. an argument that can not be pickled | right away, nothing was queued | that exception |
| The broker raised | right away | that exception |
| Something raised while the task ran inline, in sync mode | after that | that exception |

In every row of the table with an exception, that same exception still reaches
the caller of `async_task`. `exc_info` reports anything that leaves the call,
also what is not an `Exception` subclass, such as a timeout raised into the
thread.

!!! note "What the signal does not say"
    - `exc_info=None` means the enqueue went through, not that the task is
      safe. A task queued inside a transaction is rolled back with it, see
      [transactional enqueue](brokers.md#transactional-enqueue).
    - `exc_info` means an exception left `async_task`, not that the task was
      refused:
        - An interrupt can land right after the broker took the task. It is
          reported with the task in the queue.
        - In sync mode the task was accepted and ran. The exception can come
          from the task or from what ran inline as part of it: a task it
          queued, or a later link of its [chain](chain.md).
        - When a later link of a chain that runs inline fails, the
          `post_enqueue` of the first link carries that failure too, although
          the first link ran fine. Not so in a
          [cached](tasks.md#cached-operations) chain, where the failure of a
          later link is logged and goes no further.
    - A call that fails before `pre_enqueue` emits neither signal. That is
      where a database that can not be reached shows up when `async_task` has
      to create the broker itself. With a `broker` passed in, the same outage
      is a `post_enqueue` with `exc_info`.

Everything that queues a task goes through `async_task` and emits the pair:
`async_iter`, `async_chain`, the `Iter`, `Chain` and `AsyncTask` classes,
[schedules](schedules.md), the next link of a [chain](chain.md) and the
*Resubmit selected tasks to queue* action of the [Admin](admin.md).

#### Writing a receiver for the pair

**Match the two signals by the task, not by their order.** `post_enqueue`
hands you the very object `pre_enqueue` handed you. Keep what you open under
`id(task)`, together with the task, and on `post_enqueue` close the entry of
that task, if you have one. A single variable, or a stack popped on every
`post_enqueue`, closes the wrong entry in these cases:

- **No `pre_enqueue` for you.** A `pre_enqueue` receiver connected before
  yours raised: yours was not called, and `post_enqueue` still comes.
- **Pairs nest.** A task that runs inline in sync mode and queues another task
  emits the pair of the inner task between the two signals of the outer one.
- **Pairs interleave.** Two threads, greenlets or asyncio tasks that queue at
  the same time each emit their own pair. Keep the state per thread, or in a
  `contextvars.ContextVar` when the code runs on greenlets or asyncio.

```python
import threading
import time

from django.dispatch import receiver
from django_q.signals import post_enqueue, pre_enqueue

_local = threading.local()


@receiver(pre_enqueue)
def enqueue_started(sender, task, **kwargs):
    opened = _local.__dict__.setdefault("opened", {})
    # the task is kept too: while it is alive its id() belongs to no other
    opened[id(task)] = (task, time.monotonic())


@receiver(post_enqueue)
def enqueue_ended(sender, task, exc_info=None, **kwargs):
    entry = _local.__dict__.get("opened", {}).pop(id(task), None)
    if entry is None:
        return  # this receiver never got the pre_enqueue of this task
    elapsed = time.monotonic() - entry[1]
    print(f"The enqueue of {task['name']} took {elapsed:.3f}s")
```

An entry whose `post_enqueue` never comes stays in that mapping, with its task
and the arguments of the task. That happens when the dispatch is cut short
before it reaches your receiver, in the two ways described below, and when a
receiver is disconnected while an enqueue is in flight. If that can happen
often where your code runs, drop the entries that are older than an enqueue
can take.

**Write the two receivers as plain synchronous functions.** Django runs
`async def` receivers through `async_to_sync`, each signal on its own: the two
calls can run in different threads and in different copies of the context.
Then a value kept per thread on `pre_enqueue` is not found again on
`post_enqueue`, and a context variable set on the first can not be reset on
the second.

**Receivers run in the order they were connected, for both signals.**
`post_enqueue` does not unwind `pre_enqueue` in reverse. Two receivers that
each set the same context variable on `pre_enqueue` and reset it with their own
token on `post_enqueue` leave it holding the value of the first one. Keep what
touches one context variable in a single pair of receivers.

**A receiver that raises an `Exception` is contained.** `post_enqueue` is sent
with `send_robust`: Django logs the exception on the `django.dispatch` logger,
the receivers after it are still called, and the caller of `async_task` does
not see it. A queued task stays queued and a failed enqueue keeps its own
exception. What the receiver did before it raised is not undone, a failed query
inside the caller's database transaction for example.

Connect plain functions or methods. Django's `send_robust` itself fails in two
cases: while it logs the failure of a receiver that has no `__qualname__`, such
as a `functools.partial` object or an instance with `__call__`, and when an
`async def` receiver is connected and `async_task` is called in a thread that
is running an event loop. `async_task` contains that failure as well and logs
it at `ERROR` level on the `django-q` logger, as `Could not send post_enqueue`
with the traceback. The caller still does not see it, but the receivers Django
had not called yet are skipped for that enqueue.

!!! warning "What is not an `Exception` is not contained"
    `KeyboardInterrupt`, `SystemExit`, the [timeout](configure.md#timeout) of
    a task that is queueing another one, a timeout that a greenlet library
    raises into the code: `send_robust` does not catch them. When one is
    raised by a `post_enqueue` receiver, or lands while these receivers run:

    - the receivers after it are not called for that enqueue;
    - it reaches the caller of `async_task` in place of the result of the
      enqueue, even though the task may be in the queue.

    The same thing landing earlier, while the `pre_enqueue` receivers, the
    signing or the broker run, is reported to every `post_enqueue` receiver in
    `exc_info`. So the closing signal is certain for everything that happens
    before it is sent, and best effort while it is being sent: keep these
    receivers short, and do not depend on an entry that was never closed.

    On Python 3.14 there is one more consequence, and it is not specific to
    these signals. An exception that a signal handler raises can land while a
    lock is being taken and leave it held. The lock of a signal in Django's
    dispatcher is one of them: a process that carries on after such an
    interrupt then waits forever on its next enqueue. `pre_enqueue` is exposed
    in the same way.

**Threads.** Synchronous receivers are called in the thread that called
`async_task`.

**Writing to the task.** What a `pre_enqueue` receiver writes to `task` is
signed and queued with it. On `post_enqueue` it is too late: the task is
already signed, and what `async_task` returns is already decided.

**Queueing from a receiver.** A receiver that calls `async_task` gets the pair
of the new task as well, before its own call returns. Make sure it does not
queue again for the task it just queued, or it never stops.

### After spawning a worker process

The `django_q.signals.post_spawn` signal is emitted after a worker process has
spawned. The process name is given as the `proc_name` argument (string).

### Before executing a task

The `django_q.signals.pre_execute` signal is emitted before a task is
executed by a worker. This signal provides two arguments:

- `task`: the task dictionary.
- `func`: the actual function that will be executed. If the task was created
  with a function path, this argument will be the callable function
  nonetheless.

The `task` dictionary carries a `task["attempt"]` key stamped by the
pusher: `1` on first delivery and `N+1` on each broker re-delivery (the
pusher reads `django_q.models.Task.attempt_count` written by the monitor on
the previous attempt). Receivers wanting retry-aware behavior can branch on
`task.get("attempt", 1) > 1` without making their own database query. The
key defaults to `1` in sync mode (`Q_CLUSTER["sync"] = True`), since sync
mode bypasses the pusher and never re-delivers.

When the task comes from a [schedule](schedules.md), the dictionary also
carries a `task["schedule"]` key, from `pre_enqueue` to `post_execute`. It is a
dictionary with the `id` and the `name` of the schedule, `None` for one without
a name, and its `revision`, a number that changes every time the schedule is
[armed](schedules.md#arming-a-schedule) and is `None` until the first one. Any
other task does not have the key, so read it with `task.get("schedule")`. That
includes the later links of a [chain](chain.md), whose first link came from a
schedule.

### After executing a task

- The `django_q.signals.post_execute_in_worker` signal is emitted after a task
  is executed by a worker and processed by the **worker**. It included the `task`
  dictionary with the result. Note that this signal is **emitted from, and handled
  by, the worker process itself**, not the monitor, unlike the `post_execute`
  signal below. The worker has [handover_timeout](configure.md#handover_timeout)
  seconds (60 by default) to run these receivers and hand the result over; the
  timeout of the task does not cover them. The receiver also receives an `exc_info` keyword argument:
  `None` when the task succeeded, or a `(type, value, traceback)` triple
  mirroring `sys.exc_info()` when it raised. This lets observability tooling
  (e.g. OpenTelemetry's `span.record_exception`, Sentry's
  `capture_exception`) operate on the live exception object instead of
  reparsing the formatted string stored in `task["result"]`.
- The `django_q.signals.post_execute` signal is emitted after a task is
  executed by a worker and processed by the **monitor**. It included the `task`
  dictionary with the result.

### Around chain progression

The `django_q.signals.pre_chain_progress` and
`django_q.signals.post_chain_progress` signals are paired and emitted in the
**monitor process** immediately before and after `async_chain` enqueues the
next link of a chain. Both receive the just-finished `task` dictionary.

Chain progression happens in the monitor process rather than the worker that
finished the task, so any cross-process state an observer set up earlier in
the lifecycle (notably an OpenTelemetry trace context restored from
`task["otel_carrier"]`) needs a hook to be re-applied before the new link's
`pre_enqueue` fires. `pre_chain_progress` is that hook;
`post_chain_progress` is the paired tear-down. The post signal is fired from
a `finally` block, so observers can rely on it firing even if the inner
`async_chain` call raises.

The signals of the new link are emitted in between, so the order is
`pre_chain_progress`, `pre_enqueue`, `post_enqueue`, `post_chain_progress`.

## Subscribing to a signal

Connecting to a Django Q2 signal is done the same as any other Django
signal:

```python
from django.dispatch import receiver
from django_q.signals import (
    post_chain_progress,
    post_enqueue,
    post_execute,
    post_execute_in_worker,
    post_spawn,
    pre_chain_progress,
    pre_enqueue,
    pre_execute,
)

@receiver(pre_enqueue)
def my_pre_enqueue_callback(sender, task, **kwargs):
    print(f"Task {task['name']} will be queued")

@receiver(post_enqueue)
def my_post_enqueue_callback(sender, task, exc_info=None, **kwargs):
    if exc_info is not None:
        exc_type, exc, _tb = exc_info
        print(f"Enqueue of {task['name']} ended with {exc_type.__name__}: {exc}")
    else:
        print(f"Enqueue of {task['name']} went through")

@receiver(pre_execute)
def my_pre_execute_callback(sender, func, task, **kwargs):
    print(f"Task {task['name']} will be executed by calling {func}")

@receiver(post_execute)
def my_post_execute_callback(sender, task, **kwargs):
    print(f"Task {task['name']} was executed with result {task['result']}")

@receiver(post_execute_in_worker)
def my_post_execute_in_worker_callback(sender, func, task, exc_info=None, **kwargs):
    if exc_info is not None:
        exc_type, exc, _tb = exc_info
        print(f"Task {task['name']} raised {exc_type.__name__}: {exc}")
    else:
        print(f"Task {task['name']} was executed with result {task['result']}")

@receiver(pre_chain_progress)
def my_pre_chain_progress_callback(sender, task, **kwargs):
    print(f"Chain {task.get('group')} progressing past {task['name']}")

@receiver(post_chain_progress)
def my_post_chain_progress_callback(sender, task, **kwargs):
    print(f"Chain {task.get('group')} progression done for {task['name']}")

@receiver(post_spawn)
def my_post_spawn_callback(sender, proc_name, **kwargs):
    print(f"Process {proc_name} has spawned")
```
