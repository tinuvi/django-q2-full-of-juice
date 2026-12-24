# Configuration

Configuration is handled via the `Q_CLUSTER` dictionary in your `settings.py`

```python
# settings.py example
Q_CLUSTER = {
    'name': 'myproject',
    'workers': 8,
    'recycle': 500,
    'timeout': 60,
    'compress': True,
    'save_limit': 250,
    'queue_limit': 500,
    'cpu_affinity': 1,
    'label': 'Django Q2',
    'orm': 'default',
    'ALT_CLUSTERS': {
        'long': {
            'timeout': 3000,
            'retry': 3600,
            'max_attempts': 2,
        },
        'short': {
            'timeout': 10,
            'max_attempts': 1,
        },
    }
}
```

All configuration settings are optional:

<a id="name"></a>
## name

Used to differentiate between projects that share a database or a cache.
It is also the name of the queue, unless [cluster_name](#cluster_name) is set.
Defaults to `'default'`.

!!! note
    Tasks are signed. When a worker encounters a task with an invalid signature, it will be discarded or failed.

<a id="cluster_name"></a>
## cluster_name

An optional alternative name for this cluster, letting you run multiple queues on a single broker or Django site (cluster name and queue name are interchangeable).
You can also override it at startup with the `Q_CLUSTER_NAME` environment variable, or with `qcluster --name <name>`; this is also how a matching [alt-clusters](#alt-clusters) entry is selected.
Defaults to the value of [name](#name).

## log_level

The logging level for the `django-q` logger. Accepts any standard Python logging level name, e.g. `'DEBUG'`, `'INFO'` or `'WARNING'`. Defaults to `'INFO'`.

## workers

The number of workers to use in the cluster. Defaults to CPU count of the current host, but can be set to a custom number.  [^f1]

## daemonize_workers

Set the daemon flag when spawning workers. You may need to disable this flag if your worker needs to spawn child process but be careful with orphaned child processes in case of sudden termination of the main process.
Defaults to `True`.

## recycle

The number of tasks a worker will process before recycling . Useful to release memory resources on a regular basis. Defaults to `500`.

## max_rss

The maximum resident set size in kilobytes before a worker will recycle and release resources. Useful for limiting memory usage.
Only supported on platforms that implement the python resource module or install the [psutil](install.md#psutil_package) module.
Defaults to `None`.

<a id="timeout"></a>
## timeout

The number of seconds a worker is allowed to spend on a task before it's terminated. Defaults to `None`, meaning it will never time out.
Set this to something that makes sense for your project. Can be overridden for individual tasks.

Note: for systems that don't have `SIGALRM` available (e.g. Windows), it will not raise an error properly. It will kill the task, but it will keep retrying until it finishes within the given time.

See [retry](#retry) for details how to set values for timeout and retry.

<a id="time_zone"></a>
## time_zone

The timezone the scheduler counts in: a daily schedule keeps its hour when the clock changes, and a monthly one keeps its day. Defaults to `settings.TIME_ZONE` if `USE_TZ` is enabled.

An hour that the clock skips is the exception: a schedule that would run in it moves earlier by the time that is skipped, usually one hour, and stays there. One with a [cron expression](schedules.md#schedule-cron) runs as soon as the clock goes forward, and goes back to its hour the day after. In an hour that the clock repeats, it runs twice.

<a id="ack_failures"></a>
## ack_failures

When set to `True`, also acknowledge unsuccessful tasks. This causes failed tasks to be considered as successful deliveries, thereby removing them from the task queue. Can also be set per-task by passing the `ack_failure` option to `async_task`. Defaults to `False`.

<a id="max_attempts"></a>
## max_attempts

Limit the number of retry attempts for failed tasks. Set to 0 for infinite retries. Defaults to 0

<a id="retry"></a>
## retry

The number of seconds the [broker](brokers.md) will wait for a cluster to finish a task, before it's presented again.
Defaults to 60.

The value must be bigger than the time it takes to complete longest task, i.e. [timeout](#timeout) must be less than retry value and all tasks must complete
in less time than the selected retry time. If this does not hold, i.e. the retry value is less than timeout or less than it takes to finish a task,
Django-Q2 will start the task again.

For example, with the following code

```python
# settings.py
Q_CLUSTER = {
   'retry': 5,
   'workers': 4,
   'orm': 'default',
}

# example.py

from django_q.tasks import async_task

async_task('time.sleep', 22)
```

First, `time.sleep` is called by the first worker. After 5 seconds second worker will also call `time.sleep` because retry time has exceeded and the
broker return the task again for the cluster. After 21 seconds from the call to `async_task` all four workers are running the `time.sleep(22)` call
and there is one retry in queue; tasks are started after 0, 5, 10, 15 and 20 seconds after the `async_task` was called. After 22 seconds the first
worker completes and the task is acknowledged in the broker and the task is not added to task queue anymore but the task that was already in the run queue
will run also. So in this example, `time.sleep` was called 5 times.

Note also that the above issue might cause all workers to run the same long running task preventing new tasks from starting shortly after the task has been
started by `async_task`. In this case the retry time handling could cause the task that has not been started by any worker to be put on work queue again
(even multiple times).

## compress

Compresses task packages to the broker. Useful for large payloads, but can add overhead when used with many small packages.
Defaults to `False`

<a id="save_limit"></a>
## save_limit

Limits the amount of successful tasks saved to Django.
 - Set to `0` for unlimited.
 - Set to `-1` for no success storage at all.
 - Defaults to `250`
 - Failures are always saved.

## save_limit_per

The above `save_limit` for successful tasks can be fine tuned per task type using
 - Set to `"group"` to store the tasks per group
 - Other possible values are `"func"`, `"name"`, `None`
 - Defaults to `None`

<a id="guard_cycle"></a>
## guard_cycle

Guard loop sleep in seconds, must be greater than 0 and less than 60. The cluster only begins to stop at the end of a cycle, so with a long one a stop takes longer.

The [status](monitor.md#status) of the cluster is renewed in every cycle and stays valid for 10 seconds plus two cycles.

<a id="heartbeat_file"></a>
## heartbeat_file

Path of a file whose modification date the [sentinel](architecture.md#sentinel) updates in every [guard cycle](#guard_cycle), so that a probe can tell that the cluster is alive without loading Django. Defaults to `None`, which writes no file.

```python
Q_CLUSTER = {
    'name': 'myproject',
    'heartbeat_file': '/tmp/qcluster.heartbeat',
}
```

- The file only shows up once the cluster is up. What a previous run left is removed at the start.
- The date keeps being updated while the cluster stops, for as long as the running tasks take to finish. The file is not removed at the end.
- The cluster does not start when the file can not be written, and `python manage.py qcluster` exits with a non-zero code. The directory has to exist and to be writable, even when the file is already there. A file that is itself a mount does not work either.
- It does not start either when the path holds anything other than an empty file. That is not a heartbeat, so it is never deleted.
- When the file can not be written later on, the cluster goes on. An `ERROR` is logged once, until it can be written again.

See [health checks](cluster.md#health_checks) for a probe.

!!! warning
    Clusters that run in the same container or host need a path of their own, otherwise one of them hides that another is gone. Set it in [ALT_CLUSTERS](#alt-clusters).

<a id="start_method"></a>
## start_method

How the processes of the cluster are started: `'fork'`, `'spawn'` or `'forkserver'`, the [start methods](https://docs.python.org/3/library/multiprocessing.html#contexts-and-start-methods) of `multiprocessing`. Defaults to `None`, which leaves the choice to Python. On Linux that is `fork` up to Python 3.13 and `forkserver` from 3.14 on.

```python
Q_CLUSTER = {
    'name': 'myproject',
    'start_method': 'fork',
}
```

It only applies to the processes, queues and locks of the library. The default of the process that starts the cluster is not changed. A method that is not available on the platform makes the cluster fail when it starts.

!!! note
    With `spawn` and `forkserver`, a process inherits nothing: it loads Django again, from `DJANGO_SETTINGS_MODULE`. Settings made with `settings.configure()` are not there, nor are the signal receivers connected outside of `AppConfig.ready()`. With `forkserver`, the `pid` in the [status](monitor.md#status) of the cluster is the one of the fork server, which is the parent of the sentinel.

    With `fork`, choose an alternative cluster with the `Q_CLUSTER_NAME` environment variable. The processes inherit the settings that were already loaded, so `qcluster --name` has no effect on them. See [cluster_name](#cluster_name).

<a id="gc_freeze"></a>
## gc_freeze

Collects the garbage and freezes the heap, with `gc.collect()` and `gc.freeze()`, right before each fork: the one of the [sentinel](architecture.md#sentinel) and those of the pusher, the monitor and every worker, recycled ones included. Defaults to `False`.

A forked process shares the memory of its parent until one of them writes to it. The garbage collector writes to every object it goes through, so the first full collection of a worker copies most of what it shared. Frozen objects are left out of it. A worker of a project with little more than Django keeps about 20 MB less for itself, and the more your project has in memory, the larger the difference.

```python
Q_CLUSTER = {
    'name': 'myproject',
    'start_method': 'fork',
    'gc_freeze': True,
}
```

- It only works with `fork`. With any other [start_method](#start_method), including the default one of the platform, the cluster fails when it starts.
- Only what is loaded before the fork is shared. Django loads your apps and models by then, but the module of a task is imported by each worker, when it first runs one. Import it in `AppConfig.ready()` to share it as well.
- It runs before the hooks your project registers with `os.register_at_fork`.

<a id="exit_on_abnormal_death"></a>
## exit_on_abnormal_death

When set to `True`, the cluster stops with exit code `70` as soon as a worker, the pusher or the monitor dies abnormally, instead of reincarnating it. Defaults to `False`.

A process that is killed while it reads from or writes to one of the internal queues leaves that queue locked for good.
Its replacement then waits on the lock forever while the cluster keeps reporting a healthy status. See [abnormal deaths](architecture.md#abnormal_deaths) for the details.
Exiting hands the problem to whatever restarts the cluster, which then starts over with fresh queues.

!!! warning
    Enable it only when something restarts the cluster after a non-zero exit code: a Kubernetes `restartPolicy`, a systemd unit with `Restart=on-failure`, a Docker restart policy or a process manager. Without it the cluster just stays down.

What counts as an abnormal death:

| Process | Abnormal death |
|---|---|
| Worker | Any death other than a [timeout](#timeout) or a [recycle](#recycle) that ended with exit code `0`. A worker the sentinel had to stop while the result queue was being written to counts as well, see [abnormal deaths](architecture.md#abnormal_deaths). |
| Pusher, monitor | A death with a non-zero exit code. A pusher that leaves after a broker error ends with exit code `0` and is still reincarnated. |

What happens then:

- The sentinel logs a `CRITICAL` line with the exit code of the dead process and, if it was killed by a signal, the name of that signal.
- Every other process of the cluster is killed with `SIGKILL`. The [stop procedure](architecture.md#stop_procedure) is skipped because it needs the same queues.
- The sentinel exits within 10 seconds of noticing the death, and `python manage.py qcluster` exits with code `70`.

Everything the cluster held in memory goes with it: tasks that were running in other workers, tasks the pusher had already taken from the broker (up to [queue_limit](#queue_limit)) and results the monitor had not saved yet.
None of them was acknowledged, so the [broker](brokers.md) hands those tasks out again after [retry](#retry) seconds.

With this option enabled the `qcluster` command reports how the cluster ended:

| Situation | Exit code |
|---|---|
| Stopped by `SIGTERM` or `SIGINT`, even when the signal also reached the sentinel | `0` |
| Abnormal death of a process during such a stop: the sentinel ends at once and logs `70`, but the stop was requested, so nothing has to start the cluster again | `0` |
| Abnormal death of a worker, the pusher or the monitor | `70` |
| The sentinel itself ended without being asked to | Its exit code, or `128` plus the signal number when a signal killed it |

A cluster that can not start, e.g. because the broker can not be reached, makes the command exit with the exit code of the sentinel whether this option is enabled or not.

!!! note
    When the sentinel itself is killed, the command exits but nobody is left to stop the workers, the pusher and the monitor. They keep running until whatever supervises the cluster removes them, as a container runtime or a systemd control group does.

!!! tip
    A worker that ends with a non-zero exit code while it [recycles](#recycle) counts as an abnormal death. Before enabling this option, look for `after death while recycling` in the logs of a cluster that runs without it. Each of those lines would become a restart of the cluster.

<a id="handover_timeout"></a>
## handover_timeout

The number of seconds a worker may take to hand over the result of a task, which includes running the receivers of the [post_execute_in_worker](signals.md) signal. Defaults to `60`.

The [timeout](#timeout) of a task only covers the task itself. A worker that does not finish the handover in time is stopped and replaced, and the result of that task is lost.
Raise this value if you have receivers that legitimately need longer.

<a id="sync"></a>
## sync

When set to `True` this configuration option forces all `async_task` calls to be run with `sync=True`.
Effectively making everything synchronous. Useful for testing. Defaults to `False`.

<a id="queue_limit"></a>
## queue_limit

This does not limit the amount of tasks that can be queued on the broker, but rather how many tasks are kept in memory by a single cluster.
Setting this to a reasonable number, can help balance the workload and the memory overhead of each individual cluster.
Defaults to `workers**2`.

## label

The label used for the Django Admin page. Defaults to `'Django Q'`

<a id="catch_up"></a>
## catch_up

The default behavior for schedules that didn't run while a cluster was down, is to play catch up and execute all the missed time slots until things are back on schedule.
You can override this behavior by setting `catch_up` to `False`. This will make those schedules run only once when the cluster starts and normal scheduling resumes.
[Cron](schedules.md#schedule-cron) schedules are the exception: they skip the times they missed, whatever the value.
Defaults to `True`.

<a id="orm_configuration"></a>
## orm

The alias of the database the [broker](brokers.md) keeps the queue in. Defaults to `'default'`, so a project with a single database has nothing to set. It has to be a PostgreSQL one:

```python
# example with the queue in a database of its own

Q_CLUSTER = {
    'name': 'DjangORM',
    'workers': 4,
    'timeout': 90,
    'retry': 120,
    'queue_limit': 50,
    'bulk': 10,
    'orm': 'queue'
}
```

If you need better performance, consider a database other than the one of the main project.
Set `orm` to the name of that database connection and make sure you run migrations on it using the `--database` option.
Keep in mind that a task only joins the transaction of the code that queues it when both use the same database, see [transactional enqueue](brokers.md#transactional-enqueue). This goes for the scheduler too: if it fails right after it queued the task of a schedule, it queues it again in the next round. [has_pending_run()](schedules.md#pending-runs) and the guarantee of [arm_schedule()](schedules.md#arming-a-schedule) need both in the same database.

!!! warning "Settings of the removed brokers"
    This fork ships the ORM broker only. `redis`, `django_redis`, `iron_mq`, `sqs`, `mongo`, `mongo_db` and `broker_class` are no longer settings.

    - A project that was on one of those brokers and still has its settings in `Q_CLUSTER` fails to start with `ImproperlyConfigured`, instead of having its queue silently moved to the database.
    - A project that was already on the ORM broker and merely carries one of them, e.g. a `redis` block next to `orm`, starts with a warning that says they are ignored.
    - A project with no broker setting at all used the Redis broker on `localhost`. Nothing tells it apart from one that wants the new default, so it starts on the ORM broker.

    If you need one of those brokers, use upstream [django-q2](https://github.com/django-q2/django-q2).

<a id="bulk"></a>
## bulk

Sets the number of messages each cluster tries to get from the broker per call. A higher number saves queries when the queue is busy.
Keep in mind however that settings this too high can degrade performance with multiple clusters or very large task packages.

Defaults to `1`.

## poll

Sets the seconds the cluster waits before it asks the database again when the queue is empty.
Defaults to `0.2` (seconds).

## cache

The cluster keeps its statistics in the Django [cache framework](https://docs.djangoproject.com/en/stable/topics/cache/#setting-up-the-cache), where the [monitor](monitor.md) and health checks read them.
You can indicate which cache to use by setting this value. Defaults to `default`.

The cache has to be shared by every process that reads those statistics. The local-memory cache, Django's default, is private to each process and will show no cluster at all.

<a id="cached"></a>
## cached

Switches all task and result functions from using the database backend to the cache backend. This is the same as setting the keyword `cached=True` on all task functions.
Instead of a bool this can also be set to the number of seconds you want the cache to retain results. e.g. `cached=60`

## scheduler

You can disable the scheduler by setting this option to `False`. This will reduce a little overhead if you're not using schedules, but is most useful if you want to temporarily disable all schedules.
Defaults to `True`

## testing

Used internally to manage workarounds during Django Q2's own test suite. Leave it at its default for normal operation. Defaults to `False`.

<a id="error_reporter"></a>
## error_reporter

You can redirect worker exceptions directly to various error reporters (for example [Rollbar](https://rollbar.com/) or [Sentry](https://docs.sentry.io/)) by installing Django Q2 with the necessary [extras](https://setuptools.readthedocs.io/en/latest/setuptools.html#declaring-extras-optional-features-with-their-own-dependencies).

To enable installed error reporters, you must provide the configuration settings required by an error reporter extension:

```python
# error_reporter config--rollbar example
Q_CLUSTER = {
    'error_reporter': {
        'rollbar': {
            'access_token': '32we33a92a5224jiww8982',
            'environment': 'Django-Q2'
        }
    }
}
```

For more information on error reporters and developing error reporting plugins for Django Q2, see [errors](errors.md).

## cpu_affinity

Sets the number of processor each worker can use. This does not affect auxiliary processes like the sentinel or monitor and is only useful for tweaking the performance of very high traffic clusters.
The affinity number has to be higher than zero and less than the total number of processors to have any effect. Defaults to using all processors:

```text
# processor affinity example.

4 processors, 4 workers, cpu_affinity: 1

worker 1 cpu [0]
worker 2 cpu [1]
worker 3 cpu [2]
worker 4 cpu [3]

4 processors, 4 workers, cpu_affinity: 2

worker 1 cpu [0, 1]
worker 2 cpu [2, 3]
worker 3 cpu [0, 1]
worker 4 cpu [2, 3]

8 processors, 8 workers, cpu_affinity: 3

worker 1 cpu [0, 1, 2]
worker 2 cpu [3, 4, 5]
worker 3 cpu [6, 7, 0]
worker 4 cpu [1, 2, 3]
worker 5 cpu [4, 5, 6]
worker 6 cpu [7, 0, 1]
worker 7 cpu [2, 3, 4]
worker 8 cpu [5, 6, 7]
```

In some cases, setting the cpu affinity for your workers can lead to performance improvements, especially if the load is high and consists of many repeating small tasks.
Start with an affinity of 1 and work your way up. You will have to experiment with what works best for you.
As a rule of thumb; cpu_affinity 1 favors repetitive short running tasks, while no affinity benefits longer running tasks.

!!! note
    The `cpu_affinity` setting requires the optional [psutil](install.md#psutil_package) module.

    *Psutil does not support cpu affinity on OS X at this time.*

<a id="alt-clusters"></a>
## ALT_CLUSTERS

For multiple clusters working on multiple queues to run in one Django site.
ALT_CLUSTERS should be a dict with cluster_name as its key, and the value is the configuration for the cluster
with the key as its name. The configuration items are consistent with Q_CLUSTER,
except for a few items such as name/cluster_name/ALT_CLUSTER, which are not available of course.

See [multiple queues](cluster.md#multiple-queues).

!!! note
    For a cluster, if its name is in ALT_CLUSTERS, the config item in ALT_CLUSTER will override
    the same config item in the Q_CLUSTER root. Other config items in Q_CLUSTER root remain in effect for this cluster.

## Footnotes

[^f1]: Uses `multiprocessing.cpu_count()` which can fail on some platforms. If so , please set the worker count in the configuration manually or install [psutil](install.md#psutil_package) to provide an alternative cpu count method.
