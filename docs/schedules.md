# Schedules

## Schedule

Schedules are regular Django models.
You can manage them through the [admin page](admin.md#admin_page) or directly from your code with the [`schedule`](#schedule) function or the [`Schedule`](#schedule-model) model:

```python
# Use the schedule wrapper
from django_q.tasks import schedule

schedule('math.copysign',
         2, -2,
         hook='hooks.print_result',
         schedule_type='D')

# Or create the object directly
from django_q.models import Schedule

Schedule.objects.create(func='math.copysign',
                        hook='hooks.print_result',
                        args='2,-2',
                        schedule_type=Schedule.DAILY
                        )

# In case you want to use q_options
# Specify the broker by using the property broker_name in q_options
schedule('math.sqrt',
         9,
         hook='hooks.print_result',
         q_options={'timeout': 30, 'broker_name': 'broker_1'},
         schedule_type=Schedule.HOURLY)

# Run a schedule every 5 minutes, starting at 6 today
# for 2 hours
from datetime import datetime

schedule('math.hypot',
         3, 4,
         schedule_type=Schedule.MINUTES,
         minutes=5,
         repeats=24,
         next_run=datetime.utcnow().replace(hour=18, minute=0))

# Use a cron expression
schedule('math.hypot',
         3, 4,
         schedule_type=Schedule.CRON,
         cron = '0 22 * * 1-5')


# Restrain a schedule to a specific cluster
schedule('math.hypot',
         3, 4,
         schedule_type=Schedule.DAILY,
         cluster='my_cluster')
```

## Missed schedules

If your cluster has not run for a while, the default behavior for the scheduler is to play catch up with the schedules and keep executing them until they are up to date.
In practical terms this means the scheduler will execute tasks in the past, reschedule them in the past and immediately execute them again until the schedule is set in the future.
This default behavior is intended to facilitate schedules that poll or gather statistics, but might not be suitable to your particular situation.
You can change this by setting the [catch_up](configure.md#catch_up) configuration setting to `False`.
The scheduler will then skip execution of scheduled events in the past.
Instead those tasks will run once when the cluster starts again and the scheduler will find the next available slot in the future according to original schedule parameters.

!!! note "Cron schedules do not catch up"
    A schedule of type [`CRON`](#schedule-cron) skips the times it missed, whatever `catch_up` says.
    It runs once when the cluster starts again, and then at the next time of its expression.

When [catch_up](configure.md#catch_up) is to `True` it may be useful for the task to know what was the date and time it was originally intended to run at.
To achieve this, pass an identifier name to parameter `intended_date_kwarg` when creating the schedule. The intended datetime will then be passed - in isoformat string - as
a kwarg with that identifier name to the task that has been created.

## Management Commands

If you want to schedule regular Django management commands, you can use the `django.core.management` module to call them directly:

```python
from django_q.tasks import schedule

# run `manage.py clearsession` every hour
schedule('django.core.management.call_command',
         'clearsessions',
         schedule_type='H')
```

Or you can make a wrapper function which you can then schedule in Django Q:

```python
# tasks.py
from django.core import management

# wrapping `manage.py clearsessions`
def clear_sessions_command():
    return management.call_command('clearsessions')

# now you can schedule it to run every hour
from django_q.tasks import schedule

schedule('tasks.clear_sessions_command', schedule_type='H')
```

Check out the [shell](examples.md#shell) examples if you want to schedule regular shell commands

!!! note
    Schedules needs the optional [Croniter](install.md#croniter_package) package installed to parse cron expressions.

## Names

The name of a schedule is optional and, when it has one, unique. The database guarantees it: when two processes create the same name at the same time, one of them gets an `IntegrityError`, as does everyone who comes later. After the one of [`schedule()`](#schedule) your transaction is still usable.

To know who is first, `schedule()` waits for the other transaction that is creating the same name. Two transactions that create the same names in opposite orders end in a deadlock, and the database aborts one of them: if you create several in one transaction, always do it in the same order.

### Arming a schedule

To make sure that something is going to run, without caring whether it is already scheduled, use [`arm_schedule()`](#arm_schedule):

```python
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from django_q.tasks import arm_schedule

with transaction.atomic():
    order.confirm()
    armed, outcome = arm_schedule(
        'orders.tasks.send_pending_emails',
        name='pending emails',
        next_run=timezone.now() + timedelta(minutes=5),
        on_existing='earliest',
    )
```

Once this transaction is committed there is a run ahead, and it sees what the transaction wrote. This needs the schedules, the queue and your data in the same database. If the scheduler is running that very schedule at this moment, the call waits for it and arms another run: the one that has just been queued may be too early to see your data.

| `on_existing` | When there is a schedule with this name | Outcome |
|---|---|---|
| `'keep'` | It stays as it is. | `kept` |
| `'replace'` | It gets the new definition: function, arguments, type, next run and everything else. | `replaced` |
| `'earliest'` | Only its next run changes, when the new one is earlier. The ones after it are counted from there, except with a cron expression. | `moved_earlier` or `kept` |

Without one, it is created and the outcome is `created`. A schedule that is not going to run is always replaced, whatever `on_existing` says: its `repeats` got to `0`, or its arguments [can not be read](#errors). The first is also how a schedule is paused in the admin, so arming it ends the pause.

!!! warning
    The schedule stays locked until your transaction ends, and any other process that arms the same name waits. The scheduler waits up to a second for it, and then leaves it for the next round. If you arm several names in one transaction, always do it in the same order, for the same reason as above.

!!! note
    A `save()` writes every field, as it was when you read the schedule, and so it can undo what was armed in the meantime, also for a run that then [ends the schedule](#ending-a-schedule-from-its-task). To change a schedule that is also armed, use `save(update_fields=[...])`, `update()`, or arm it with `on_existing='replace'`. For the same reason, a receiver of the signals of `Schedule` that arms the schedule they are about has to use `post_save` or `post_delete`: what it arms before that is overwritten or deleted.

### Pending runs

[`has_pending_run()`](#has_pending_run) tells whether a schedule with a name has a run ahead: scheduled, in the queue, or with a worker. A task that failed and is going to be tried again counts too, and so does a schedule whose arguments can not be read, as the scheduler keeps trying it. When the task has a [chain](chain.md), only its first link counts: the later ones do not know the schedule.

```python
from django_q.tasks import has_pending_run

if has_pending_run('pending emails'):
    ...
```

Called by the task itself it is `True`, because of its own run, unless it runs [inline](tasks.md#synchronous-testing). In a receiver of [pre_enqueue](signals.md) the run is not in the queue yet, so it does not count. It needs the schedules and the queue in the same database, so it does not work when [orm](configure.md#orm) selects another one. It does not see the runs that a version before `0.5.0` put in the queue.

## Ending a schedule from its task

A task that finds out that there is nothing left to do can end the schedule that created it, with [`end_schedule()`](#end_schedule):

```python
from django_q.tasks import end_schedule

def import_next_page():
    if not import_page():
        end_schedule()
```

The schedule is deleted as soon as the function returns. If it raises or times out after the call, the schedule goes on.

What was armed or created after this run was queued is not deleted: neither a schedule that [`arm_schedule()`](#arm_schedule) armed in the meantime, even if it only kept it, nor a new one with the same name. Only arming counts: a schedule that was edited in the admin or saved in the meantime is deleted.

Runs of the same schedule that are already in the queue, e.g. because of [catch_up](configure.md#catch_up), are not removed.

When the task was not created by a schedule there is nothing to end and the function returns `False`, so the same task can also be queued by hand. The later links of a [chain](chain.md) and the [hook](tasks.md#async_task) are not the task that the schedule created.

If other transactions have the schedule locked for more than a second, the schedule is not deleted and a `WARNING` is logged. The next run can ask again. The deletion itself has the same limit, so with a slow receiver or a large cascade of your own it can fail, and then an `ERROR` is logged. None of this makes the task fail: it has done its work.

!!! note "In a thread or in another process"
    A thread that the task starts does not know which task it belongs to, and there the function returns `False`. Call it from the task itself, or run the thread in a copy of its context: `Thread(target=contextvars.copy_context().run, args=(work,))`. In a process that the task starts it always returns `False`.

## Arguments

A schedule stores its arguments as text, in the syntax of Python literals: strings, bytes, numbers, tuples, lists, dicts, sets, booleans and `None`. Anything else would not be the same once read back, so `schedule()` raises `django_q.exceptions.ScheduleArgumentsError`, a `ValueError`, for a `UUID`, a `Decimal`, a `datetime`, an enum or a model instance. Pass a string or a primary key instead:

```python
schedule('orders.tasks.remind', str(order.uuid), schedule_type=Schedule.DAILY)
```

The message says where the argument is and its type, e.g. `args[0] is a uuid.UUID`, and never its value.

A schedule created through the admin or the model is not checked until it runs. To read the arguments of a stored schedule, use [`schedule_arguments()`](#schedule_arguments).

## Errors

Each schedule runs in a transaction of its own. When one of them can not run, because its arguments can not be read or because of any other error, only that one is skipped: the others of the same round are queued and saved. The one that failed stays due, so the scheduler tries it again every round and logs an `ERROR` each time, until it is fixed or deleted:

```
Could not create task from schedule [nightly report]: args can not be read: not Python literals
```

The record has the name of the schedule, or its id, with the type of the error and where it was raised. It has neither the message of the exception nor its traceback, as both can show the arguments.

The round only ends early, for all of them, without a connection to the database or when the cluster is told to stop. The schedules that are left stay due, and the next round runs them, or the next cluster.

When another transaction has a schedule locked, the scheduler goes on with the others and comes back to it at the end of the round. Then it waits up to 1 second for it, and up to 5 seconds for all of them. After that the schedule is left for the next round, about 30 seconds later, with a `WARNING` that has its name. A name that is armed without a pause, by transactions that together hold it all the time, can be left for later many times in a row: keep those transactions short.

The search for the schedules to run is a function of its own, `django_q.scheduler.due_schedules()`. It runs every round and finds nothing most of the time, so a tracer can leave out what happens within it and still show the queries that queue the tasks.

## Reference

<a id="schedule"></a>
### schedule()

```python
schedule(func, *args, name=None, hook=None, schedule_type='O', minutes=None,
         cron=None, repeats=-1, next_run=now(), cluster=None,
         intended_date_kwarg=None, q_options=None, **kwargs)
```

Creates a schedule

| Parameter | Type | Description |
|---|---|---|
| `func` | str | the function to schedule. Dotted strings only. |
| `args` | | arguments for the scheduled function. |
| `name` | str | An optional name for your schedule. [Unique](#names): a repeated one raises an `IntegrityError`. |
| `hook` | str | optional result hook function. Dotted strings only. |
| `schedule_type` | str | (O)nce, M(I)nutes, (H)ourly, (D)aily, (W)eekly, (BW) Biweekly, (M)onthly, (BM) Bimonthly, (Q)uarterly, (Y)early or (C)ron [`Schedule.TYPE`](#schedule-type) |
| `minutes` | int | Number of minutes for the Minutes type. |
| `cron` | str | Cron expression for the Cron type. |
| `repeats` | int | Number of times to repeat schedule. -1=Always, 0=Never, n =n. |
| `next_run` | datetime | Next or first scheduled execution datetime. |
| `cluster` | str | optional cluster name. Task will be executed only on a cluster with a matching [name](configure.md#name). |
| `intended_date_kwarg` | str | optional identifier to pass intended schedule date. |
| `q_options` | dict | options passed to async_task for this schedule |
| `kwargs` | | optional keyword arguments for the scheduled function. |

!!! note
    q_options does not accept the 'broker' key with a broker instance but accepts a 'broker_name' key instead. This can be used to specify the broker connection name to assign the task. If a broker with the specified name does not exist or is not running at the moment of placing the task in queue it fallbacks to the random broker/queue that handled the schedule.

    `schedule()` raises a `TypeError` for any other key that is not an [option](tasks.md#q_options). A schedule that is already stored with one, or that was created through the admin or the model, still runs: the key is ignored and every run logs a `WARNING` with its name.

Raises a [`ScheduleArgumentsError`](#arguments) when an argument can not be stored.

<a id="arm_schedule"></a>
### arm_schedule()

```python
arm_schedule(func, *args, name, on_existing='keep', **kwargs)
```

Makes sure that a schedule with this name is going to run. See [arming a schedule](#arming-a-schedule).

| Parameter | Type | Description |
|---|---|---|
| `name` | str | The name of the schedule. Not optional. |
| `on_existing` | str | What to do when there is one with this name: `'keep'`, `'replace'` or `'earliest'`. |

It takes the other parameters of [`schedule()`](#schedule) too.

**Returns:** a tuple with the [`Schedule`](#schedule-model) and what happened to it: `'created'`, `'kept'`, `'replaced'` or `'moved_earlier'`.

<a id="has_pending_run"></a>
### has_pending_run()

```python
has_pending_run(name)
```

| Parameter | Type | Description |
|---|---|---|
| `name` | str | The name of the schedule. |

**Returns:** `True` when a schedule with this name has a run ahead: scheduled, in the queue or with a worker. See [pending runs](#pending-runs).

<a id="end_schedule"></a>
### end_schedule()

```python
end_schedule()
```

Called by a task, asks for the end of the schedule that created it. See [ending a schedule from its task](#ending-a-schedule-from-its-task).

**Returns:** `True` when the task was created by a schedule and is still running, `False` otherwise.

<a id="schedule_arguments"></a>
### schedule_arguments()

```python
schedule_arguments(schedule)
```

Reads the arguments of a schedule the way the scheduler does.

| Parameter | Type | Description |
|---|---|---|
| `schedule` | Schedule | the schedule object |

**Returns:** a tuple with the arguments (`tuple`) and the keyword arguments (`dict`). If the schedule has `q_options`, they are one of the keyword arguments. Raises a [`ScheduleArgumentsError`](#arguments) when they can not be read.

<a id="schedule-model"></a>
### Schedule

A database model for task schedules.

**Attributes**

| Attribute | Description |
|---|---|
| `id` | Primary key |
| `name` | A name for your schedule, [unique](#names) unless it is empty. Tasks created by this schedule will assume this or the primary key as their group id. |
| `func` | The function to be scheduled |
| `hook` | Optional hook function to be called after execution. |
| `args` | Positional arguments for the function. |
| `kwargs` | Keyword arguments for the function |
| `schedule_type` | The type of schedule. Follows [`Schedule.TYPE`](#schedule-type) |
| <a id="schedule-type"></a>`TYPE` | [`ONCE`](#schedule-once), [`MINUTES`](#schedule-minutes), [`HOURLY`](#schedule-hourly), [`DAILY`](#schedule-daily), [`WEEKLY`](#schedule-weekly), [`BIWEEKLY`](#schedule-biweekly), [`MONTHLY`](#schedule-monthly), [`BIMONTHLY`](#schedule-bimonthly), [`QUARTERLY`](#schedule-quarterly), [`YEARLY`](#schedule-yearly), [`CRON`](#schedule-cron) |
| `minutes` | The number of minutes the [`MINUTES`](#schedule-minutes) schedule should use. Is ignored for other schedule types. |
| `cron` | A cron string describing the schedule. You need the optional `croniter` package installed for this. |
| `repeats` | Number of times to repeat the schedule. -1=Always, 0=Never, n =n. When set to -1, this will keep counting down. |
| `cluster` | Task will be executed only on a cluster with a matching [name](configure.md#name). |
| `intended_date_kwarg` | Name of kwarg to pass intended schedule date. |
| `next_run` | Datetime of the next scheduled execution. |
| `task` | Id of the last task generated by this schedule. |
| `revision` | How many times it was [armed](#arming-a-schedule), or `None`. |

**Methods**

| Method | Description |
|---|---|
| `last_run()` | Admin link to the last executed task. |
| `success()` | Returns the success status of the last executed task. |

**Schedule type constants**

| Constant | Description |
|---|---|
| <a id="schedule-once"></a>`ONCE` | `'O'` the schedule will only run once. If it has a negative `repeats` it will be deleted after it has run. If you want to keep the result, set `repeats` to a positive number. |
| <a id="schedule-minutes"></a>`MINUTES` | `'I'` will run every `minutes` after its first run. |
| <a id="schedule-hourly"></a>`HOURLY` | `'H'` the scheduled task will run every hour after its first run. |
| <a id="schedule-daily"></a>`DAILY` | `'D'` the scheduled task will run every day at the time of its first run. |
| <a id="schedule-weekly"></a>`WEEKLY` | `'W'` the task will run every week on they day and time of the first run. |
| <a id="schedule-biweekly"></a>`BIWEEKLY` | `'BW'` the task will run once every two weeks on they day and time of the first run. |
| <a id="schedule-monthly"></a>`MONTHLY` | `'M'` the tasks runs every month on they day and time of the last run. |
| <a id="schedule-bimonthly"></a>`BIMONTHLY` | `'BM'` the tasks runs once every two months on they day and time of the last run. |
| <a id="schedule-quarterly"></a>`QUARTERLY` | `'Q'` this task runs once every 3 months on the day and time of the last run. |
| <a id="schedule-yearly"></a>`YEARLY` | `'Y'` only runs once a year. The same caution as with months apply; If you set this to february 29th, it will run on february 28th in the following years. |
| <a id="schedule-cron"></a>`CRON` | `'C'` uses the optional `croniter` package to determine a schedule based on a cron expression. |

!!! note
    Months are tricky. If you schedule something on the 31st of the month and the next month has only 30 days or less, the task will run on the last day of the next month.
    It will however continue to run on that day, e.g. the 28th, in subsequent months.

!!! note
    Months are tricky. If you schedule something on the 31st of the month and the next month has only 30 days or less, the task will run on the last day of the next month.
    It will however continue to run on that day, e.g. the 28th, in subsequent months.
