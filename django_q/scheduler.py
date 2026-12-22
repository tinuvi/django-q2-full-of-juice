import random
import traceback
from multiprocessing.process import current_process
from time import monotonic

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
from django_q.locks import LockedByAnother, lock_within, statement_timeout
from django_q.models import Schedule
from django_q.options import SCHEDULE_OPTIONS, Origin, drop_unknown_options
from django_q.tasks import async_task, schedule_arguments
from django_q.utils import (
    close_old_django_connections,
    close_stale_connections,
    localtime,
)

# how many lines of code to log from each end of a traceback
FRAMES = 10

# Seconds to wait for a schedule that someone else has locked, and for all of them in
# one round, as the sentinel does nothing else in the meantime
WAIT = 1
WAIT_IN_A_ROUND = 5


def scheduler(broker: Broker = None, go_on=None):
    """
    Creates a task from a schedule at the scheduled time and schedules next run
    :param go_on: called before each schedule. When it returns False the round ends,
    and the schedules that are left stay due.
    """
    if not broker:
        broker = get_broker()
    close_old_django_connections()
    try:
        _run_due_schedules(broker, go_on or (lambda: True))
    except Exception:
        logger.exception("Could not create task from schedule")


def _run_due_schedules(broker: Broker, go_on):
    locked = []
    patience = Patience(0)
    for pk in due_schedules():
        try:
            if not go_on() or not _run_schedule(pk, broker, patience):
                return
        except LockedByAnother:
            # after the others, so that they do not wait for it too
            locked.append(pk)
    # In no order. With the most overdue first, the ones that are locked for long would
    # use up the time of every round, and the ones behind them would never run.
    random.shuffle(locked)
    patience = Patience(WAIT_IN_A_ROUND)
    for pk in locked:
        try:
            if not go_on() or not _run_schedule(pk, broker, patience):
                return
        except LockedByAnother:
            # not a failure: it is still due, and there is another round soon
            schedules = Schedule.objects.using(_database()).filter(pk=pk)
            logger.warning(
                "Schedule [%s] is locked by another transaction, leaving it for the "
                "next round",
                schedules.values_list("name", flat=True).first() or pk,
            )


class Patience:
    """How long a round can still wait for the locks of others."""

    def __init__(self, seconds):
        self.left = seconds

    def lock(self, schedules):
        """
        The first of these schedules, locked. None when there is none any more: another
        scheduler has run it, or someone has changed it.
        """
        s = schedules.select_for_update(skip_locked=True).first()
        if s is not None or not schedules.exists():
            return s
        if self.left <= 0:
            raise LockedByAnother
        started = monotonic()
        try:
            return lock_within(min(WAIT, self.left), schedules)
        finally:
            self.left -= monotonic() - started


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


def _run_schedule(pk, broker: Broker, patience: Patience):
    """
    Run one schedule, so that its failure is only its own. Returns False when there is
    no point in going on to the next one.
    """
    failure = _try_to_run(pk, broker, patience)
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


def _try_to_run(pk, broker: Broker, patience: Patience):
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
            # the same conditions again, as it may have changed since the search
            s = patience.lock(_due(Schedule.objects.using(database)).filter(pk=pk))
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
    except LockedByAnother:
        raise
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
    pk, label = s.pk, s.name or s.id
    q_options = kwargs.get("q_options") or {}
    drop_unknown_options(q_options, "schedule", label, SCHEDULE_OPTIONS)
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
    q_options["group"] = q_options.get("group", label)
    q_options["schedule"] = Origin(pk, s.name, s.revision)
    kwargs["q_options"] = q_options
    schedules = Schedule.objects.using(_database()).filter(pk=pk)
    # Before the task is created. In sync mode it runs within the call, and it may arm
    # its own schedule, as may a receiver of the signals. They have to find what this
    # run leaves behind: the next one, or none with repeats=0.
    once = s.schedule_type == s.ONCE
    schedules.update(next_run=s.next_run, repeats=0 if once else s.repeats)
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
                "schedule": label,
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
                "schedule": label,
            }
        )
    if not schedules.filter(revision=s.revision).exists():
        # armed again, or deleted, within the call: that is the last word
        schedules.update(task=s.task)
        return
    # default behavior is to delete a ONCE schedule
    if once:
        if s.repeats < 0:
            s.delete()
            return
        # but not if it has a positive repeats
        s.repeats = 0
    # save the schedule
    s.save()


def end_schedule_of(origin, sync=False):
    """
    Delete the schedule that created a task, which asked for it with `end_schedule`
    and succeeded.
    """
    label = origin.name or origin.id
    problem = outcome = None
    try:
        if not sync:
            _connect_again()
        outcome = _end(origin)
    except LockedByAnother:
        logger.warning(
            "Could not end schedule [%s]: it is locked by another transaction. "
            "Its next run, if any, can ask again",
            label,
        )
    except Exception as e:
        # as in _run_schedule, only what can not show the arguments
        problem = _describe(e)
    if problem:
        logger.error("Could not end schedule [%s]: %s", label, problem)
    elif outcome == "ended":
        logger.info("Ended schedule [%s], as its task asked", label)
    elif outcome == "armed":
        logger.info(
            "Schedule [%s] goes on, as it was armed again after this run was created",
            label,
        )


def _connect_again():
    """In case the connection was lost while the function ran."""
    close_old_django_connections()
    connection = db.connections[_database()]
    # Django only looks at one that gave an error, and an idle one can be lost too
    if connection.connection is not None and not connection.is_usable():
        connection.close()


def _end(origin):
    # The worker is not waiting for the function any more, but its time still counts.
    # When it is up, the task runs again as if it had not succeeded.
    database = _database()
    with db.transaction.atomic(using=database):
        # the id, because one with the same name can be a new one
        rows = Schedule.objects.using(database).filter(pk=origin.id)
        s = lock_within(WAIT, rows)
        if s is None:
            # it was to run once, or it is already over
            return None
        if s.revision != origin.revision:
            # who armed it counts on a run that sees what they did
            return "armed"
        # there can be locks in what refers to it
        with statement_timeout(WAIT, using=database):
            s.delete()
            # what would be left for the commit, which has no limit
            db.connections[database].check_constraints()
        return "ended"
