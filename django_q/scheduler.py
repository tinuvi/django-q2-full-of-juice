import traceback
from multiprocessing.process import current_process

from django import core, db
from django.apps.registry import apps
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

try:
    apps.check_apps_ready()
except core.exceptions.AppRegistryNotReady:
    import django

    django.setup()

from django_q.arguments import type_name
from django_q.brokers import Broker, get_broker
from django_q.conf import Conf, logger
from django_q.exceptions import ScheduleArgumentsError, TimeoutException
from django_q.humanhash import humanize
from django_q.models import Schedule
from django_q.options import SCHEDULE_OPTIONS, drop_unknown_options
from django_q.tasks import async_task, schedule_arguments
from django_q.utils import (
    close_old_django_connections,
    close_stale_connections,
    localtime,
)

# how many lines of code to log from each end of a traceback
FRAMES = 10


def scheduler(broker: Broker = None):
    """
    Creates a task from a schedule at the scheduled time and schedules next run
    """
    if not broker:
        broker = get_broker()
    close_old_django_connections()
    try:
        for pk in due_schedules():
            if not _run_schedule(pk, broker):
                break
    except Exception:
        logger.exception("Could not create task from schedule")


def due_schedules():
    """
    The ids of the schedules to run now, the most overdue first.

    Only the search, already done when it returns. It is repeated all the time and
    finds nothing most of it, so a tracer may want to leave it out.
    """
    return list(_due(Schedule.objects.using(_database())).values_list("pk", flat=True))


def _database():
    # not a replica, which could still show a schedule as due after its run
    return db.router.db_for_write(Schedule)


def _due(schedules):
    # Only default cluster will handler schedule with default(null) cluster
    Q_default = (
        db.models.Q(cluster__isnull=True)
        if Conf.CLUSTER_NAME == Conf.PREFIX
        else db.models.Q(pk__in=[])
    )
    return (
        schedules.exclude(repeats=0)
        .filter(next_run__lt=timezone.now())
        .filter(Q_default | db.models.Q(cluster=Conf.CLUSTER_NAME))
    )


def _run_schedule(pk, broker: Broker):
    """
    Run one schedule, so that its failure is only its own. Returns False when there is
    no point in going on to the next one.
    """
    failure = _try_to_run(pk, broker)
    if failure is None:
        return True
    label, problem, lost_connection = failure
    # Without the message of the exception and without exc_info: both can show the
    # arguments, which can be personal data. An error tracker takes the variables of
    # the frames too, so neither the schedule nor the exception are among these.
    logger.error("Could not create task from schedule [%s]: %s", label, problem)
    # the next one must not pay for a connection that this one lost
    close_stale_connections()
    return not lost_connection


def _try_to_run(pk, broker: Broker):
    """
    Run one schedule in a transaction of its own. When it fails, returns its label,
    what happened and whether there is no connection.
    """
    database = _database()
    connection = connected_to = s = None
    label = pk
    try:
        with db.transaction.atomic(using=database):
            connection = db.connections[database]
            connected_to = connection.connection
            # Another scheduler may have run it after the search, hence the same
            # conditions again. Locked, it is being run or changed: leave it for the
            # next round, as waiting would hold the sentinel.
            s = (
                _due(Schedule.objects.using(database))
                .select_for_update(skip_locked=True)
                .filter(pk=pk)
                .first()
            )
            if s is None:
                return None
            label = s.name or s.id
            try:
                args, kwargs = schedule_arguments(s)
            except ScheduleArgumentsError as e:
                # This message is made to have no value in it. Only here: the same
                # exception from anywhere else is about other arguments.
                return label, str(e), False
            _create_task(s, args, kwargs, broker)
        return None
    except (Exception, TimeoutException) as e:
        # Lost after the schedule was read, its own task may be the reason, and then it
        # would be every round. Go on: if the database is gone, the next one tells.
        # Not only is_usable(): Django connects again on the way out of the transaction.
        lost_connection = (
            s is None
            and isinstance(e, db.Error)
            and (
                connection is None
                or connection.connection is not connected_to
                or not connection.is_usable()
            )
        )
        return label, _describe(e), lost_connection


def _describe(e):
    """What can be said of the failure of a schedule without showing its arguments."""
    kinds = [type(e)]
    if e.__cause__ is not None:
        # for the database, the exact reason
        kinds.append(type(e.__cause__))
    lines = [", caused by ".join(type_name(kind) for kind in kinds)]
    frames = [
        f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
        for frame in traceback.extract_tb(e.__traceback__)
    ]
    if len(frames) > 2 * FRAMES:
        # a recursion has a thousand, and this is logged every round
        cut = f"  ... {len(frames) - 2 * FRAMES} more ..."
        frames = [*frames[:FRAMES], cut, *frames[-FRAMES:]]
    lines += frames
    return "\n".join(lines)


def _create_task(s, args, kwargs, broker: Broker):
    """Send the task of a schedule to the cluster, and set up its next run."""
    q_options = kwargs.get("q_options") or {}
    drop_unknown_options(q_options, "schedule", s.name or s.id, SCHEDULE_OPTIONS)
    # not an option of async_task, only a way to name the cluster
    broker_name = q_options.pop("broker_name", None)
    if s.intended_date_kwarg:
        kwargs[s.intended_date_kwarg] = s.next_run.isoformat()
    if s.hook:
        q_options["hook"] = s.hook
    # set up the next run time
    if s.schedule_type != s.ONCE:
        next_run = s.next_run
        while True:
            next_run = s.calculate_next_run(next_run)
            if Conf.CATCH_UP or next_run > localtime():
                break

        s.next_run = next_run

        # Little Fix for already broken numbers
        if s.repeats < -1:
            s.repeats = -1

        # Check if the value is not zero
        if s.repeats > 0:
            s.repeats -= 1

    # send it to the cluster; any cluster name is allowed in multi-queue scenarios
    # because `broker_name` is confusing, using `cluster` name is recommended and takes precedence
    q_options["cluster"] = s.cluster or q_options.get("cluster", broker_name)
    if q_options["cluster"] is None or q_options["cluster"] == Conf.CLUSTER_NAME:
        q_options["broker"] = broker
    q_options["group"] = q_options.get("group", s.name or s.id)
    kwargs["q_options"] = q_options
    s.task = async_task(s.func, *args, **kwargs)
    # log it
    if not s.task:
        logger.error(
            _(
                "%(process_name)s failed to create a task from schedule "
                "[%(schedule)s]"
            )
            % {
                "process_name": current_process().name,
                "schedule": s.name or s.id,
            }
        )
    else:
        logger.info(
            _(
                "%(process_name)s created task %(task_name)s from schedule "
                "[%(schedule)s]"
            )
            % {
                "process_name": current_process().name,
                "task_name": humanize(s.task),
                "schedule": s.name or s.id,
            }
        )
    # default behavior is to delete a ONCE schedule
    if s.schedule_type == s.ONCE:
        if s.repeats < 0:
            s.delete()
            return
        # but not if it has a positive repeats
        s.repeats = 0
    # save the schedule
    s.save()
