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
emitted once for every `pre_enqueue`, in the same thread, when the call to
`async_task` that sent it is about to return or to raise. Together they let an
observer time the enqueue, or open something before it and close it afterwards,
without wrapping `async_task`. That matters because a wrapper put around
`django_q.tasks.async_task` is never called by code that imported the function
before the wrapper was installed. This signal provides two arguments:

- `task`: the same dictionary `pre_enqueue` received, including what its
  receivers wrote into it. It is the task as it was queued, not its outcome.
- `exc_info`: `None` when the enqueue went through, or a `(type, value,
  traceback)` triple mirroring `sys.exc_info()` when an exception is leaving
  `async_task`. Do not keep the triple after the receiver returns.

When it is emitted:

| Situation | `post_enqueue` is emitted | `exc_info` |
| --- | --- | --- |
| The task was handed to the broker | after the task is in the queue | `None` |
| The task ran inline, in [sync](configure.md#sync) mode | after the task ran | `None` |
| A `pre_enqueue` receiver raised | right away, nothing was queued | that exception |
| The task could not be signed, e.g. an argument that can not be pickled | right away, nothing was queued | that exception |
| The broker raised | right away | that exception |
| The task raised while running inline, in sync mode | after the task ran | the exception of the task |

In every row of the table with an exception, that same exception still reaches
the caller of `async_task`. `exc_info` reports anything that leaves the call,
also what is not an `Exception` subclass, such as a timeout raised into the
thread.

!!! note "What the signal does not say"
    - `exc_info=None` means the enqueue went through, not that the task is
      safe. A task queued inside a transaction is rolled back with it, see
      [transactional enqueue](brokers.md#transactional-enqueue).
    - A call that fails before `pre_enqueue`, for instance because the
      database of the queue can not be reached, emits neither signal.

!!! warning "Receivers of `post_enqueue`"
    - The signal is sent with `send_robust`. A receiver that raises is logged
      by Django, on the `django.dispatch` logger, and changes nothing for the
      caller: a queued task stays queued and a failed enqueue keeps its own
      exception.
    - A receiver can get a `post_enqueue` for a task whose `pre_enqueue` it
      never got. It happens when a `pre_enqueue` receiver connected before it
      raised. Close only what you opened.
    - Pairs nest. A task that runs inline in sync mode and queues another task
      emits `pre_enqueue` and `post_enqueue` for the inner task between the two
      signals of the outer one. Keep per-call state in a stack, not in a single
      variable.

Everything that queues a task goes through `async_task` and emits the pair:
`async_iter`, `async_chain`, the `Iter`, `Chain` and `AsyncTask` classes,
[schedules](schedules.md), the next link of a [chain](chain.md) and the
*Resubmit selected tasks to queue* action of the [Admin](admin.md).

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
        print(f"Task {task['name']} was not queued: {exc_type.__name__}: {exc}")
    else:
        print(f"Task {task['name']} was queued")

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
