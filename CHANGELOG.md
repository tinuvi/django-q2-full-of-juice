# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.7.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.7.0) (2026-12-24)

There are no migrations, and nothing that can break a project.

### Added
- [`Stat.cluster_name`](https://tinuvi.github.io/django-q2-full-of-juice/monitor/#stat), the name of the cluster and of the queue it works on. With [multiple queues](https://tinuvi.github.io/django-q2-full-of-juice/cluster/#multiple-queues), nothing in the status told which queue a cluster works on.

## [0.6.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.6.0) (2026-12-24)

There are no migrations. What can break a project is marked as **Breaking** below.

### Changed
- **Breaking:** schedules with a cron expression need [`croniter`](https://github.com/pallets-eco/croniter) 6.1 or later. With an older one, a schedule can run one hour off, or twice, on the first run after the clock changes: `0 22 * * 1-5` could run at 21:00 and at 22:00 on the Monday after. The `testing` extra asks for it, and nothing else checks the version that you have. If you upgrade it:
  - A schedule whose time is in the hour that the clock repeats, such as `30 1 * * *` in New York, now runs twice that day. It ran once, and one hour late the day after.
  - `croniter` 7.0 and 8.0 [give another meaning to some expressions](https://github.com/pallets-eco/croniter/blob/8.0.1/CHANGELOG.rst). With 8.0, for example, `0 0 13 * fri#2` only runs on a Friday the 13th, instead of on the second Friday of each month, and `0 0 */5 * 0-6` runs every day.
  - They also refuse some that were accepted, such as `0 0 0 * * *`, and 8.0 also `0 0 * * 5,5#3`. A stored schedule with one of them does not run, and logs an error in each round of the scheduler. To find them, call `django_q.models.validate_cron(schedule.cron)` on each schedule of the type `CRON`.
  - `croniter>=6.1,<7` gets the clock right without the changes of 7.0 and 8.0. It has one of its own: a step that starts at the maximum of its field counts from the minimum, so `0 9 * * 6/1` runs every day and `59/15 * * * *` every 15 minutes.

### Fixed
- `Stat.get_all()` no longer leaves out a running cluster when another one is gone, such as after a deploy. It could happen once for each one that was gone, and a health check that reads it would fail.
- Monthly, bimonthly, quarterly and yearly schedules keep their day in the [`time_zone`](https://tinuvi.github.io/django-q2-full-of-juice/configure/#time_zone) of the project. The months were counted in UTC, so a run on January 28 at 22:00 in São Paulo was followed by one on February 27. A yearly one also keeps its hour when the clock changes, [unless the clock skips it](https://tinuvi.github.io/django-q2-full-of-juice/configure/#time_zone).
  - A schedule that has already moved stays on its new day until you change its `next_run`.
  - One that runs late on the last day of the month could stay there by accident, because in UTC that was the 1st. It now moves to the 28th after February, [as documented](https://tinuvi.github.io/django-q2-full-of-juice/schedules/#last_day_of_the_month). To always run on the last day, use a cron expression such as `0 22 L * *`.
- `timeout=None` in a task no longer kills the worker. It leaves the `timeout` of the cluster, as when there is none in the task. `-1` is no timeout.
- `cluster` works in the links of a chain, in `async_iter` and in `Iter`, which ignored it and used the default cluster. If you already pass it, that cluster has to be running, and [its cached results are read with its broker](https://tinuvi.github.io/django-q2-full-of-juice/cluster/#multiple-queues).
- `async_iter` takes a queryset. The tasks ran, but the result could not be saved.
- A task can return a queryset, which is saved as a list. The result was lost, or was only the value when there was a single row with a single column. The query is now part of the task: it counts for the `timeout`, and an error in it is a failure of the task. With `cached` the result is still a queryset.
- `result_group_cached` and `fetch_group_cached` count the results with the `broker` they are given. With `count` they looked at the default cluster, and waited for the whole `wait`, or with no end without one.
- The `hook` of a task with `cached`, or with the setting of the same name, is called when the result gets to the cache. It was only called if somebody saved that task to the database later. A task that fails calls it again on each retry.
- A process that starts a cluster from its own code, with `call_command("qcluster", run_once=True)` or `Cluster().start()`, keeps working with the database when the start method is `fork`. The cluster closed the connection it inherited, which was the one of that process, and the next query failed with `server closed the connection unexpectedly`. That process now gets a new connection.
- **Breaking:** `schedule` and `arm_schedule` refuse an `intended_date_kwarg` that can not be the name of an argument, such as `intended-date` or `class`, with a `ValidationError`. The check was there but never refused anything. A schedule that is already stored keeps running, but `arm_schedule` also refuses that name when the schedule exists, and the admin asks for a valid one the next time you save it.
- A task with `cached` keeps its `group` when it is read with `fetch(task_id, cached=True)`, as it did with `fetch_group`.
- `HumanHasher` raises a `ValueError` for a list that does not have 256 words. It failed with a `TypeError` about a missing argument.

### Removed
- **Breaking:** the `qmonitor`, `qmemory` and `qinfo` commands, with `django_q.monitor_terminal`. They drew a screen for a person at a terminal, and were of little use in a container or to a script. The status of the clusters that they showed is still in [`django_q.status.Stat`](https://tinuvi.github.io/django-q2-full-of-juice/monitor/). The task rate and the average time of `qinfo`, and the memory of `qmemory`, have no replacement. `blessed` and `wcwidth` are not used anymore, so you can remove them from your project, and the `testing` extra does not install them.
- **Breaking:** `django_q.VERSION`, which said `1.10.0` in every version of this library. Use `importlib.metadata.version("django-q2-full-of-juice")`.
- The support for `pytz`, which was only used with the `USE_DEPRECATED_PYTZ` setting that Django 5.0 removed. The time zones always come from `zoneinfo`.
- **Breaking:** the support for databases other than PostgreSQL, the only one the library is tested on. The scheduler relies on its row locks, which SQLite ignores. The code that made an exception for the others is gone, so with them [`end_schedule`](https://tinuvi.github.io/django-q2-full-of-juice/schedules/#end_schedule), for example, no longer works.
- The translation catalogs. The library is available in English only. No version of `django-q2-full-of-juice` on PyPI had them compiled, so nothing changes unless your project compiled them itself, for example with `compilemessages` in a folder that has the virtual environment inside. Such a project now sees English in the admin and in the logs.

## [0.5.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.5.0) (2026-12-22)

**Run the migrations before you start this version:** until then no task can be queued. Projects coming from `0.4.0` do not have to change any setting. What can break a project is marked as **Breaking** below. The rest of what is in **Changed** and **Fixed** can also change what you see, such as how long a stop takes or what is logged about a schedule that failed.

### Added
- `django_q.tasks.arm_schedule`, which makes sure that a schedule with a given name is going to run. When there is one already it can keep it, replace it, or only move it to an earlier time, and it returns the schedule with what happened. Once the transaction of the caller is committed there is a run ahead that sees its data, also when the scheduler was running that schedule at that moment.
- `django_q.tasks.has_pending_run`, which tells whether a schedule with a given name has a run ahead: scheduled, in the queue or with a worker.
- `django_q.tasks.end_schedule`, called by a task to end the schedule that created it. The schedule is deleted as soon as that function returns, unless it was armed again in the meantime. A run that was queued by `0.4.0` does not know its schedule, so there the function returns `False`.
- The task package of a schedule has a `schedule` key, with the `id`, the `name` and the `revision` of the schedule. Receivers of the signals see it. Any other package is as before.
- The columns `Schedule.revision` and `OrmQ.schedule_name`, both nullable.
- `heartbeat_file` setting, off by default: the path of a file whose modification date the sentinel updates in every guard cycle, also while the cluster stops. A liveness probe can read it with a shell, without loading Django. The file only shows up once the cluster is up, what a previous run left is removed at the start, and a path that can not be written makes `manage.py qcluster` exit with a non-zero code. See [Health checks](https://tinuvi.github.io/django-q2-full-of-juice/cluster/#health_checks).
- `start_method` setting: `fork`, `spawn` or `forkserver` for the processes, queues and locks of the library, without changing the default of the process that starts the cluster. Not set by default, which leaves the choice to Python: on Linux, that went from `fork` to `forkserver` in Python 3.14.
- `gc_freeze` setting, off by default: collects the garbage and freezes the heap right before each fork, recycled workers included, so that a garbage collection in a worker no longer copies the memory it shares with its parent. It only works with `fork`: any other start method makes the cluster fail when it starts.
- `django_q.tasks.schedule_arguments`, which reads the arguments of a schedule the way the scheduler does.
- `django_q.scheduler.due_schedules`, the search for the schedules to run, on its own. A tracer can leave out this query, which runs all the time, without losing the ones that queue the tasks.
- `django_q.exceptions.ScheduleArgumentsError`, a `ValueError` for arguments that can not be stored or read back. It says the position and the type, never the value.

### Changed
- **Breaking:** the name of a schedule is unique in the database, unless it is null or empty. Only `schedule()` used to look for a repeated one, before it saved, so two calls at the same time could both succeed. Now `Schedule.objects.create()`, `save()` and the admin refuse it too.
  - `schedule()` still raises an `IntegrityError` for a repeated name, also when it loses the race, and the transaction of the caller stays usable. To know who is first it waits for the other transaction that is creating the same name, so two transactions that create the same names in opposite orders end in a deadlock.
  - The migration stops when there are repeated names and lists them with their ids. It deletes nothing: rename or delete the ones you do not need, and migrate again.
  - You can migrate while processes of `0.4.0` are still running. The runs that they put in the queue are not seen by `has_pending_run`.
- **Breaking:** a key of `q_options` that is not an option raises a `TypeError` with its name, in `async_task`, `async_iter`, `async_chain`, `schedule` and the `AsyncTask`, `Iter` and `Chain` classes. So does a `broker` in the `q_options` of `schedule`, which can not be stored: the schedule lost all of its keyword arguments. What is not a dictionary is refused with its type. An unknown key used to be ignored, so a typo in `timeout` went unnoticed; in `async_iter` it reached the function as an argument. `async_chain` checks every link before it queues the first one.
  - What is already stored is not refused: a schedule, or a chain that was in the queue during the upgrade, runs as before and logs a `WARNING` with the name of the key. The exception is a schedule that was stored with a `broker` there: its `kwargs` can not be read, which is now an error, as told below.
- **Breaking:** `schedule()` raises a `ScheduleArgumentsError` for an argument that would not be the same once stored and read back, such as a `UUID`, a `Decimal`, a `datetime` or an enum. It used to store a text that the scheduler could not read.
- **Breaking:** a schedule whose `kwargs` can not be read no longer runs without them: it is an error. The same goes for what used to be dropped in silence, as the `1` in `1, a=2`.
- **Breaking:** the `enqueue` method of the broker has a new optional argument, `schedule_name`, and the scheduler passes it on for a schedule with a name. It only matters to a project that starts a `Cluster` with a broker class of its own: if that class overrides `enqueue` without this argument, a schedule with a name is not queued, stays due and is logged every round. Accept the argument and pass it to the method of the parent class. `manage.py qcluster` always uses the ORM broker.
- One schedule that can not run no longer stops the others. Each one runs in a transaction of its own, instead of one for the whole round, and the one that failed is skipped, stays due and is logged every round. The round only ends early when there is no connection to the database, or when the cluster is told to stop.
  - The `ERROR` of a schedule that failed still starts with `Could not create task from schedule`, followed by its name or id, the type of the error and where it was raised. It no longer has the message of the exception nor `exc_info`: both can show the arguments of the schedule, which can be personal data.
  - For a schedule locked by another transaction the scheduler waits up to 1 second, and up to 5 in a round, after it has gone through the others. Then it leaves it for the next round, with a `WARNING`. It used to wait without a limit, and the sentinel with it.
  - A round with thousands of schedules due takes longer than in `0.4.0`, three to four times as long when the database is some milliseconds away, because each one has its own transaction. Between one schedule and the next, the sentinel now does the work of a guard cycle when it is time for one: it replaces the processes that are gone, and renews the status of the cluster and the [heartbeat file](https://tinuvi.github.io/django-q2-full-of-juice/configure/#heartbeat_file). A request to stop no longer waits for the end of the round either, and the schedules that are left stay due.
  - The next run of a schedule is stored right before its task is queued, still in the same transaction, so that a task that runs inline or a receiver can arm the same schedule. A receiver of `pre_enqueue` or `post_enqueue` that looks at the schedule finds it that way, with `repeats` at `0` if it was to run once. The signals of the `Schedule` model are still sent afterwards, and there the database already has the new `next_run` and `repeats`. A schedule that is deleted by its own inline task, or by a receiver, no longer comes back.
- The status of a cluster in the cache is valid for 10 seconds plus two `guard_cycle`, 11 seconds by default, instead of always 3. With a `guard_cycle` of 3 seconds or more, or when starting a process held the sentinel for that long, a cluster that was alive could vanish from `Stat`, `qinfo` and `qmonitor`. One that is gone now takes longer to vanish.

### Fixed
- `async_task` no longer removes `task_name` from the `q_options` dictionary of the caller. Using the same dictionary for a second task lost the name.
- A chain goes on after a link that succeeded and is not saved, because of `save=False` or of a negative `save_limit`. It used to end there, without any error.
- Importing the library no longer creates semaphores nor processes. It created a queue to find out whether its size is available, which also starts a `resource_tracker` process when the start method is not `fork`, as on Linux with Python 3.14. Short commands left that process behind. `Conf.QSIZE` is now found out when it is first read.
- `croniter` is imported when a cron expression is first used and not with the library: some of its versions run a subprocess on import. `django_q.conf.croniter` still works.
- The stop procedure no longer waits for good when the last worker leaves, to recycle or after a timeout, while the task queue is full. With one worker, whose [queue_limit](https://tinuvi.github.io/django-q2-full-of-juice/configure/#queue_limit) is `1` by default, and a low `recycle`, that happened in many of the stops of a busy cluster. The sentinel now replaces a worker that leaves this way during the stop too, unless another one was killed in the meantime.
  - Every task that the cluster has in memory runs before it ends. When all the workers left before that, the ones that were left used to wait for `retry` seconds. So such a stop can take longer than in `0.4.0`: as long as with workers that do not recycle, plus the start of each new worker. That start is short with `fork`, and can add up to several seconds with `forkserver`, the default on Linux with Python 3.14, or `spawn`. Check that whatever stops your cluster waits for that long before it kills it.
- With a [guard_cycle](https://tinuvi.github.io/django-q2-full-of-juice/configure/#guard_cycle) of 30 seconds or more, a cluster that runs the scheduler stops when it is told to. It used to go on for good.
- A worker that is stuck in a task, where its own alarm can not interrupt it, is replaced after its [timeout](https://tinuvi.github.io/django-q2-full-of-juice/configure/#timeout) with any `guard_cycle`. The sentinel waited for a count that ended in exactly zero, which it never did with many values other than the default, such as `0.1`, `2` or `5` with a `timeout` of `60`: that worker stayed stuck for good. With a `guard_cycle` of more than 3 seconds that count could also make a task that ends its worker with `sys.exit()` look like a recycle or a timeout, which `exit_on_abnormal_death` lets pass.
- With `exit_on_abnormal_death`, a process that dies while the stop procedure waits also ends the cluster, at once. Until now the cluster waited for good when the only worker died with tasks still to be handed over, and nobody noticed when the monitor died with results still to be saved. The sentinel logs the death and exits with `70`, but `manage.py qcluster` still exits with `0`, as after any stop that was requested.
- A `SIGTERM` or `SIGINT` that arrives while `qcluster` starts is no longer lost. During the fork of the sentinel the cluster ignored it and kept running, and right before it the command ended with an `AttributeError`.
- The status of the cluster is also renewed while the stop procedure waits for room in a task queue that is full, which can take as long as a task.
- A task queued with a `chain` and no `group` no longer ends the monitor with a `KeyError`. With `cached` and a `group`, and no `sync`, its result is no longer lost.
- `async_iter` and `Iter` pass the keyword arguments of the function on when the options come in `q_options`. They were dropped. The `q_options` dictionary of the caller is no longer changed.
  - The options given as keywords next to `q_options` were dropped too, and now count, as in `async_task`. With `async_iter(f, args, q_options={"timeout": 9}, cached=60)` the result is now in the cache and not in the database, and with `sync=True` the tasks run inline. The same goes for the `cached`, `sync` and `broker` of `Iter`. An option given in both places is the one of `q_options`, and the keyword goes to the function, also as in `async_task`.
  - `broker=None` stands for the default broker instead of raising an `AttributeError`.
- `q_options=None` is the same as no `q_options`, also in `AsyncTask`. It raised an `AttributeError`.
- With [orm](https://tinuvi.github.io/django-q2-full-of-juice/configure/#orm) in another database than the schedules, the scheduler queued the first due schedule again in every round and never got to the others. Queueing a task no longer discards a transaction that is open on another database.

## [0.4.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.4.0) (2026-12-18)

### Added
- `post_enqueue` signal, paired with `pre_enqueue`. Observers can now time an enqueue, or open something before it and close it afterwards, without wrapping `async_task`. A wrapper misses every caller that imported the function before it was installed. See [Signals](https://tinuvi.github.io/django-q2-full-of-juice/signals/).
  - It is sent once for every `pre_enqueue`, when the call to `async_task` is about to return or to raise: after the task was handed to the broker, after it ran inline in sync mode, and when a `pre_enqueue` receiver, the signing or the broker fails.
  - It carries the `task` dictionary `pre_enqueue` received and `exc_info`: `None`, or the `(type, value, traceback)` tuple of the exception leaving `async_task`, the same convention as `post_execute_in_worker`. Receivers match the two signals by that `task` object.
  - It is sent with `send_robust`: a receiver that raises an `Exception` changes neither the result nor the exception of the enqueue. What is not an `Exception`, such as an interrupt or a timeout raised into the thread, is not contained when it lands in one of these receivers: it skips the ones after it and reaches the caller.
  - A failure of the dispatch itself does not reach the caller either, as when Django can not log a failed receiver that has no `__qualname__`. `async_task` logs it at `ERROR` level on the `django-q` logger, as `Could not send post_enqueue`.
  - `pre_enqueue` is unchanged and nothing is added to the task dictionary.

### Changed
- The `Enqueued` and `Pushed` log records of `async_task` are parameterized: the two lines moved inside the block that sends `post_enqueue`, and the project logs with parameters. Their text, level and logger are the same; `record.msg` is now the template, with the values in `record.args`.

## [0.3.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.3.0) (2026-12-11)

**Breaking release.** This fork now supports a single broker, the Django ORM broker. If you use the Redis, IronMQ, Amazon SQS or MongoDB broker, or a custom broker class, stay on `0.2.0` or use upstream [django-q2](https://github.com/django-q2/django-q2), which keeps all of them.

Projects that already use the ORM broker have nothing to change: `orm` keeps working as before. If their `Q_CLUSTER` still carries a setting of a removed broker, they get a warning asking to remove it.

A project with no broker setting at all was on the Redis broker of `localhost`. It can not be told apart from one that wants the new default, so it starts on the ORM broker without any error.

### Removed
- **Breaking:** the Redis, IronMQ, Amazon SQS and MongoDB brokers (`django_q.brokers.redis_broker`, `django_q.brokers.ironmq`, `django_q.brokers.aws_sqs` and `django_q.brokers.mongo`).
- **Breaking:** the settings that existed only for them: `redis`, `django_redis`, `iron_mq`, `sqs`, `mongo` and `mongo_db`, together with the matching `Conf` attributes.
- **Breaking:** the `broker_class` setting and `Conf.BROKER_CLASS`. The `Broker` base class stays as the interface the cluster uses, but there is no longer a setting to plug in another implementation.
- The optional dependencies that existed only for those brokers, also dropped from the `testing` extra: `redis`, `hiredis`, `django-redis`, `iron-mq`, `boto3` and `pymongo`.

### Changed
- **Breaking:** the ORM broker is the broker, with no setting needed. `get_broker()` always returns `django_q.brokers.orm.ORM`; before, it fell back to Redis when no broker was configured. `orm` now defaults to `'default'`, also when it is set to `None`, and only says which database holds the queue.
- **Breaking:** a `Q_CLUSTER` that selected a removed broker through `redis`, `django_redis`, `iron_mq`, `sqs`, `mongo`, `mongo_db` or `broker_class` raises `ImproperlyConfigured` when the settings are loaded. The alternative was to ignore them and silently move the queue of an upgraded project to the database. When `orm` was already the setting in effect, the leftover ones only produce a warning.
- The cluster statistics are always kept in the Django cache framework. The Redis broker used to store them in Redis itself; every other broker already used the cache.
- The Queued tasks page is always registered in the Django Admin. It used to be registered only when `orm` was set.

## [0.2.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.2.0) (2026-11-28)

### Added
- `exit_on_abnormal_death` setting, off by default. When enabled, the cluster kills its processes and exits with code `70` as soon as a worker, the pusher or the monitor dies abnormally, instead of reincarnating it over queues the dead process may have left locked. A worker dies abnormally when it is gone for any reason other than a timeout or a recycle that ended with exit code `0`; the pusher and the monitor when they end with a non-zero exit code. The stop procedure looks for such deaths too. Meant for clusters restarted by a supervisor.
- `handover_timeout` setting, `60` seconds by default: how long a worker may take to hand over a result, receivers of `post_execute_in_worker` included, before the sentinel stops and replaces it.
- `Cluster.wait()`, which blocks until the sentinel exits and returns the exit code the hosting process should end with.

### Changed
- With `exit_on_abnormal_death` enabled, `manage.py qcluster` waits for the cluster and exits with `0` after `SIGTERM` or `SIGINT`, `70` after an abnormal death, or the exit code of the sentinel when it ended on its own. The exit code is unchanged while the setting is off.
- The `CRITICAL` lines logged when a worker, the pusher or the monitor dies now carry the exit code of the process and the name of the signal that killed it, e.g. `reincarnated worker Process-1 after death (exit code -9, SIGKILL)`.
- A worker that ends with a non-zero exit code while recycling is now logged as `CRITICAL` `reincarnated worker ... after death while recycling (exit code N)` instead of `INFO` `recycled worker ...`. One that ends with a non-zero exit code on its own after its task timed out is logged as `... after death (exit code N)` instead of `... after timeout`.
- A worker stuck while handing over a result, e.g. inside a `post_execute_in_worker` receiver that never returns, is stopped and replaced after `handover_timeout` seconds. Before, it blocked the sentinel for as long as it stayed there.
- The sentinel waits for a worker it stops on timeout to be gone, and kills it if `SIGTERM` did not end it within a second.

### Fixed
- The sentinel no longer freezes when a worker is killed while it holds its timer lock. It used to wait for that lock forever, which stopped the guard loop and the cluster status updates.
- A worker stopped on timeout can no longer leave the result queue locked. It could be terminated in the middle of writing its result, after which no result was ever saved again. The sentinel now holds the write lock of the result queue while it stops a worker.
- `Cluster.start()`, and with it `manage.py qcluster`, no longer hangs forever when the sentinel ends before the cluster is up, e.g. because the broker can not be reached. The command then exits with the exit code of the sentinel, whatever `exit_on_abnormal_death` is set to.
- `SIGTERM` or `SIGINT` received while the cluster is still starting no longer makes `Cluster.start()` fail with an `AttributeError`: the cluster stops and `manage.py qcluster` exits with `0`.

## [0.1.0](https://github.com/tinuvi/django-q2-full-of-juice/tree/0.1.0) (2026-05-20)

First release of the **django-q2-full-of-juice** fork. Versioning restarts at `0.1.0` to signal a clean break from the upstream `django-q2` line; the import path (`django_q`) is unchanged.

### Changed
- Test suite migrated from `pytest` / `pytest-django` to Django's `unittest`-based runner (`manage.py test`) via `unittest-xml-reporting`.
- Minimum supported Python bumped to **3.12**; minimum supported Django bumped to **5.0**. Older versions are no longer tested.
- Single `Dockerfile` based on `python:3.12-slim` replaces the prior `Dockerfile` + `Dockerfile.dev` split.
- `test-services-docker-compose.yaml` now exposes two purpose-built services: `integration-tests` (full suite + coverage) and `lint-formatter` (`ruff` + `pyrefly`).
- All tool configuration (`ruff`, `coverage`, `pyrefly`, `isort`) consolidated into `pyproject.toml`.

### Added
- `scripts/start-tests.sh`, `scripts/start-formatter-lint.sh`, and `scripts/filter_failed_tests.py` to back the new compose services.
- `.claude/rules/main-rules.md` documenting the SDLC.
- Root-level `manage.py` for running `manage.py test` directly.
- `exc_info` keyword argument on `post_execute_in_worker`. Carries the live `(type, value, traceback)` triple from `sys.exc_info()` when the task raised (`None` on success), so observability tools can capture structured exception data without reparsing `task["result"]`.
- `pre_chain_progress` and `post_chain_progress` signals, fired in the monitor process around the `async_chain` call that enqueues the next link of a chain (covers both `save_task` and the cached-group path in `save_cached`). Lets observers re-attach cross-process state — e.g. an OpenTelemetry trace context restored from `task["otel_carrier"]` — so chain link N+1 sits under the same trace as link N. `post_chain_progress` fires from a `finally` block so it runs even if the inner `async_chain` raises.
- `task["attempt"]` stamped by the pusher on each dequeue (`1` on first delivery, `N+1` on broker re-delivery). Reads the authoritative `Task.attempt_count` so `pre_execute` receivers can detect retries without making their own database query; falls back to `1` on lookup failure. Defaults to `1` in sync mode.

### Removed
- `requirements.txt`, `ruff.toml`, `tox.ini`, `pytest.ini`, `Dockerfile.dev` (configuration consolidated into `pyproject.toml` and the single `Dockerfile`).
- `pytest`, `pytest-django`, `pytest-cov` from dev dependencies; replaced by `coverage` and `unittest-xml-reporting`.

---

## Upstream history (django-q2 ≤ 1.10.0)

The entries below this divider were authored by the upstream [django-q2](https://github.com/django-q2/django-q2) project (and, earlier, [django-q](https://github.com/Koed00/django-q)). They are retained because the code they describe still ships in this fork.

## [v1.10.0](https://github.com/django-q2/django-q2/tree/v1.10.0) (2026-05-01)

- fix: Fix incorrect signal import (#308) https://github.com/django-q2/django-q2/pull/308
- Add post_execute_in_worker signal (#309) https://github.com/django-q2/django-q2/pull/309
- Fix BadSignature after the default Django cache expires (#311) https://github.com/django-q2/django-q2/pull/311
- feat:add Simplified Chinese Translation (#314) https://github.com/django-q2/django-q2/pull/314
- Update Django Q2 compatibility information (#316) https://github.com/django-q2/django-q2/pull/316
- Don't close DB connection if async_task was called with sync=True (#301) https://github.com/django-q2/django-q2/pull/301
- Convert queue size and count to string in monitor (#319) https://github.com/django-q2/django-q2/pull/319
- Fix unbounded growth of Broker.set_stat cluster master list (#322) https://github.com/django-q2/django-q2/pull/322
- Update Python base image to 3.9-slim-bookworm (#325) https://github.com/django-q2/django-q2/pull/325
- feat: add ru locale and improve translations (#320) https://github.com/django-q2/django-q2/pull/320

## [v1.9.0](https://github.com/django-q2/django-q2/tree/v1.9.0) (2025-12-04)

- Django 6.0 support https://github.com/django-q2/django-q2/pull/307
- Fix to make tests work with redis-py > 5 https://github.com/django-q2/django-q2/pull/282

## [v1.8.0](https://github.com/django-q2/django-q2/tree/v1.8.0) (2025-04-25)

- Delete deprecated imports and unwrapping https://github.com/django-q2/django-q2/pull/261
- Remove disque from CI https://github.com/django-q2/django-q2/pull/270
- Avoid creating task run on Scheduler creation https://github.com/django-q2/django-q2/pull/268
- Update tested versions, add python 3.13 support and django 5.2 support. Drop python 3.8 support https://github.com/django-q2/django-q2/pull/271
- Move timeout function from ORM broker into class to allow easy customization https://github.com/django-q2/django-q2/pull/274

## [v1.7.6](https://github.com/django-q2/django-q2/tree/v1.7.6) (2025-01-12)

- Make poetry version fixed in CI https://github.com/django-q2/django-q2/pull/260

## [v1.7.5](https://github.com/django-q2/django-q2/tree/v1.7.5) (2025-01-12)

- perf: avoid checking success tasks when save limit is disabled https://github.com/django-q2/django-q2/pull/255
- Fix install path for CHANGELOG.md https://github.com/django-q2/django-q2/pull/258

## [v1.7.4](https://github.com/django-q2/django-q2/tree/v1.7.4) (2024-11-03)

- Decrease the MAX_RSS set in test_cluster::test_max_rss https://github.com/django-q2/django-q2/pull/240
- Fix BROKER_CLASS monkeypatch in test_brokers https://github.com/django-q2/django-q2/pull/239
- Fix 'receive_message_wait_time_seconds' SQS broker management https://github.com/django-q2/django-q2/pull/243

## [v1.7.3](https://github.com/django-q2/django-q2/tree/v1.7.3) (2024-10-15)

- Catch missing SEGALRM with AttributeError instead of ValueError https://github.com/django-q2/django-q2/pull/223
- Refactor timeout handling to handle AttributeError and ValueError for Windows users https://github.com/django-q2/django-q2/pull/234
- Fix type check for args in scheduler.py E721 https://github.com/django-q2/django-q2/pull/233
- Only trigger prometheus if configured https://github.com/django-q2/django-q2/pull/231
- Fix missing ack_id when finishing task https://github.com/django-q2/django-q2/pull/224

## [v1.7.2](https://github.com/django-q2/django-q2/tree/v1.7.2) (2024-09-09)

- Fix twine check

## [v1.7.1](https://github.com/django-q2/django-q2/tree/v1.7.1) (2024-09-08)

- Fixed date of v1.7.0
- Fixed README.rst formatting which is blocking release of latest version

## [v1.7.0](https://github.com/django-q2/django-q2/tree/v1.7.0) (2024-09-08)

**Merged pull requests:**

- Remove support for Django 3.2 and 4.1 https://github.com/django-q2/django-q2/pull/183
- Fix max attempts for value 1 https://github.com/django-q2/django-q2/pull/185
- Replace black/isort with ruff https://github.com/django-q2/django-q2/pull/188
- Fix repeating task after timeout https://github.com/django-q2/django-q2/pull/184
- fix: Oracle ORM backend compatibility #180 https://github.com/django-q2/django-q2/pull/186
- chore: Update CI for Django 4.2 Python 3.12 support https://github.com/django-q2/django-q2/pull/208
- chore: Add Support Django 5.1 https://github.com/django-q2/django-q2/pull/207
- Call mark_process_dead on worker pid if prometheus_client is installed https://github.com/django-q2/django-q2/pull/212
- Add example project https://github.com/django-q2/django-q2/pull/215
- Add index on succeeded tasks https://github.com/django-q2/django-q2/pull/164

## [v1.6.2](https://github.com/django-q2/django-q2/tree/v1.6.2) (2024-03-05)

**Merged pull requests:**

- Allow different broker on chain https://github.com/django-q2/django-q2/pull/156
- Fix formatting issues in README.rst https://github.com/django-q2/django-q2/pull/159
- Update docs to add cluster option to the async_task https://github.com/django-q2/django-q2/pull/157
- Update release/test dependencies https://github.com/django-q2/django-q2/pull/147
- Fix for Negative Repeat Count in Scheduler https://github.com/django-q2/django-q2/pull/146
- Update django.po https://github.com/django-q2/django-q2/pull/138
- Use importerror for b62_decode and avoid deprecation notification https://github.com/django-q2/django-q2/pull/134
- Specify build system in pyproject.toml https://github.com/django-q2/django-q2/pull/131

## [v1.6.1](https://github.com/django-q2/django-q2/tree/v1.6.1) (2023-10-13)

**Merged pull requests:**

- Fix strict versions for python/django https://github.com/django-q2/django-q2/pull/130

## [v1.6.0](https://github.com/django-q2/django-q2/tree/v1.6.0) (2023-10-12)

**Merged pull requests:**

- Add support for Django 5 and python 12 https://github.com/django-q2/django-q2/pull/120
- Fix for "apps not ready" in Windows and Mac https://github.com/django-q2/django-q2/pull/116
- Update broken MongoClient link in Docs https://github.com/django-q2/django-q2/pull/127
- Fix German Translation Typo https://github.com/django-q2/django-q2/pull/124
- Update Add-ons install command in install.rst https://github.com/django-q2/django-q2/pull/115
- DOCS: Correct health check import in examples.rst https://github.com/django-q2/django-q2/pull/110

## [v1.5.5](https://github.com/django-q2/django-q2/tree/v1.5.5) (2023-09-01)

**Merged pull requests:**

- Add documentation to migrate from django-q to django-q2 https://github.com/django-q2/django-q2/pull/108
- Fix not picking up result from falsy result https://github.com/django-q2/django-q2/pull/107
- Remove deprecated usage pkg_resources https://github.com/django-q2/django-q2/pull/103
- Move worker, scheduler, pusher and monitor to separate files https://github.com/django-q2/django-q2/pull/100

## [v1.5.4](https://github.com/GDay/django-q2/tree/v1.5.4) (2023-06-29)

**Merged pull requests:**

- Rerun successful tasks https://github.com/django-q2/django-q2/pull/99

## [v1.5.3](https://github.com/GDay/django-q2/tree/v1.5.3) (2023-05-14)

**Merged pull requests:**

- Add post_spawn signal. https://github.com/django-q2/django-q2/pull/93
- Post spawn docs https://github.com/django-q2/django-q2/pull/95
- Make processes identifiable with uuid4 https://github.com/django-q2/django-q2/pull/91

## [v1.5.2](https://github.com/GDay/django-q2/tree/v1.5.2) (2023-04-13)

**Merged pull requests:**

- Added Django 4.2 to the test matrix, fixed deprecation warning https://github.com/GDay/django-q2/pull/89
- Updated docs to show support for 4.2

## [v1.5.1](https://github.com/GDay/django-q2/tree/v1.5.1) (2023-04-02)

- Fix release to pipy due to changed org name

## [v1.5.0](https://github.com/GDay/django-q2/tree/v1.5.0) (2023-04-02)

**Merged pull requests:**

- Multiple queue, multiple cluster in one site https://github.com/GDay/django-q2/pull/71
- Allow building docs all formats https://github.com/GDay/django-q2/pull/77
- Remove version locking on `poetry_core` to fix regex error https://github.com/GDay/django-q2/pull/87
- Update dependencies (2023-04-02) https://github.com/GDay/django-q2/pull/88

## [v1.4.11](https://github.com/GDay/django-q2/tree/v1.4.11) (2023-01-30)

**Merged pull requests:**

- Fix missing setup file for "No matching distribution" error https://github.com/GDay/django-q2/pull/69
- Remove custom build (revert to auto create setup file) https://github.com/GDay/django-q2/pull/70

## [v1.4.10](https://github.com/GDay/django-q2/tree/v1.4.10) (2023-01-26)

**Merged pull requests:**

- Adding translation mo files automatically on build https://github.com/GDay/django-q2/pull/65
- Update all dependencies https://github.com/GDay/django-q2/pull/64
- Bump translations to latest changes https://github.com/GDay/django-q2/pull/63
- Add meaningfull process titles with currently running task name https://github.com/GDay/django-q2/pull/57
- Fix use of database router for write queries and remove Conf.HAS_REPLICA https://github.com/GDay/django-q2/pull/61 
- Add intended_date_kwarg field to Schedule https://github.com/GDay/django-q2/pull/62 
- Change task timeout logic to have now() as execution time https://github.com/GDay/django-q2/pull/58
- More explicit log messages in exception handling https://github.com/GDay/django-q2/pull/59

## [v1.4.9](https://github.com/GDay/django-q2/tree/v1.4.9) (2022-12-22)

**Merged pull requests:**

- Fix DST timezone change (move from DST to normal jump) https://github.com/GDay/django-q2/pull/56

## [v1.4.8](https://github.com/GDay/django-q2/tree/v1.4.8) (2022-12-21)

**Merged pull requests:**

- Fix: allow both ZoneInfo and Pytz depending on django version https://github.com/GDay/django-q2/pull/55

## [v1.4.7](https://github.com/GDay/django-q2/tree/v1.4.7) (2022-12-21)

**Merged pull requests:**

- Fix: handling exceptions inside job function https://github.com/GDay/django-q2/pull/51
- Fix: Daylight saving time issue with scheduler https://github.com/GDay/django-q2/pull/47
- Chore: Fix badge and add download badge https://github.com/GDay/django-q2/pull/52
- Chore: Remove release drafter https://github.com/GDay/django-q2/pull/53

## [v1.4.6](https://github.com/GDay/django-q2/tree/v1.4.6) (2022-11-30)

**Merged pull requests:**

- Fix: Log exceptions with logger.exception https://github.com/GDay/django-q2/pull/42
- Chore: flake8, isort, black https://github.com/GDay/django-q2/pull/40

## [v1.4.5](https://github.com/GDay/django-q2/tree/v1.4.5) (2022-11-13)

- Fix release workflow

## [v1.4.4](https://github.com/GDay/django-q2/tree/v1.4.4) (2022-11-13)

**Merged pull requests:**

- Fix: Deprecation warning for Django 5.x https://github.com/GDay/django-q2/pull/34
- Feat: Add biweekly and bimonthly https://github.com/GDay/django-q2/pull/36 
- Fix: Fix all translation strings and remove compiled https://github.com/GDay/django-q2/pull/36 

## [v1.4.3](https://github.com/GDay/django-q2/tree/v1.4.3) (2022-11-07)

**Merged pull requests:**

- Fix: func reference in admin https://github.com/GDay/django-q2/pull/28
- Add python 3.11 support and remove 3.7 (as it was never supported by this package anyway)

## [v1.4.2](https://github.com/GDay/django-q2/tree/v1.4.2) (2022-10-22)

**Merged pull requests:**

- Make redis dependency optional and update boto3 #22

## [v1.4.1](https://github.com/GDay/django-q2/tree/v1.4.1) (2022-10-21)

**Merged pull requests:**

- Fix typo configure.rst https://github.com/GDay/django-q2/pull/1
- Update dependencies https://github.com/GDay/django-q2/pull/2
- Show function name in log when running task https://github.com/GDay/django-q2/pull/3
- Codecov -> Coveralls https://github.com/GDay/django-q2/pull/4
- Fix: readthedocs config file https://github.com/GDay/django-q2/pull/5
- Docs updates https://github.com/GDay/django-q2/pull/6
- Feat: Release plan to pypi https://github.com/GDay/django-q2/pull/7
- Feat: Turkish translations https://github.com/GDay/django-q2/pull/8
- Fix: Connection issues with CONN_MAX_AGE > 0 https://github.com/GDay/django-q2/pull/9
- Replace use of eval() by ast.parse() + ast.literal_eval() https://github.com/GDay/django-q2/pull/10
- Admin improvements https://github.com/GDay/django-q2/pull/11
- Save limit per group/func/name https://github.com/GDay/django-q2/pull/12
- Use logger.hasHandlers() to setup fallback logging https://github.com/GDay/django-q2/pull/13
- allow atomic on external db https://github.com/GDay/django-q2/pull/14
- Fix install command and remove old warnings https://github.com/GDay/django-q2/pull/16
- Remove arrow dependency https://github.com/GDay/django-q2/pull/17
- Remove funding file, add docker/compose for development project and fix https://github.com/GDay/django-q2/pull/18
- Fix unclear error when function is not called correctly https://github.com/GDay/django-q2/pull/19
- Remove blessed dependency https://github.com/GDay/django-q2/pull/20
- Release new version and docs fixes https://github.com/GDay/django-q2/pull/21

## v1.4.0 

**Closed issues:**

- Upgrade to 1.3.6 stops the cluster from working [\#565](https://github.com/Koed00/django-q/issues/565)
- Feature request: override retry for individual tasks [\#551](https://github.com/Koed00/django-q/issues/551)

**Merged pull requests:**

- Post execute signal and tests [\#580](https://github.com/Koed00/django-q/pull/580) ([Koed00](https://github.com/Koed00))

## [v1.3.9](https://github.com/koed00/django-q/tree/v1.3.9) (2021-06-10)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.8...v1.3.9)

**Closed issues:**

- Version 1.3.7 rolled back Arrow to old 0.15.6 [\#571](https://github.com/Koed00/django-q/issues/571)
- Migration XYZ dependencies reference nonexistent parent node \('django\_q', '0014\_auto\_20210502\_1221'\) [\#570](https://github.com/Koed00/django-q/issues/570)

**Merged pull requests:**

- Autofield [\#574](https://github.com/Koed00/django-q/pull/574) ([Koed00](https://github.com/Koed00))
- Fix RemovedInDjango41Warning  [\#572](https://github.com/Koed00/django-q/pull/572) ([nurettin](https://github.com/nurettin))

## [v1.3.8](https://github.com/koed00/django-q/tree/v1.3.8) (2021-06-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.7...v1.3.8)

## [v1.3.7](https://github.com/koed00/django-q/tree/v1.3.7) (2021-06-03)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.6...v1.3.7)

**Closed issues:**

- Q configured to use redis but keeps a continuous connection to db [\#559](https://github.com/Koed00/django-q/issues/559)
- \[Error\] select\_for\_update happening when using replica\(read-only\) and default\(write-only\) DB. [\#558](https://github.com/Koed00/django-q/issues/558)

**Merged pull requests:**

- Build improvements [\#569](https://github.com/Koed00/django-q/pull/569) ([Koed00](https://github.com/Koed00))
- Create codeql-analysis.yml [\#564](https://github.com/Koed00/django-q/pull/564) ([Koed00](https://github.com/Koed00))
- Fix docs error [\#563](https://github.com/Koed00/django-q/pull/563) ([aken830806](https://github.com/aken830806))
- Codecov\_fixes [\#562](https://github.com/Koed00/django-q/pull/562) ([Koed00](https://github.com/Koed00))
- Feature/improves multiple databases support [\#561](https://github.com/Koed00/django-q/pull/561) ([abxsantos](https://github.com/abxsantos))

## [v1.3.6](https://github.com/koed00/django-q/tree/v1.3.6) (2021-05-14)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.5...v1.3.6)

**Closed issues:**

- Chain of Task [\#547](https://github.com/Koed00/django-q/issues/547)
- Queued tasks \(OrmQ\) are not always acknowledged [\#545](https://github.com/Koed00/django-q/issues/545)
-  Auto-created primary key used when not defining a primary key type [\#543](https://github.com/Koed00/django-q/issues/543)
- Tasks are "processing" but hooks are not called and cluster don't recgonize they are finished and "processed" [\#540](https://github.com/Koed00/django-q/issues/540)
- Django Q is still a young project. [\#528](https://github.com/Koed00/django-q/issues/528)
- SSL errors after upgrading to qcluster version 1.1.0 [\#422](https://github.com/Koed00/django-q/issues/422)
- \[Enhancement\] Add Systemd sample template [\#420](https://github.com/Koed00/django-q/issues/420)
- Not enough values to unpack \(expected 2, got 1\) [\#314](https://github.com/Koed00/django-q/issues/314)
- Successful tasks grow beyond save\_limit [\#225](https://github.com/Koed00/django-q/issues/225)

**Merged pull requests:**

- Fix for SSL errors in \#422   [\#556](https://github.com/Koed00/django-q/pull/556) ([nittolese](https://github.com/nittolese))
- Allow tasks to be scheduled on a specific cluster [\#555](https://github.com/Koed00/django-q/pull/555) ([midse](https://github.com/midse))
- Fixes \#314 - Convert func to its import path str so that resubmitting failed task works [\#554](https://github.com/Koed00/django-q/pull/554) ([kennyhei](https://github.com/kennyhei))
- Add "qmemory" command [\#553](https://github.com/Koed00/django-q/pull/553) ([kennyhei](https://github.com/kennyhei))
- Fixes \#225 - Successful tasks grow beyond SAVE\_LIMIT [\#552](https://github.com/Koed00/django-q/pull/552) ([kennyhei](https://github.com/kennyhei))
- Fixes deprecated count method [\#549](https://github.com/Koed00/django-q/pull/549) ([Koed00](https://github.com/Koed00))
- Updates testing to python 3.9 [\#548](https://github.com/Koed00/django-q/pull/548) ([Koed00](https://github.com/Koed00))
- Update documentation for new retry time default [\#538](https://github.com/Koed00/django-q/pull/538) ([amo13](https://github.com/amo13))
- Use 'timezone.localtime\(\)' when calculating the next run time [\#520](https://github.com/Koed00/django-q/pull/520) ([wy-z](https://github.com/wy-z))
- added long polling support  [\#506](https://github.com/Koed00/django-q/pull/506) ([Javedgouri](https://github.com/Javedgouri))

## [v1.3.5](https://github.com/koed00/django-q/tree/v1.3.5) (2021-02-26)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.4...v1.3.5)

**Closed issues:**

- Tasks piling up on a slower machine while the fast one has no tasks queued. Help. [\#500](https://github.com/Koed00/django-q/issues/500)
- SQL errors when running tasks and viewing successful/failed tasks [\#496](https://github.com/Koed00/django-q/issues/496)
- Prevent retry in case of failure \(max\_attempts\) [\#495](https://github.com/Koed00/django-q/issues/495)
- How to use with test cases? Scheduled tasks are not being queued when running `python manage.py test`. [\#490](https://github.com/Koed00/django-q/issues/490)
- Question: Running django-q in the background. [\#487](https://github.com/Koed00/django-q/issues/487)

**Merged pull requests:**

- Add a warning  for misconfiguration. [\#509](https://github.com/Koed00/django-q/pull/509) ([icfly2](https://github.com/icfly2))
- Migrate to Github Action CI [\#507](https://github.com/Koed00/django-q/pull/507) ([Koed00](https://github.com/Koed00))
- Add example of http health check [\#504](https://github.com/Koed00/django-q/pull/504) ([pysean3](https://github.com/pysean3))
- Add broker name in Schedule and enhanced Queued Tasks list display admin [\#502](https://github.com/Koed00/django-q/pull/502) ([telmobarros](https://github.com/telmobarros))
- Added german translation [\#499](https://github.com/Koed00/django-q/pull/499) ([jonaswinkler](https://github.com/jonaswinkler))
- Update brokers.rst [\#497](https://github.com/Koed00/django-q/pull/497) ([MaximilianKindshofer](https://github.com/MaximilianKindshofer))

## [v1.3.4](https://github.com/koed00/django-q/tree/v1.3.4) (2020-10-26)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.3...v1.3.4)

**Closed issues:**

- Admin integration is broken when using ORM as a broker with a different database [\#472](https://github.com/Koed00/django-q/issues/472)
- TypeError: can't pickle \_thread.lock objects [\#424](https://github.com/Koed00/django-q/issues/424)

**Merged pull requests:**

- Fix deprecation warning RemovedInDjango40Warning [\#483](https://github.com/Koed00/django-q/pull/483) ([Djailla](https://github.com/Djailla))
- Fix for \#424 [\#482](https://github.com/Koed00/django-q/pull/482) ([ihuk](https://github.com/ihuk))
- \[WIP\]Change Django documentation links and URLs to a supported version \(v1.8 -\> v2.2\) [\#481](https://github.com/Koed00/django-q/pull/481) ([jagu2012](https://github.com/jagu2012))
- Model.\_\_unicode\_\_\(\) has no effect in Python 3.X [\#479](https://github.com/Koed00/django-q/pull/479) ([alx-sdv](https://github.com/alx-sdv))
- try to get SQS queue before creating it [\#478](https://github.com/Koed00/django-q/pull/478) ([fallenhitokiri](https://github.com/fallenhitokiri))
- empty dictionary as configuration value for SQS [\#477](https://github.com/Koed00/django-q/pull/477) ([fallenhitokiri](https://github.com/fallenhitokiri))

## [v1.3.3](https://github.com/koed00/django-q/tree/v1.3.3) (2020-08-16)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.2...v1.3.3)

**Closed issues:**

- Call Django Class based view function with Django-Q's async\_task [\#463](https://github.com/Koed00/django-q/issues/463)
- qcluster timezone [\#459](https://github.com/Koed00/django-q/issues/459)
- Django-q from other django project in script [\#443](https://github.com/Koed00/django-q/issues/443)

**Merged pull requests:**

- Add attempt\_count to limit the number of times a filed task will be re-attempted [\#466](https://github.com/Koed00/django-q/pull/466) ([timomeara](https://github.com/timomeara))
- Updates to Django 3.1 [\#464](https://github.com/Koed00/django-q/pull/464) ([Koed00](https://github.com/Koed00))

## [v1.3.2](https://github.com/koed00/django-q/tree/v1.3.2) (2020-07-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.1...v1.3.2)

**Closed issues:**

- Is it the maintainers' intent to support RabbitMQ in the future? [\#454](https://github.com/Koed00/django-q/issues/454)
- Can worker/cluster resource usage be limited? [\#453](https://github.com/Koed00/django-q/issues/453)

**Merged pull requests:**

- Resource limits [\#457](https://github.com/Koed00/django-q/pull/457) ([Koed00](https://github.com/Koed00))

## [v1.3.1](https://github.com/koed00/django-q/tree/v1.3.1) (2020-07-02)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.3.0...v1.3.1)

**Closed issues:**

- Ability to customize schedule creation [\#451](https://github.com/Koed00/django-q/issues/451)

## [v1.3.0](https://github.com/koed00/django-q/tree/v1.3.0) (2020-07-02)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.2.4...v1.3.0)

**Closed issues:**

- ERROR: django-picklefield 3.0.1 has requirement Django\>=2.2, but you'll have django 1.11.10 which is incompatible. [\#445](https://github.com/Koed00/django-q/issues/445)
- \[Error\] select\_for\_update cannot be used outside of a transaction. [\#434](https://github.com/Koed00/django-q/issues/434)

**Merged pull requests:**

- Support for Cron expressions [\#452](https://github.com/Koed00/django-q/pull/452) ([Koed00](https://github.com/Koed00))
- Updates packages [\#450](https://github.com/Koed00/django-q/pull/450) ([Koed00](https://github.com/Koed00))
- Adds hint, some linting and a release drafter [\#449](https://github.com/Koed00/django-q/pull/449) ([Koed00](https://github.com/Koed00))
- Use 'force\_str' instead of deprecated 'force\_text'  [\#448](https://github.com/Koed00/django-q/pull/448) ([edthrn](https://github.com/edthrn))
- \[cleanup\] Few cleanup commit for linting and migrations [\#447](https://github.com/Koed00/django-q/pull/447) ([Djailla](https://github.com/Djailla))

## [v1.2.4](https://github.com/koed00/django-q/tree/v1.2.4) (2020-06-10)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.2.3...v1.2.4)

**Merged pull requests:**

- Add missing migration [\#446](https://github.com/Koed00/django-q/pull/446) ([Djailla](https://github.com/Djailla))

## [v1.2.3](https://github.com/koed00/django-q/tree/v1.2.3) (2020-05-31)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.2.2...v1.2.3)

## [v1.2.2](https://github.com/koed00/django-q/tree/v1.2.2) (2020-05-31)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.2.1...v1.2.2)

**Closed issues:**

- Scheduled task being executed many times [\#426](https://github.com/Koed00/django-q/issues/426)
- schedule doesn't work  [\#416](https://github.com/Koed00/django-q/issues/416)
- Expose list of workers and their states via API [\#364](https://github.com/Koed00/django-q/issues/364)
- Tasks are not encrypted, only signed [\#300](https://github.com/Koed00/django-q/issues/300)

**Merged pull requests:**

-  Poetry [\#442](https://github.com/Koed00/django-q/pull/442) ([Koed00](https://github.com/Koed00))
- Fix issues when using multiple databases with a database router [\#440](https://github.com/Koed00/django-q/pull/440) ([maerteijn](https://github.com/maerteijn))
- Update documentation to say tasks are signed, not encrypted [\#429](https://github.com/Koed00/django-q/pull/429) ([asedeno](https://github.com/asedeno))
- Fix issue when using USE\_TZ=False with MySQL [\#428](https://github.com/Koed00/django-q/pull/428) ([hhyo](https://github.com/hhyo))
- When sync=True, re-raise exceptions from the worker. [\#417](https://github.com/Koed00/django-q/pull/417) ([rbranche](https://github.com/rbranche))

## [v1.2.1](https://github.com/koed00/django-q/tree/v1.2.1) (2020-02-18)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.2.0...v1.2.1)

**Merged pull requests:**

- Convert to f-strings [\#415](https://github.com/Koed00/django-q/pull/415) ([Koed00](https://github.com/Koed00))

## [v1.2.0](https://github.com/koed00/django-q/tree/v1.2.0) (2020-02-17)

[Full Changelog](https://github.com/koed00/django-q/compare/v.1.1.0...v1.2.0)

**Closed issues:**

- Run task at a specific time [\#407](https://github.com/Koed00/django-q/issues/407)
- Question about Multiple Clusters [\#401](https://github.com/Koed00/django-q/issues/401)

**Merged pull requests:**

- Differentiate between PID and unique cluster ID [\#414](https://github.com/Koed00/django-q/pull/414) ([jmcvetta](https://github.com/jmcvetta))
- Bump django from 3.0.2 to 3.0.3 [\#411](https://github.com/Koed00/django-q/pull/411) ([dependabot[bot]](https://github.com/apps/dependabot))
- Fix startup error in AWS Lambda [\#405](https://github.com/Koed00/django-q/pull/405) ([lordkev](https://github.com/lordkev))
- \[py27\] Remove last traces of py27 [\#392](https://github.com/Koed00/django-q/pull/392) ([Djailla](https://github.com/Djailla))

## [v.1.1.0](https://github.com/koed00/django-q/tree/v.1.1.0) (2020-01-18)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.0.2...v.1.1.0)

**Closed issues:**

- Ability to use a Redis URI [\#402](https://github.com/Koed00/django-q/issues/402)
- worker\_1   | 16:15:08 \[Q\] ERROR malformed node or string: \<\_ast.Name object at 0x7fb952093130\> [\#400](https://github.com/Koed00/django-q/issues/400)
- Latest versions of Arrow will break django-q [\#377](https://github.com/Koed00/django-q/issues/377)
- How to deal with failed tasks? [\#365](https://github.com/Koed00/django-q/issues/365)
- Timeout override is lost when sent to broker [\#332](https://github.com/Koed00/django-q/issues/332)
- "InterfaceError: connection already closed" being raised when a test is run [\#326](https://github.com/Koed00/django-q/issues/326)
- scheduler creating duplicate tasks in multiple cluster environment [\#231](https://github.com/Koed00/django-q/issues/231)

**Merged pull requests:**

- Django 3 support [\#404](https://github.com/Koed00/django-q/pull/404) ([Koed00](https://github.com/Koed00))
- ability to use a Redis connection URI - closes \#402 [\#403](https://github.com/Koed00/django-q/pull/403) ([valentinogagliardi](https://github.com/valentinogagliardi))
- Replacing `ugettext_` functions with `gettext_` for Django 3 [\#399](https://github.com/Koed00/django-q/pull/399) ([theunraveler](https://github.com/theunraveler))
- Bump django from 2.2.5 to 2.2.8 [\#395](https://github.com/Koed00/django-q/pull/395) ([dependabot[bot]](https://github.com/apps/dependabot))
- Preserve database connection when sync=True [\#393](https://github.com/Koed00/django-q/pull/393) ([Urth](https://github.com/Urth))
- Fix scheduler concurrency with multiple clusters [\#347](https://github.com/Koed00/django-q/pull/347) ([maerteijn](https://github.com/maerteijn))
- Fix timeout override [\#333](https://github.com/Koed00/django-q/pull/333) ([tremby](https://github.com/tremby))

## [v1.0.2](https://github.com/koed00/django-q/tree/v1.0.2) (2019-08-10)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.0.1...v1.0.2)

**Closed issues:**

- Is django-q dead? [\#375](https://github.com/Koed00/django-q/issues/375)
- Cluster shuts down immediately after processing tasks [\#367](https://github.com/Koed00/django-q/issues/367)
- Why is django\_q hitting redis so hard? [\#359](https://github.com/Koed00/django-q/issues/359)
- ERROR MySQL backend does not support timezone-aware datetimes when USE\_TZ is False. [\#350](https://github.com/Koed00/django-q/issues/350)
- from django\_q.tasks import async - ImportError: cannot import name 'async' [\#346](https://github.com/Koed00/django-q/issues/346)
- Timeouts given for async\_task do not work if timeout value for cluster is None \(the default\) [\#335](https://github.com/Koed00/django-q/issues/335)
- Import Error running qcluster command Python 3.7 Django 2.1.5 [\#331](https://github.com/Koed00/django-q/issues/331)
- Periodic tasks add only if [\#320](https://github.com/Koed00/django-q/issues/320)
- async\_task not in docs?!? [\#317](https://github.com/Koed00/django-q/issues/317)
- django\_q 1.0 fails in ./manage.py check on python 3.4 django 2.0.8 [\#315](https://github.com/Koed00/django-q/issues/315)
- Long-running tasks are duplicated multiple times in multi-cluster environment when no timeout is set [\#307](https://github.com/Koed00/django-q/issues/307)
- log name used to configure logging in django [\#268](https://github.com/Koed00/django-q/issues/268)
- RFC - Interval for schedules [\#265](https://github.com/Koed00/django-q/issues/265)
- The error traceback  [\#259](https://github.com/Koed00/django-q/issues/259)
- Mention Django Q Email in the docs? [\#215](https://github.com/Koed00/django-q/issues/215)

**Merged pull requests:**

- Remove and re-add task.id field instead of alter [\#363](https://github.com/Koed00/django-q/pull/363) ([wgordon17](https://github.com/wgordon17))
- Fix test section format in readme [\#358](https://github.com/Koed00/django-q/pull/358) ([vkaracic](https://github.com/vkaracic))
- Inline import to prevent circular imports under some toolchain combinations [\#356](https://github.com/Koed00/django-q/pull/356) ([lamby](https://github.com/lamby))
- fix spelling of careful [\#355](https://github.com/Koed00/django-q/pull/355) ([tylerharper](https://github.com/tylerharper))
- Fix issue when using USE\_TZ=False with MySQL [\#353](https://github.com/Koed00/django-q/pull/353) ([maerteijn](https://github.com/maerteijn))
- Document the behaviour of retry value properly [\#340](https://github.com/Koed00/django-q/pull/340) ([janneronkko](https://github.com/janneronkko))
- Fix concurrency issue in timeout timer value processing [\#337](https://github.com/Koed00/django-q/pull/337) ([janneronkko](https://github.com/janneronkko))
- Timeout handling fix and improvements to related tests  [\#336](https://github.com/Koed00/django-q/pull/336) ([janneronkko](https://github.com/janneronkko))
- Document how to run tests on your computer [\#334](https://github.com/Koed00/django-q/pull/334) ([janneronkko](https://github.com/janneronkko))
- Updates django version and packages [\#330](https://github.com/Koed00/django-q/pull/330) ([Koed00](https://github.com/Koed00))
- Modified django\_q imports to support Python 3.4 again in cluster.py. … [\#327](https://github.com/Koed00/django-q/pull/327) ([mattaw](https://github.com/mattaw))

## [v1.0.1](https://github.com/koed00/django-q/tree/v1.0.1) (2018-08-29)

[Full Changelog](https://github.com/koed00/django-q/compare/v1.0.0...v1.0.1)

**Merged pull requests:**

- Add locale directory with fr translation [\#312](https://github.com/Koed00/django-q/pull/312) ([tboulogne](https://github.com/tboulogne))

## [v1.0.0](https://github.com/koed00/django-q/tree/v1.0.0) (2018-08-14)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.9.4...v1.0.0)

**Closed issues:**

- Deleted broken schedules still run [\#308](https://github.com/Koed00/django-q/issues/308)
- Python3.7 not supported [\#304](https://github.com/Koed00/django-q/issues/304)
- Avoid retrying failed tasks [\#238](https://github.com/Koed00/django-q/issues/238)

**Merged pull requests:**

- Python 3.7 [\#310](https://github.com/Koed00/django-q/pull/310) ([Koed00](https://github.com/Koed00))
- Fix a typo I introduced in groups.rst [\#309](https://github.com/Koed00/django-q/pull/309) ([P-EB](https://github.com/P-EB))
- Replaces async occurrences with alternatives [\#306](https://github.com/Koed00/django-q/pull/306) ([P-EB](https://github.com/P-EB))

## [v0.9.4](https://github.com/koed00/django-q/tree/v0.9.4) (2018-03-13)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.9.3...v0.9.4)

## [v0.9.3](https://github.com/koed00/django-q/tree/v0.9.3) (2018-03-13)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.9.2...v0.9.3)

**Closed issues:**

- \[Wishlist\] Please provide a changelog in a text format in your repo. [\#293](https://github.com/Koed00/django-q/issues/293)
- django-q collides with existing app of name `tasks` [\#199](https://github.com/Koed00/django-q/issues/199)

**Merged pull requests:**

- Add option for acknowledging failed tasks \(globally and per-task\) [\#298](https://github.com/Koed00/django-q/pull/298) ([Balletie](https://github.com/Balletie))
- Changing the path location where Django-Q is inserted. [\#297](https://github.com/Koed00/django-q/pull/297) ([Eagllus](https://github.com/Eagllus))

## [v0.9.2](https://github.com/koed00/django-q/tree/v0.9.2) (2018-02-13)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.9.1...v0.9.2)

**Closed issues:**

- \[Debian\] The new release contains a python3-only line. [\#291](https://github.com/Koed00/django-q/issues/291)
- Support Python 3.x Only Since 0.9.0? [\#286](https://github.com/Koed00/django-q/issues/286)
- Error when using error reporters - AttributeError: 'generator' object has no attribute 'load' [\#276](https://github.com/Koed00/django-q/issues/276)
- Question: how to show the running task on the django-admin with redis as broker [\#270](https://github.com/Koed00/django-q/issues/270)
- Overflow on repeats fields [\#255](https://github.com/Koed00/django-q/issues/255)
- apps.py: Attempted relative import with no known parent package [\#249](https://github.com/Koed00/django-q/issues/249)
- Django and Django Q on different server with Redis as broker [\#237](https://github.com/Koed00/django-q/issues/237)
- The `django_q/tests` directory isn't in the tarball [\#226](https://github.com/Koed00/django-q/issues/226)
- django scrapy project can't connect to redis [\#217](https://github.com/Koed00/django-q/issues/217)
- django.core.exceptions.AppRegistryNotReady: Apps aren't loaded yet. [\#216](https://github.com/Koed00/django-q/issues/216)
- Add Sentry support [\#210](https://github.com/Koed00/django-q/issues/210)
- Tasks in the queue are not being processed [\#203](https://github.com/Koed00/django-q/issues/203)
- Result is - [\#176](https://github.com/Koed00/django-q/issues/176)
- ERROR invalid syntax \(\<unknown\>, line 1\) - while passing objects as arguments [\#170](https://github.com/Koed00/django-q/issues/170)
- "InterfaceError: connection already closed" being raised when a test is run [\#167](https://github.com/Koed00/django-q/issues/167)
- AppRegistryNotReady Exception on Django 1.10 Dev [\#164](https://github.com/Koed00/django-q/issues/164)
- Retry possibility? [\#118](https://github.com/Koed00/django-q/issues/118)

**Merged pull requests:**

- Fix python3 only code [\#292](https://github.com/Koed00/django-q/pull/292) ([Eagllus](https://github.com/Eagllus))

## [v0.9.1](https://github.com/koed00/django-q/tree/v0.9.1) (2018-02-02)

[Full Changelog](https://github.com/koed00/django-q/compare/0.9.0...v0.9.1)

**Closed issues:**

- Django 2.0 admin last run urls  [\#289](https://github.com/Koed00/django-q/issues/289)
- The model Schedule is already registered [\#285](https://github.com/Koed00/django-q/issues/285)

**Merged pull requests:**

- Fix urls being escaped by admin [\#290](https://github.com/Koed00/django-q/pull/290) ([Eagllus](https://github.com/Eagllus))
- fixing entry\_points annotation to expose class rather than module [\#287](https://github.com/Koed00/django-q/pull/287) ([danielwelch](https://github.com/danielwelch))
- Allow SQS to use environment variables [\#283](https://github.com/Koed00/django-q/pull/283) ([svdgraaf](https://github.com/svdgraaf))

## [0.9.0](https://github.com/koed00/django-q/tree/0.9.0) (2018-01-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.9.0...0.9.0)

## [v0.9.0](https://github.com/koed00/django-q/tree/v0.9.0) (2018-01-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.8.1...v0.9.0)

**Closed issues:**

- Django-q calls task twice or more [\#183](https://github.com/Koed00/django-q/issues/183)

**Merged pull requests:**

- Django 2 compatiblity [\#279](https://github.com/Koed00/django-q/pull/279) ([Eagllus](https://github.com/Eagllus))
- fix usage of iter\_entry\_points [\#278](https://github.com/Koed00/django-q/pull/278) ([danielwelch](https://github.com/danielwelch))
- Updates Travis to test for Django 2 and the LTS versions [\#274](https://github.com/Koed00/django-q/pull/274) ([Koed00](https://github.com/Koed00))
- Django 2.0 compatibility [\#269](https://github.com/Koed00/django-q/pull/269) ([achidlow](https://github.com/achidlow))

## [v0.8.1](https://github.com/koed00/django-q/tree/v0.8.1) (2017-10-12)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.8.0...v0.8.1)

**Closed issues:**

- Django Q tasks are not executed with ./manage.py test [\#266](https://github.com/Koed00/django-q/issues/266)
- Unable to delete scheduled task item that was created in the admin. [\#258](https://github.com/Koed00/django-q/issues/258)
- \<mistake\> [\#257](https://github.com/Koed00/django-q/issues/257)
- Failed tasks and Chain [\#254](https://github.com/Koed00/django-q/issues/254)
- async and chains returns different task id ! [\#244](https://github.com/Koed00/django-q/issues/244)
- Python3. Async hook doesn't seem to work [\#240](https://github.com/Koed00/django-q/issues/240)
- Workers stall and do nothing [\#239](https://github.com/Koed00/django-q/issues/239)
- How is logging handled [\#209](https://github.com/Koed00/django-q/issues/209)
- ask close\_old\_connections use! [\#198](https://github.com/Koed00/django-q/issues/198)

**Merged pull requests:**

- Updates botocore, certifi, chardet, docutils, idna and psutil [\#267](https://github.com/Koed00/django-q/pull/267) ([Koed00](https://github.com/Koed00))
- Replaces some relative imports [\#264](https://github.com/Koed00/django-q/pull/264) ([Koed00](https://github.com/Koed00))
- Updates packages and Django version [\#263](https://github.com/Koed00/django-q/pull/263) ([Koed00](https://github.com/Koed00))
- Use 32 bits integer for repeat field to avoid overflow with frequent scheduled tasks [\#262](https://github.com/Koed00/django-q/pull/262) ([gchardon-hiventy](https://github.com/gchardon-hiventy))
- Error reporter [\#261](https://github.com/Koed00/django-q/pull/261) ([danielwelch](https://github.com/danielwelch))
- Remove dependency `future` [\#247](https://github.com/Koed00/django-q/pull/247) ([benjaoming](https://github.com/benjaoming))

## [v0.8.0](https://github.com/koed00/django-q/tree/v0.8.0) (2017-04-05)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.18...v0.8.0)

**Closed issues:**

- How do you actually initiate periodic scheduled tasks in production [\#221](https://github.com/Koed00/django-q/issues/221)
- Enhancement: add signals [\#219](https://github.com/Koed00/django-q/issues/219)
- very slow performance with global sync: True setting vs. async\(sync=True\) [\#214](https://github.com/Koed00/django-q/issues/214)
- daemonic processes are not allowed to have children [\#211](https://github.com/Koed00/django-q/issues/211)
- send\_mail problem [\#202](https://github.com/Koed00/django-q/issues/202)
- Starting qcluster crashes python in OSX Sierra [\#201](https://github.com/Koed00/django-q/issues/201)
- How can I run django-q qcluster with supervisor process manager [\#196](https://github.com/Koed00/django-q/issues/196)
- Can't get attribute 'simple\_class\_factory' on module 'django.db.models.base' [\#191](https://github.com/Koed00/django-q/issues/191)
- \[Q\] ERROR reincarnated pusher Process-1:4439 after sudden death [\#188](https://github.com/Koed00/django-q/issues/188)
- Can not pass async\(\) non-core functions [\#178](https://github.com/Koed00/django-q/issues/178)

**Merged pull requests:**

- Update to Django 1.11 & Python 3.6 [\#230](https://github.com/Koed00/django-q/pull/230) ([Koed00](https://github.com/Koed00))
- Add django 1.11 support [\#228](https://github.com/Koed00/django-q/pull/228) ([bulv1ne](https://github.com/bulv1ne))
- Update tasks.rst [\#222](https://github.com/Koed00/django-q/pull/222) ([ghost](https://github.com/ghost))
- Add signals [\#220](https://github.com/Koed00/django-q/pull/220) ([abompard](https://github.com/abompard))
- fix a race condition in orm broker [\#213](https://github.com/Koed00/django-q/pull/213) ([yannpom](https://github.com/yannpom))
- Option to undaemonize workers and allows them to spawn child processes [\#212](https://github.com/Koed00/django-q/pull/212) ([yannpom](https://github.com/yannpom))
- Replace global Conf mangling with monkeypatch [\#208](https://github.com/Koed00/django-q/pull/208) ([Urth](https://github.com/Urth))
- Explaining how to handle tasks async with qcluster [\#204](https://github.com/Koed00/django-q/pull/204) ([Eagllus](https://github.com/Eagllus))
- supervisor example in Cluster documentation fix \#196 [\#197](https://github.com/Koed00/django-q/pull/197) ([GabLeRoux](https://github.com/GabLeRoux))
- Update brokers.rst [\#187](https://github.com/Koed00/django-q/pull/187) ([pyprism](https://github.com/pyprism))
- Package update 21 7 [\#184](https://github.com/Koed00/django-q/pull/184) ([Koed00](https://github.com/Koed00))
- Guard loop sleep made configurable [\#182](https://github.com/Koed00/django-q/pull/182) ([bob-r](https://github.com/bob-r))
- Add option to qinfo to print task IDs [\#173](https://github.com/Koed00/django-q/pull/173) ([Aninstance](https://github.com/Aninstance))
- Log id returned by broker [\#148](https://github.com/Koed00/django-q/pull/148) ([k4ml](https://github.com/k4ml))

## [v0.7.18](https://github.com/koed00/django-q/tree/v0.7.18) (2016-06-07)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.17...v0.7.18)

**Closed issues:**

- ValueError\('need more than 1 value to unpack',\) [\#171](https://github.com/Koed00/django-q/issues/171)
- Successful tasks are not being saved to the database when 'save\_limit' config setting is 0 [\#157](https://github.com/Koed00/django-q/issues/157)

**Merged pull requests:**

- Updates dependencies [\#175](https://github.com/Koed00/django-q/pull/175) ([Koed00](https://github.com/Koed00))
- Updates Django and some packages [\#169](https://github.com/Koed00/django-q/pull/169) ([Koed00](https://github.com/Koed00))

## [v0.7.17](https://github.com/koed00/django-q/tree/v0.7.17) (2016-04-24)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.16...v0.7.17)

**Closed issues:**

- Typo in parameter passed to broker in get\_broker [\#158](https://github.com/Koed00/django-q/issues/158)
- Circus stop only stops first process [\#155](https://github.com/Koed00/django-q/issues/155)
- Allow task custom name [\#146](https://github.com/Koed00/django-q/issues/146)
- Worker recycle causes: "ERROR connection already closed" [\#144](https://github.com/Koed00/django-q/issues/144)

**Merged pull requests:**

- Updates packages for testing [\#166](https://github.com/Koed00/django-q/pull/166) ([Koed00](https://github.com/Koed00))
- allow scheduler to schedule all pending tasks [\#165](https://github.com/Koed00/django-q/pull/165) ([thatmattbone](https://github.com/thatmattbone))
- Updates docs and tests for new Django versions [\#163](https://github.com/Koed00/django-q/pull/163) ([Koed00](https://github.com/Koed00))
- Fixes typo in custom broker handler [\#159](https://github.com/Koed00/django-q/pull/159) ([Koed00](https://github.com/Koed00))

## [v0.7.16](https://github.com/koed00/django-q/tree/v0.7.16) (2016-03-07)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.15...v0.7.16)

**Fixed bugs:**

- "connection already closed" while testing [\#127](https://github.com/Koed00/django-q/issues/127)
- Async argument 'timeout' fails if broker timeout is set to None [\#125](https://github.com/Koed00/django-q/issues/125)

**Closed issues:**

- Scheduled task name behaviour inconsistent [\#150](https://github.com/Koed00/django-q/issues/150)
- SystemError: Parent module '' not loaded, cannot perform relative import [\#142](https://github.com/Koed00/django-q/issues/142)
- OrmQ broker MySQL connection errors on ORM.delete\(task\_id\) [\#124](https://github.com/Koed00/django-q/issues/124)
- Task stays in queue when executing a requests.post [\#97](https://github.com/Koed00/django-q/issues/97)

**Merged pull requests:**

- Updates Django to 1.9.4 and 1.8.11 [\#153](https://github.com/Koed00/django-q/pull/153) ([Koed00](https://github.com/Koed00))
- Fixes for several issues [\#152](https://github.com/Koed00/django-q/pull/152) ([Koed00](https://github.com/Koed00))
- Updates to Django 1.8.9 and 1.9.2 [\#143](https://github.com/Koed00/django-q/pull/143) ([Koed00](https://github.com/Koed00))

## [v0.7.15](https://github.com/koed00/django-q/tree/v0.7.15) (2016-01-27)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.14...v0.7.15)

**Closed issues:**

- Make orm polling interval configurable [\#139](https://github.com/Koed00/django-q/issues/139)

**Merged pull requests:**

- Adds custom broker setting [\#141](https://github.com/Koed00/django-q/pull/141) ([Koed00](https://github.com/Koed00))
- Adds poll option for database brokers [\#140](https://github.com/Koed00/django-q/pull/140) ([Koed00](https://github.com/Koed00))

## [v0.7.14](https://github.com/koed00/django-q/tree/v0.7.14) (2016-01-24)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.13...v0.7.14)

**Closed issues:**

- app file structure [\#100](https://github.com/Koed00/django-q/issues/100)

**Merged pull requests:**

- Adds task result update [\#138](https://github.com/Koed00/django-q/pull/138) ([Koed00](https://github.com/Koed00))
- Save task now creates or updates [\#136](https://github.com/Koed00/django-q/pull/136) ([Koed00](https://github.com/Koed00))
- Fixes acknowledgement bug for failed tasks [\#135](https://github.com/Koed00/django-q/pull/135) ([Koed00](https://github.com/Koed00))
- Removes duplicate test [\#134](https://github.com/Koed00/django-q/pull/134) ([Koed00](https://github.com/Koed00))

## [v0.7.13](https://github.com/koed00/django-q/tree/v0.7.13) (2016-01-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.12...v0.7.13)

## [v0.7.12](https://github.com/koed00/django-q/tree/v0.7.12) (2016-01-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.11...v0.7.12)

**Closed issues:**

- Bug? Hourly schedule\_type runs in reverse [\#128](https://github.com/Koed00/django-q/issues/128)
- scheduling repeating tasks [\#121](https://github.com/Koed00/django-q/issues/121)
- documentation or design issue? [\#114](https://github.com/Koed00/django-q/issues/114)
- Catch\_up States [\#110](https://github.com/Koed00/django-q/issues/110)
- foo.bar.tasks.my\_task fails with "No module named bar.tasks" when running in AWS / Elastic Beanstalk [\#105](https://github.com/Koed00/django-q/issues/105)
- Q Cluster auto-launch? [\#102](https://github.com/Koed00/django-q/issues/102)

**Merged pull requests:**

- v0.7.12 [\#132](https://github.com/Koed00/django-q/pull/132) ([Koed00](https://github.com/Koed00))
- Adds Rollbar support for exceptions [\#131](https://github.com/Koed00/django-q/pull/131) ([Koed00](https://github.com/Koed00))
- Updates packages and Django for testing [\#130](https://github.com/Koed00/django-q/pull/130) ([Koed00](https://github.com/Koed00))
- Fix for unusable ORM Broker connections [\#126](https://github.com/Koed00/django-q/pull/126) ([kdmukai](https://github.com/kdmukai))
- Adds a check for duplicate schedule names. [\#123](https://github.com/Koed00/django-q/pull/123) ([Koed00](https://github.com/Koed00))
- fixed typo [\#117](https://github.com/Koed00/django-q/pull/117) ([Eagllus](https://github.com/Eagllus))
- Update example to use string for the schedule\_type [\#115](https://github.com/Koed00/django-q/pull/115) ([Eagllus](https://github.com/Eagllus))
- Updates Blessed [\#113](https://github.com/Koed00/django-q/pull/113) ([Koed00](https://github.com/Koed00))
- docs: rephrased the missing schedule description [\#112](https://github.com/Koed00/django-q/pull/112) ([Koed00](https://github.com/Koed00))
- Updates botocore for testing [\#111](https://github.com/Koed00/django-q/pull/111) ([Koed00](https://github.com/Koed00))
- Updates Django [\#109](https://github.com/Koed00/django-q/pull/109) ([Koed00](https://github.com/Koed00))
- Updates botocore for testing [\#108](https://github.com/Koed00/django-q/pull/108) ([Koed00](https://github.com/Koed00))

## [v0.7.11](https://github.com/koed00/django-q/tree/v0.7.11) (2015-10-28)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.10...v0.7.11)

**Closed issues:**

- fetch\(\) only works for the first task, returning None for subsequent tasks IDs [\#99](https://github.com/Koed00/django-q/issues/99)

**Merged pull requests:**

- docs:  added Async class [\#104](https://github.com/Koed00/django-q/pull/104) ([Koed00](https://github.com/Koed00))
- adds `Async` class [\#103](https://github.com/Koed00/django-q/pull/103) ([Koed00](https://github.com/Koed00))
- Adds timeout to group key cache object [\#98](https://github.com/Koed00/django-q/pull/98) ([Koed00](https://github.com/Koed00))

## [v0.7.10](https://github.com/koed00/django-q/tree/v0.7.10) (2015-10-19)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.9...v0.7.10)

**Merged pull requests:**

- Adds task chains [\#96](https://github.com/Koed00/django-q/pull/96) ([Koed00](https://github.com/Koed00))
- Updates botocore for testing [\#95](https://github.com/Koed00/django-q/pull/95) ([Koed00](https://github.com/Koed00))
- Updates Requests and Blessed requirements for testing [\#94](https://github.com/Koed00/django-q/pull/94) ([Koed00](https://github.com/Koed00))
- Updates Arrow and Blessed for testing [\#93](https://github.com/Koed00/django-q/pull/93) ([Koed00](https://github.com/Koed00))
- Updates botocore for testing [\#92](https://github.com/Koed00/django-q/pull/92) ([Koed00](https://github.com/Koed00))

## [v0.7.9](https://github.com/koed00/django-q/tree/v0.7.9) (2015-10-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.8...v0.7.9)

**Merged pull requests:**

- Updated botocore for testing [\#91](https://github.com/Koed00/django-q/pull/91) ([Koed00](https://github.com/Koed00))
- adds version info to qinfo [\#90](https://github.com/Koed00/django-q/pull/90) ([Koed00](https://github.com/Koed00))
- Adds version and broker info to qinfo [\#89](https://github.com/Koed00/django-q/pull/89) ([Koed00](https://github.com/Koed00))
- Updates botocore, requests and six for testing [\#88](https://github.com/Koed00/django-q/pull/88) ([Koed00](https://github.com/Koed00))
- adds `cached` option to `async_iter` [\#87](https://github.com/Koed00/django-q/pull/87) ([Koed00](https://github.com/Koed00))
- moves hook signal in separate module [\#86](https://github.com/Koed00/django-q/pull/86) ([Koed00](https://github.com/Koed00))
- Updates psutil to 3.2.2 [\#85](https://github.com/Koed00/django-q/pull/85) ([Koed00](https://github.com/Koed00))

## [v0.7.8](https://github.com/koed00/django-q/tree/v0.7.8) (2015-10-04)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.7...v0.7.8)

**Merged pull requests:**

- Adds cached result backend [\#84](https://github.com/Koed00/django-q/pull/84) ([Koed00](https://github.com/Koed00))
- Update tests for Django 1.8.5 [\#83](https://github.com/Koed00/django-q/pull/83) ([Koed00](https://github.com/Koed00))
- updates botocore to 1.2.6 for testing [\#81](https://github.com/Koed00/django-q/pull/81) ([Koed00](https://github.com/Koed00))

## [v0.7.7](https://github.com/koed00/django-q/tree/v0.7.7) (2015-09-29)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.6...v0.7.7)

## [v0.7.6](https://github.com/koed00/django-q/tree/v0.7.6) (2015-09-29)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.5...v0.7.6)

**Closed issues:**

- Cluster dies when started with Postgres [\#79](https://github.com/Koed00/django-q/issues/79)

**Merged pull requests:**

- \#79  close django db connection before fork [\#80](https://github.com/Koed00/django-q/pull/80) ([Koed00](https://github.com/Koed00))

## [v0.7.5](https://github.com/koed00/django-q/tree/v0.7.5) (2015-09-28)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.4...v0.7.5)

**Closed issues:**

- Getting "MySQL server has gone away" on new tasks after idling [\#76](https://github.com/Koed00/django-q/issues/76)

**Merged pull requests:**

- docs: mention Django 1.9a1 support [\#78](https://github.com/Koed00/django-q/pull/78) ([Koed00](https://github.com/Koed00))
- Adds stale db connection check before every transaction [\#77](https://github.com/Koed00/django-q/pull/77) ([Koed00](https://github.com/Koed00))

## [v0.7.4](https://github.com/koed00/django-q/tree/v0.7.4) (2015-09-26)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.3...v0.7.4)

**Merged pull requests:**

- Adds MongoDB broker [\#75](https://github.com/Koed00/django-q/pull/75) ([Koed00](https://github.com/Koed00))
- Removes root imports [\#74](https://github.com/Koed00/django-q/pull/74) ([Koed00](https://github.com/Koed00))
- Removes pycharm stdin bug workaround [\#73](https://github.com/Koed00/django-q/pull/73) ([Koed00](https://github.com/Koed00))
- adds compatibility section to docs [\#72](https://github.com/Koed00/django-q/pull/72) ([Koed00](https://github.com/Koed00))
- Only show lock count when available and greater than zero [\#71](https://github.com/Koed00/django-q/pull/71) ([Koed00](https://github.com/Koed00))
- Python 3.5 compatibility [\#70](https://github.com/Koed00/django-q/pull/70) ([Koed00](https://github.com/Koed00))
- docs: Replaced redis pooling with broker pooling example. [\#69](https://github.com/Koed00/django-q/pull/69) ([Koed00](https://github.com/Koed00))

## [v0.7.3](https://github.com/koed00/django-q/tree/v0.7.3) (2015-09-18)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.2...v0.7.3)

**Merged pull requests:**

- Adds a wait option for results. [\#68](https://github.com/Koed00/django-q/pull/68) ([Koed00](https://github.com/Koed00))

## [v0.7.2](https://github.com/koed00/django-q/tree/v0.7.2) (2015-09-17)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.1...v0.7.2)

**Merged pull requests:**

- orm: Improves locking behavior [\#67](https://github.com/Koed00/django-q/pull/67) ([Koed00](https://github.com/Koed00))
- tests orm queue admin overrides [\#66](https://github.com/Koed00/django-q/pull/66) ([Koed00](https://github.com/Koed00))
- Adds remote orm admin view [\#65](https://github.com/Koed00/django-q/pull/65) ([Koed00](https://github.com/Koed00))

## [v0.7.1](https://github.com/koed00/django-q/tree/v0.7.1) (2015-09-16)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.7.0...v0.7.1)

**Merged pull requests:**

- Adds configuration output and other enhancements [\#64](https://github.com/Koed00/django-q/pull/64) ([Koed00](https://github.com/Koed00))

## [v0.7.0](https://github.com/koed00/django-q/tree/v0.7.0) (2015-09-14)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.6.4...v0.7.0)

**Merged pull requests:**

- Adds Django ORM broker [\#63](https://github.com/Koed00/django-q/pull/63) ([Koed00](https://github.com/Koed00))
- Updated wcwidth [\#62](https://github.com/Koed00/django-q/pull/62) ([Koed00](https://github.com/Koed00))
- Adds Fastack option to Disque broker [\#61](https://github.com/Koed00/django-q/pull/61) ([Koed00](https://github.com/Koed00))
- Updates test dependencies [\#60](https://github.com/Koed00/django-q/pull/60) ([Koed00](https://github.com/Koed00))

## [v0.6.4](https://github.com/koed00/django-q/tree/v0.6.4) (2015-09-10)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.6.3...v0.6.4)

**Closed issues:**

- `qcluster` command doesn't handle interrupts.  [\#56](https://github.com/Koed00/django-q/issues/56)

**Merged pull requests:**

- Adds Amazon SQS broker [\#58](https://github.com/Koed00/django-q/pull/58) ([Koed00](https://github.com/Koed00))
- \#56 cpu\_affinity not supported on some platforms [\#57](https://github.com/Koed00/django-q/pull/57) ([Koed00](https://github.com/Koed00))
- docs: `cache` option [\#55](https://github.com/Koed00/django-q/pull/55) ([Koed00](https://github.com/Koed00))

## [v0.6.3](https://github.com/koed00/django-q/tree/v0.6.3) (2015-09-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.6.2...v0.6.3)

**Merged pull requests:**

- Adds IronMQ broker [\#54](https://github.com/Koed00/django-q/pull/54) ([Koed00](https://github.com/Koed00))

## [v0.6.2](https://github.com/koed00/django-q/tree/v0.6.2) (2015-09-07)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.6.1...v0.6.2)

**Merged pull requests:**

- Fixes backward compatibility problems with django-picklefield [\#53](https://github.com/Koed00/django-q/pull/53) ([Koed00](https://github.com/Koed00))

## [v0.6.1](https://github.com/koed00/django-q/tree/v0.6.1) (2015-09-07)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.6.0...v0.6.1)

## [v0.6.0](https://github.com/koed00/django-q/tree/v0.6.0) (2015-09-06)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.5.3...v0.6.0)

**Merged pull requests:**

- Adds pluggable brokers [\#52](https://github.com/Koed00/django-q/pull/52) ([Koed00](https://github.com/Koed00))
- \#50 adds psutil as alternative os.getppid provider [\#51](https://github.com/Koed00/django-q/pull/51) ([Koed00](https://github.com/Koed00))

## [v0.5.3](https://github.com/koed00/django-q/tree/v0.5.3) (2015-08-19)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.5.2...v0.5.3)

**Merged pull requests:**

- v0.5.3 [\#49](https://github.com/Koed00/django-q/pull/49) ([Koed00](https://github.com/Koed00))
- adds `catch_up` configuration option [\#48](https://github.com/Koed00/django-q/pull/48) ([Koed00](https://github.com/Koed00))
- consolidates redis ping [\#47](https://github.com/Koed00/django-q/pull/47) ([Koed00](https://github.com/Koed00))

## [v0.5.2](https://github.com/koed00/django-q/tree/v0.5.2) (2015-08-13)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.5.1...v0.5.2)

**Merged pull requests:**

- Adds global `sync` configuration option [\#46](https://github.com/Koed00/django-q/pull/46) ([Koed00](https://github.com/Koed00))

## [v0.5.1](https://github.com/koed00/django-q/tree/v0.5.1) (2015-08-12)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.5.0...v0.5.1)

**Merged pull requests:**

- Adds `qinfo` management command [\#45](https://github.com/Koed00/django-q/pull/45) ([Koed00](https://github.com/Koed00))

## [v0.5.0](https://github.com/koed00/django-q/tree/v0.5.0) (2015-08-06)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.6...v0.5.0)

**Closed issues:**

- Too many workers [\#43](https://github.com/Koed00/django-q/issues/43)

**Merged pull requests:**

- Adds a n-minutes option to the scheduler [\#44](https://github.com/Koed00/django-q/pull/44) ([Koed00](https://github.com/Koed00))

## [v0.4.6](https://github.com/koed00/django-q/tree/v0.4.6) (2015-08-04)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.5...v0.4.6)

**Closed issues:**

- sem\_getvalue not implemented on OSX [\#40](https://github.com/Koed00/django-q/issues/40)

**Merged pull requests:**

- Replaces qsize == 0 with empty\(\) [\#42](https://github.com/Koed00/django-q/pull/42) ([Koed00](https://github.com/Koed00))
- Workaround for osx implementation [\#41](https://github.com/Koed00/django-q/pull/41) ([Koed00](https://github.com/Koed00))

## [v0.4.5](https://github.com/koed00/django-q/tree/v0.4.5) (2015-08-01)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.4...v0.4.5)

**Closed issues:**

- Getting 'can't pickle lock objects' using async\(\) [\#38](https://github.com/Koed00/django-q/issues/38)

**Merged pull requests:**

- Sets pickle protocol to highest [\#39](https://github.com/Koed00/django-q/pull/39) ([Koed00](https://github.com/Koed00))
- fixes save\_limit +1 [\#37](https://github.com/Koed00/django-q/pull/37) ([Koed00](https://github.com/Koed00))
- Moves unpacking task from Worker to Pusher [\#36](https://github.com/Koed00/django-q/pull/36) ([Koed00](https://github.com/Koed00))

## [v0.4.4](https://github.com/koed00/django-q/tree/v0.4.4) (2015-07-27)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.3...v0.4.4)

**Merged pull requests:**

- closes old db connections on monitor and worker spawn [\#35](https://github.com/Koed00/django-q/pull/35) ([Koed00](https://github.com/Koed00))
- Updated to future 0.15.0 [\#34](https://github.com/Koed00/django-q/pull/34) ([Koed00](https://github.com/Koed00))
- Group filter and queue limit indicator [\#33](https://github.com/Koed00/django-q/pull/33) ([Koed00](https://github.com/Koed00))

## [v0.4.3](https://github.com/koed00/django-q/tree/v0.4.3) (2015-07-24)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.2...v0.4.3)

**Merged pull requests:**

- Adds queue limit and encryption salt [\#32](https://github.com/Koed00/django-q/pull/32) ([Koed00](https://github.com/Koed00))
- adds Haystack example [\#31](https://github.com/Koed00/django-q/pull/31) ([Koed00](https://github.com/Koed00))

## [v0.4.2](https://github.com/koed00/django-q/tree/v0.4.2) (2015-07-22)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.1...v0.4.2)

**Closed issues:**

- Timeout doesn't work [\#28](https://github.com/Koed00/django-q/issues/28)

**Merged pull requests:**

- Minor linting and fixes [\#30](https://github.com/Koed00/django-q/pull/30) ([Koed00](https://github.com/Koed00))
- timeout as float [\#29](https://github.com/Koed00/django-q/pull/29) ([Koed00](https://github.com/Koed00))

## [v0.4.1](https://github.com/koed00/django-q/tree/v0.4.1) (2015-07-21)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.4.0...v0.4.1)

**Merged pull requests:**

- Adds `save` override options for tasks [\#27](https://github.com/Koed00/django-q/pull/27) ([Koed00](https://github.com/Koed00))
- Expanding coverage [\#26](https://github.com/Koed00/django-q/pull/26) ([Koed00](https://github.com/Koed00))

## [v0.4.0](https://github.com/koed00/django-q/tree/v0.4.0) (2015-07-19)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.5...v0.4.0)

**Merged pull requests:**

- Added a group example [\#25](https://github.com/Koed00/django-q/pull/25) ([Koed00](https://github.com/Koed00))
- Adds failure filtering to group functions [\#24](https://github.com/Koed00/django-q/pull/24) ([Koed00](https://github.com/Koed00))
- Adds count\_group\(\) and delete\_group\(\) [\#23](https://github.com/Koed00/django-q/pull/23) ([Koed00](https://github.com/Koed00))
- decoding values\_list on a picklefield is faster [\#22](https://github.com/Koed00/django-q/pull/22) ([Koed00](https://github.com/Koed00))
- Adds task groups [\#21](https://github.com/Koed00/django-q/pull/21) ([Koed00](https://github.com/Koed00))

## [v0.3.5](https://github.com/koed00/django-q/tree/v0.3.5) (2015-07-17)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.6...v0.3.5)

## [v0.3.6](https://github.com/koed00/django-q/tree/v0.3.6) (2015-07-17)

[Full Changelog](https://github.com/koed00/django-q/compare/0.3.5...v0.3.6)

**Merged pull requests:**

- Tests now run with logging level debug [\#20](https://github.com/Koed00/django-q/pull/20) ([Koed00](https://github.com/Koed00))
- docs: small edits [\#19](https://github.com/Koed00/django-q/pull/19) ([Koed00](https://github.com/Koed00))
- Adds a `timeout` override per task [\#18](https://github.com/Koed00/django-q/pull/18) ([Koed00](https://github.com/Koed00))
- Adds management commands to the tests [\#17](https://github.com/Koed00/django-q/pull/17) ([Koed00](https://github.com/Koed00))
- Docs: Added a report example [\#16](https://github.com/Koed00/django-q/pull/16) ([Koed00](https://github.com/Koed00))

## [0.3.5](https://github.com/koed00/django-q/tree/0.3.5) (2015-07-15)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.4...0.3.5)

**Merged pull requests:**

- Adds cpu affinity to workers [\#15](https://github.com/Koed00/django-q/pull/15) ([Koed00](https://github.com/Koed00))
- Clean up redis key after test [\#14](https://github.com/Koed00/django-q/pull/14) ([Koed00](https://github.com/Koed00))
- Adding sphinx build to Travis [\#13](https://github.com/Koed00/django-q/pull/13) ([Koed00](https://github.com/Koed00))
- Adding examples to the docs [\#12](https://github.com/Koed00/django-q/pull/12) ([Koed00](https://github.com/Koed00))

## [v0.3.4](https://github.com/koed00/django-q/tree/v0.3.4) (2015-07-12)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.3...v0.3.4)

**Merged pull requests:**

- Testing with Arrow 0.6.0 now [\#11](https://github.com/Koed00/django-q/pull/11) ([Koed00](https://github.com/Koed00))
- Schedules of type ONCE will selfdestruct with negative repeats [\#10](https://github.com/Koed00/django-q/pull/10) ([Koed00](https://github.com/Koed00))

## [v0.3.3](https://github.com/koed00/django-q/tree/v0.3.3) (2015-07-10)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.2...v0.3.3)

**Closed issues:**

- Documentation for mocking in case of testing [\#7](https://github.com/Koed00/django-q/issues/7)

**Merged pull requests:**

- Fixes save pruning bug [\#9](https://github.com/Koed00/django-q/pull/9) ([Koed00](https://github.com/Koed00))

## [v0.3.2](https://github.com/koed00/django-q/tree/v0.3.2) (2015-07-09)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.1...v0.3.2)

**Closed issues:**

- No module named builtins [\#4](https://github.com/Koed00/django-q/issues/4)

**Merged pull requests:**

- Updated docs [\#6](https://github.com/Koed00/django-q/pull/6) ([Koed00](https://github.com/Koed00))
- Added 'future' to setup.py dependencies [\#5](https://github.com/Koed00/django-q/pull/5) ([nickpolet](https://github.com/nickpolet))

## [v0.3.1](https://github.com/koed00/django-q/tree/v0.3.1) (2015-07-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.3.0...v0.3.1)

## [v0.3.0](https://github.com/koed00/django-q/tree/v0.3.0) (2015-07-08)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.2.2...v0.3.0)

**Merged pull requests:**

- Switched to uuid4 instead of luid [\#3](https://github.com/Koed00/django-q/pull/3) ([Koed00](https://github.com/Koed00))

## [v0.2.2](https://github.com/koed00/django-q/tree/v0.2.2) (2015-07-07)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.2.1.1...v0.2.2)

**Merged pull requests:**

- Stabilizing stop procedures [\#2](https://github.com/Koed00/django-q/pull/2) ([Koed00](https://github.com/Koed00))

## [v0.2.1.1](https://github.com/koed00/django-q/tree/v0.2.1.1) (2015-07-06)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.2.1...v0.2.1.1)

## [v0.2.1](https://github.com/koed00/django-q/tree/v0.2.1) (2015-07-06)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.2.0...v0.2.1)

## [v0.2.0](https://github.com/koed00/django-q/tree/v0.2.0) (2015-07-04)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.1.4.1...v0.2.0)

## [v0.1.4.1](https://github.com/koed00/django-q/tree/v0.1.4.1) (2015-07-02)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.1.4...v0.1.4.1)

## [v0.1.4](https://github.com/koed00/django-q/tree/v0.1.4) (2015-07-01)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.1.3...v0.1.4)

## [v0.1.3](https://github.com/koed00/django-q/tree/v0.1.3) (2015-06-30)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.1.2...v0.1.3)

## [v0.1.2](https://github.com/koed00/django-q/tree/v0.1.2) (2015-06-30)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.1.1...v0.1.2)

## [v0.1.1](https://github.com/koed00/django-q/tree/v0.1.1) (2015-06-28)

[Full Changelog](https://github.com/koed00/django-q/compare/v0.1.0...v0.1.1)

## [v0.1.0](https://github.com/koed00/django-q/tree/v0.1.0) (2015-06-28)

[Full Changelog](https://github.com/koed00/django-q/compare/c74f931930f9124205c1a4d9ba51700909d43b88...v0.1.0)



\* *This Changelog was automatically generated by [github_changelog_generator](https://github.com/github-changelog-generator/github-changelog-generator)*
