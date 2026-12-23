"""Provides task functionality."""

# Standard
from time import sleep, time
from typing import Any

# django
from django.conf import settings
from django.db import IntegrityError, router, transaction
from django.db.models import Value as SQLValue
from django.utils import timezone

# local
from django_q.arguments import read_arguments, refuse_unreadable_arguments
from django_q.brokers import get_broker
from django_q.conf import Conf, logger
from django_q.current import current_run, running
from django_q.exceptions import ScheduleArgumentsError
from django_q.humanhash import uuid
from django_q.models import OrmQ, Schedule, Task
from django_q.options import (
    OPTION_KEYS,
    SCHEDULE_OPTIONS,
    Origin,
    link_options,
    named_cluster,
    refuse_unknown_options,
)
from django_q.processes import get_context
from django_q.queues import Queue
from django_q.signals import post_enqueue, pre_enqueue
from django_q.signing import SignedPackage

SAME_NAME = "A schedule with the same name already exists."
# the constraint, which the database names in its error
UNIQUE_NAME = "django_q_schedule_unique_name"
ON_EXISTING = ("keep", "replace", "earliest")
# Each one takes a schedule that is created and is gone again within moments. Without
# an end, a transaction that can not see what others commit would never leave.
ARM_ATTEMPTS = 5
# what `replace` changes: all but the id, and the last task it created
DEFINITION = (
    "func",
    "hook",
    "args",
    "kwargs",
    "schedule_type",
    "minutes",
    "repeats",
    "next_run",
    "cron",
    "cluster",
    "intended_date_kwarg",
)


def async_task(func, *args, **kwargs):
    """Queue a task for the cluster."""
    keywords = kwargs.copy()
    q_options = keywords.pop("q_options", None) or {}
    origin = None
    if isinstance(q_options, dict) and isinstance(q_options.get("schedule"), Origin):
        origin = q_options["schedule"]
        # a copy: the dictionary belongs to the caller
        q_options = {k: v for k, v in q_options.items() if k != "schedule"}
    refuse_unknown_options(q_options)
    # get an id
    tag = uuid()
    # build the task package
    task: dict[str, Any] = {
        "id": tag[1],
        "name": keywords.pop("task_name", None) or q_options.get("task_name") or tag[0],
        "func": func,
        "args": args,
    }
    # push optionals
    for key in OPTION_KEYS:
        if q_options and key in q_options:
            task[key] = q_options[key]
        elif key in keywords:
            task[key] = keywords.pop(key)
    if origin:
        task["schedule"] = origin._asdict()
    # don't serialize the broker
    broker = task.pop("broker", None) or get_broker(task.get("cluster"))
    # overrides
    if "cached" not in task and Conf.CACHED:
        task["cached"] = Conf.CACHED
    if "sync" not in task and Conf.SYNC:
        task["sync"] = Conf.SYNC
    if "ack_failure" not in task and Conf.ACK_FAILURES:
        task["ack_failure"] = Conf.ACK_FAILURES
    # finalize
    task["kwargs"] = keywords
    task["started"] = timezone.now()
    exc_info = None
    # the try starts before pre_enqueue, so that post_enqueue is also sent when
    # one of its receivers raises, or when something else ends the attempt
    try:
        # signal it
        pre_enqueue.send(sender="django_q", task=task)
        # sign it
        pack = SignedPackage.dumps(task)
        if task.get("sync", False):
            return _sync(pack)
        # push it
        named = {"schedule_name": origin.name} if origin and origin.name else {}
        enqueue_id = broker.enqueue(pack, **named)
        logger.info("Enqueued [%s] %s", broker.list_key, enqueue_id)
        logger.debug("Pushed %s", tag)
        return task["id"]
    except BaseException as failure:
        # not only Exception: a timeout or an interrupt also ends the attempt.
        # Taken here and not in the finally block, where an exception that the
        # caller is handling would be reported too. Built from the exception,
        # with no call and no loop on the way: a signal handler that raises, as
        # the timeout of a task does, runs when a call returns or a loop jumps
        # back, and until this line nothing was kept for the signal.
        exc_info = (failure.__class__, failure, failure.__traceback__)
        raise
    finally:
        try:
            # send_robust: a receiver that fails must not turn a queued task
            # into an error, nor replace the exception the caller has to see.
            # It contains Exception only: what is not one still gets through.
            post_enqueue.send_robust(sender="django_q", task=task, exc_info=exc_info)
        except Exception:
            # the dispatcher itself can fail, outside of what send_robust
            # contains: while it logs a failed receiver that has no
            # __qualname__, or while it starts the async receivers
            logger.exception("Could not send post_enqueue")
        finally:
            # the traceback refers to this frame: drop it so that the frame
            # leaves no cycle behind, also when the dispatch was interrupted
            exc_info = None


def schedule(func, *args, **kwargs):
    """
    Create a schedule.

    :param func: function to schedule.
    :param args: function arguments.
    :param name: optional name for the schedule.
    :param hook: optional result hook function.
    :type schedule_type: Schedule.TYPE
    :param repeats: how many times to repeat. 0=never, -1=always.
    :param next_run: Next scheduled run.
    :type next_run: datetime.datetime
    :param cluster: optional cluster name.
    :param cron: optional cron expression
    :param intended_date_kwarg: optional identifier to pass intended schedule date.
    :param q_options: optional dictionary of options for the tasks it creates.
    :param kwargs: function keyword arguments.
    :return: the schedule object.
    :rtype: Schedule
    """
    s = _new_schedule(func, args, kwargs)
    # the constraint of the database is what makes it unique. This spares the insert.
    if s.name and Schedule.objects.filter(name=s.name).exists():
        raise IntegrityError(SAME_NAME)
    # make sure we trigger validation
    _clean(s)
    _insert(s)
    return s


def arm_schedule(func, *args, name, on_existing="keep", **kwargs):
    """
    Make sure that a schedule with this name is going to run.

    Once the transaction of the caller is committed there is a run in the future, and
    it sees what the transaction wrote. The schedule stays locked until then: the
    scheduler leaves it for later, and anyone else who arms the same name waits.

    Takes the parameters of `schedule`, and:

    :param str name: the name of the schedule. Not optional.
    :param str on_existing: what to do when there is one with this name. `keep` leaves
        it as it is, `replace` gives it the new definition, and `earliest` only
        changes `next_run`, when the new one is earlier. One that is not going to run
        is always replaced: with `repeats=0`, without a `next_run`, or with arguments
        that can not be read.
    :return: the schedule and what happened: `created`, `kept`, `replaced` or
        `moved_earlier`.
    :rtype: tuple(Schedule, str)
    """
    if on_existing not in ON_EXISTING:
        raise ValueError(
            f"on_existing has to be one of {', '.join(ON_EXISTING)}, "
            f"not {on_existing!r}"
        )
    if not name:
        raise ValueError("arm_schedule needs the name of the schedule")
    new = _new_schedule(func, args, {**kwargs, "name": name})
    _clean(new)
    new.next_run = _as_stored(new.next_run)
    if new.schedule_type == Schedule.CRON:
        # what save() does to a new one, here also to compare or to replace
        new.next_run = new.calculate_next_run()  # type: ignore
    if not _is_going_to_run(new):
        raise ValueError("with repeats=0 the schedule would never run")
    new.revision = 1

    database = router.db_for_write(Schedule)
    with transaction.atomic(using=database):
        for _attempt in range(ARM_ATTEMPTS):
            # Waits for whoever has it. When that is the scheduler, a schedule that
            # was to run once is gone after the wait, and any other has its next run.
            # no_key: the caller, and others at the same time, may have just stored
            # something with a foreign key to it.
            existing = (
                Schedule.objects.using(database)
                .select_for_update(no_key=True)
                .filter(name=name)
                .first()
            )
            if existing:
                return existing, _arm_existing(existing, new, on_existing)
            try:
                _insert(new)
                return new, "created"
            except IntegrityError as error:
                if str(error) != SAME_NAME:
                    raise
                # someone else created it in between: go back and lock that one
                repeated = error
    raise repeated  # type: ignore


def _arm_existing(existing, new, on_existing):
    """Arm a schedule that is locked. Returns what happened to it."""
    outcome = "kept"
    changed = ()
    if on_existing == "replace" or not _is_going_to_run(existing):
        outcome = "replaced"
        changed = DEFINITION
    elif on_existing == "earliest" and new.next_run < existing.next_run:
        outcome = "moved_earlier"
        changed = ("next_run",)
    # also when it is kept: a run that is going on must not end what was armed after it
    existing.revision = (existing.revision or 0) + 1
    for field in changed:
        setattr(existing, field, getattr(new, field))
    existing.save(update_fields=("revision", *changed))
    return outcome


def _is_going_to_run(s):
    if s.repeats == 0 or s.next_run is None:
        return False
    try:
        read_arguments(s)
    except ScheduleArgumentsError:
        # the scheduler tries and logs an error every round
        return False
    return True


def _as_stored(moment) -> Any:
    """The same moment as it comes from the database, to compare one with the other."""
    field: Any = Schedule._meta.get_field("next_run")
    moment = field.get_prep_value(moment)
    if not settings.USE_TZ and timezone.is_aware(moment):
        moment = timezone.make_naive(moment, timezone.get_default_timezone())
    return moment


def _new_schedule(func, args, kwargs):
    """An unsaved schedule, from the parameters of `schedule`."""
    refuse_unknown_options(kwargs.get("q_options"), SCHEDULE_OPTIONS)
    fields = {
        "name": kwargs.pop("name", None),
        "hook": kwargs.pop("hook", None),
        "schedule_type": kwargs.pop("schedule_type", Schedule.ONCE),
        "minutes": kwargs.pop("minutes", None),
        "repeats": kwargs.pop("repeats", -1),
        "next_run": kwargs.pop("next_run", timezone.now()),
        "cron": kwargs.pop("cron", None),
        "cluster": kwargs.pop("cluster", None),
        "intended_date_kwarg": kwargs.pop("intended_date_kwarg", None),
    }
    refuse_unreadable_arguments(args, kwargs)
    return Schedule(func=func, args=args, kwargs=kwargs, **fields)


def _clean(s):
    # Without the constraints: a repeated name is an IntegrityError here, also when
    # someone else commits it at this moment.
    s.full_clean(validate_constraints=False)


def _insert(s):
    try:
        # in a savepoint, so that the transaction of the caller can go on
        with transaction.atomic(using=router.db_for_write(Schedule, instance=s)):
            s.save()
    except IntegrityError as error:
        if UNIQUE_NAME in str(error):
            raise IntegrityError(SAME_NAME) from error
        raise


def has_pending_run(name):
    """
    Whether a schedule with this name has a run ahead: scheduled, in the queue or with
    a worker. Within the task itself it is always true, because of its own run.

    :param str name: the name of the schedule.
    :rtype: bool
    """
    if not name:
        raise ValueError("has_pending_run needs the name of a schedule")
    database = router.db_for_write(Schedule)
    scheduled = (
        Schedule.objects.using(database)
        .filter(name=name, next_run__isnull=False)
        .exclude(repeats=0)
    )
    queued = OrmQ.objects.using(database).filter(schedule_name=name)
    # A single statement, which sees one moment: with two, a run could go from one
    # table to the other in between and be in none of them.
    found = [rows.order_by().values_list(SQLValue(1)) for rows in (scheduled, queued)]
    return found[0].union(found[1], all=True).exists()


def end_schedule():
    """
    Called by a task, ask for the end of the schedule that created it.

    The schedule is deleted as soon as the function returns. When the task fails it
    goes on, and so does one that was armed again since this run was created.

    :return: whether the task comes from a schedule. If not, there is nothing to end.
    :rtype: bool
    """
    run = current_run()
    return run is not None and run.ask_to_end_schedule()


def schedule_arguments(schedule):
    """
    Read the arguments of a schedule, as the scheduler does.

    :param Schedule schedule: the schedule.
    :return: the arguments and the keyword arguments. The `q_options` of the schedule,
        if any, are among the second.
    :rtype: tuple(tuple, dict)
    :raises ScheduleArgumentsError: when they are not Python literals.
    """
    return read_arguments(schedule)


def result(task_id, wait=0, cached=Conf.CACHED):
    """
    Return the result of the named task.

    :type task_id: str or uuid
    :param task_id: the task name or uuid
    :type wait: int
    :param wait: number of milliseconds to wait for a result
    :param bool cached: run this against the cache backend
    :return: the result object of this task
    :rtype: object
    """
    if cached:
        return result_cached(task_id, wait)
    start = time()
    while True:
        r = Task.get_result(task_id)
        if r is not None:
            return r
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def result_cached(task_id, wait=0, broker=None):
    """
    Return the result from the cache backend
    """
    if not broker:
        broker = get_broker()
    start = time()
    while True:
        r = broker.cache.get(f"{broker.list_key}:{task_id}")
        if r:
            return SignedPackage.loads(r)["result"]
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def result_group(group_id, failures=False, wait=0, count=None, cached=Conf.CACHED):
    """
    Return a list of results for a task group.

    :param str group_id: the group id
    :param bool failures: set to True to include failures
    :param int count: Block until there are this many results in the group
    :param bool cached: run this against the cache backend
    :return: list or results
    """
    if cached:
        return result_group_cached(group_id, failures, wait, count)
    start = time()
    if count:
        while True:
            if (
                count_group(group_id) == count
                or wait
                and (time() - start) * 1000 >= wait >= 0
            ):
                break
            sleep(0.01)
    while True:
        r = Task.get_result_group(group_id, failures)
        if r:
            return r
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def result_group_cached(group_id, failures=False, wait=0, count=None, broker=None):
    """
    Return a list of results for a task group from the cache backend
    """
    if not broker:
        broker = get_broker()
    start = time()
    if count:
        while True:
            if (
                count_group_cached(group_id, broker=broker) == count
                or wait
                and (time() - start) * 1000 >= wait > 0
            ):
                break
            sleep(0.01)
    while True:
        group_list = broker.cache.get(f"{broker.list_key}:{group_id}:keys")
        if group_list:
            result_list = []
            for task_key in group_list:
                task = SignedPackage.loads(broker.cache.get(task_key))
                if task["success"] or failures:
                    result_list.append(task["result"])
            return result_list
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def fetch(task_id, wait=0, cached=Conf.CACHED):
    """
    Return the processed task.

    :param task_id: the task name or uuid
    :type task_id: str or uuid
    :param wait: the number of milliseconds to wait for a result
    :type wait: int
    :param bool cached: run this against the cache backend
    :return: the full task object
    :rtype: Task
    """
    if cached:
        return fetch_cached(task_id, wait)
    start = time()
    while True:
        t = Task.get_task(task_id)
        if t:
            return t
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def fetch_cached(task_id, wait=0, broker=None):
    """
    Return the processed task from the cache backend
    """
    if not broker:
        broker = get_broker()
    start = time()
    while True:
        r = broker.cache.get(f"{broker.list_key}:{task_id}")
        if r:
            task = SignedPackage.loads(r)
            return Task(
                id=task["id"],
                name=task["name"],
                func=task["func"],
                hook=task.get("hook"),
                args=task["args"],
                kwargs=task["kwargs"],
                cluster=task.get("cluster"),
                started=task["started"],
                stopped=task["stopped"],
                result=task["result"],
                group=task.get("group"),
                success=task["success"],
            )
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def fetch_group(group_id, failures=True, wait=0, count=None, cached=Conf.CACHED):
    """
    Return a list of Tasks for a task group.

    :param str group_id: the group id
    :param bool failures: set to False to exclude failures
    :param bool cached: run this against the cache backend
    :return: list of Tasks
    """
    if cached:
        return fetch_group_cached(group_id, failures, wait, count)
    start = time()
    if count:
        while True:
            if (
                count_group(group_id) == count
                or wait
                and (time() - start) * 1000 >= wait >= 0
            ):
                break
            sleep(0.01)
    while True:
        r = Task.get_task_group(group_id, failures)
        if r:
            return r
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def fetch_group_cached(group_id, failures=True, wait=0, count=None, broker=None):
    """
    Return a list of Tasks for a task group in the cache backend
    """
    if not broker:
        broker = get_broker()
    start = time()
    if count:
        while True:
            if (
                count_group_cached(group_id, broker=broker) == count
                or wait
                and (time() - start) * 1000 >= wait >= 0
            ):
                break
            sleep(0.01)
    while True:
        group_list = broker.cache.get(f"{broker.list_key}:{group_id}:keys")
        if group_list:
            task_list = []
            for task_key in group_list:
                task = SignedPackage.loads(broker.cache.get(task_key))
                if task["success"] or failures:
                    t = Task(
                        id=task["id"],
                        name=task["name"],
                        func=task["func"],
                        hook=task.get("hook"),
                        args=task["args"],
                        kwargs=task["kwargs"],
                        cluster=task.get("cluster"),
                        started=task["started"],
                        stopped=task["stopped"],
                        result=task["result"],
                        group=task.get("group"),
                        success=task["success"],
                    )
                    task_list.append(t)
            return task_list
        if (time() - start) * 1000 >= wait >= 0:
            break
        sleep(0.01)


def count_group(group_id, failures=False, cached=Conf.CACHED):
    """
    Count the results in a group.

    :param str group_id: the group id
    :param bool failures: Returns failure count if True
    :param bool cached: run this against the cache backend
    :return: the number of tasks/results in a group
    :rtype: int
    """
    if cached:
        return count_group_cached(group_id, failures)
    return Task.get_group_count(group_id, failures)


def count_group_cached(group_id, failures=False, broker=None):
    """
    Count the results in a group in the cache backend
    """
    if not broker:
        broker = get_broker()
    group_list = broker.cache.get(f"{broker.list_key}:{group_id}:keys")
    if group_list:
        if not failures:
            return len(group_list)
        failure_count = 0
        for task_key in group_list:
            task = SignedPackage.loads(broker.cache.get(task_key))
            if not task["success"]:
                failure_count += 1
        return failure_count


def delete_group(group_id, tasks=False, cached=Conf.CACHED):
    """
    Delete a group.

    :param str group_id: the group id
    :param bool tasks: If set to True this will also delete the group tasks.
    Otherwise just the group label is removed.
    :param bool cached: run this against the cache backend
    :return:
    """
    if cached:
        return delete_group_cached(group_id)
    return Task.delete_group(group_id, tasks)


def delete_group_cached(group_id, broker=None):
    """
    Delete a group from the cache backend
    """
    if not broker:
        broker = get_broker()
    group_key = f"{broker.list_key}:{group_id}:keys"
    group_list = broker.cache.get(group_key)
    broker.cache.delete_many(group_list)
    broker.cache.delete(group_key)


def delete_cached(task_id, broker=None):
    """
    Delete a task from the cache backend
    """
    if not broker:
        broker = get_broker()
    return broker.cache.delete(f"{broker.list_key}:{task_id}")


def queue_size(broker=None):
    """
    Returns the current queue size.
    Note that this doesn't count any tasks currently being processed by workers.

    :param broker: optional broker
    :return: current queue size
    :rtype: int
    """
    if not broker:
        broker = get_broker()
    return broker.queue_size()


def async_iter(func, args_iter, **kwargs):
    """
    enqueues a function with iterable arguments
    """
    refuse_unknown_options(kwargs.get("q_options"))
    iter_count = len(args_iter)
    iter_group = uuid()[1]
    # as in async_task, an option is a keyword or a key of q_options, which wins.
    # In a copy: the dictionary belongs to the caller.
    options = dict(kwargs.pop("q_options", None) or {})
    for key in OPTION_KEYS:
        if key in kwargs and key not in options:
            options[key] = kwargs.pop(key)
    for given in (options, kwargs):
        given.pop("hook", None)
    # in both places: a broker is never an argument of the function
    spare_broker = kwargs.pop("broker", None)
    options["broker"] = options.get("broker") or spare_broker
    if not options["broker"]:
        options["broker"] = get_broker(options.get("cluster"))
    options["group"] = iter_group
    options["iter_count"] = iter_count
    if options.get("cached", None):
        options["iter_cached"] = options["cached"]
    options["cached"] = True
    # save the original arguments, where the monitor is going to look for them. In sync
    # mode it is always the one of the default cluster.
    broker = get_broker() if options.get("sync", Conf.SYNC) else options["broker"]
    broker.cache.set(
        f"{broker.list_key}:{iter_group}:args",
        SignedPackage.dumps(args_iter),
        timeout=None,
    )
    for args in args_iter:
        if not isinstance(args, tuple):
            args = (args,)
        async_task(func, *args, q_options=options, **kwargs)
    return iter_group


def async_chain(chain, group=None, cached=Conf.CACHED, sync=Conf.SYNC, broker=None):
    """
    enqueues a chain of tasks
    the chain must be in the format [(func,(args),{kwargs}),(func,(args),{kwargs})]
    """
    # all of them now: later links are queued by the monitor, far from the caller
    for link in chain:
        refuse_unknown_options(link_options(link))
    if not group:
        group = uuid()[1]
    args = ()
    kwargs = {}
    task = chain.pop(0)
    if type(task) is not tuple:
        task = (task,)
    if len(task) > 1:
        args = task[1]
    if len(task) > 2:
        kwargs = task[2]
    kwargs["chain"] = chain
    kwargs["group"] = group
    kwargs["cached"] = cached
    kwargs["sync"] = sync
    # A link that names its cluster goes there. Any other goes where the chain is: to the
    # broker of the caller and, later on, to the one of the cluster that ran the last link.
    cluster = named_cluster(kwargs)
    kwargs["broker"] = get_broker(cluster) if cluster else broker or get_broker()
    async_task(task[0], *args, **kwargs)
    return group


class Iter:
    """
    An async task with iterable arguments
    """

    def __init__(
        self,
        func=None,
        args=None,
        kwargs=None,
        cached=Conf.CACHED,
        sync=Conf.SYNC,
        broker=None,
    ):
        self.func = func
        self.args = args or []
        self.kwargs = kwargs or {}
        self.id = ""
        self.broker = broker or get_broker(named_cluster(self.kwargs))
        self.cached = cached
        self.sync = sync
        self.started = False

    def append(self, *args):
        """
        add arguments to the set
        """
        self.args.append(args)
        if self.started:
            self.started = False
        return self.length()

    def run(self):
        """
        Start queueing the tasks to the worker cluster
        :return: the task id
        """
        options = {"cached": self.cached, "sync": self.sync, "broker": self.broker}
        # next to q_options, a keyword that is there too is one of the function
        kwargs = {k: v for k, v in self.kwargs.items() if k not in options}
        kwargs["q_options"] = {**options, **(kwargs.get("q_options") or {})}
        self.id = async_iter(self.func, self.args, **kwargs)
        self.started = True
        return self.id

    def result(self, wait=0):
        """
        return the full list of results.
        :param int wait: how many milliseconds to wait for a result
        :return: an unsorted list of results
        """
        if self.started:
            return result(self.id, wait=wait, cached=self.cached)

    def fetch(self, wait=0):
        """
        get the task result objects.
        :param int wait: how many milliseconds to wait for a result
        :return: an unsorted list of task objects
        """
        if self.started:
            return fetch(self.id, wait=wait, cached=self.cached)

    def length(self):
        """
        get the length of the arguments list
        :return int: length of the argument list
        """
        return len(self.args)


class Chain:
    """
    A sequential chain of tasks
    """

    def __init__(
        self, chain=None, group=None, cached=Conf.CACHED, sync=Conf.SYNC, broker=None
    ):
        self.chain = chain or []
        self.group = group or ""
        self.broker = broker or get_broker()
        self.cached = cached
        self.sync = sync
        self.started = False

    def append(self, func, *args, **kwargs):
        """
        add a task to the chain
        takes the same parameters as async_task()
        """
        self.chain.append((func, args, kwargs))
        # remove existing results
        if self.started:
            delete_group(self.group)
            self.started = False
        return self.length()

    def run(self):
        """
        Start queueing the chain to the worker cluster
        :return: the chain's group id
        """
        self.group = async_chain(
            chain=self.chain[:],
            group=self.group,
            cached=self.cached,
            sync=self.sync,
            broker=self.broker,
        )
        self.started = True
        return self.group

    def result(self, wait=0):
        """
        return the full list of results from the chain when it finishes. blocks until
        timeout.
        :param int wait: how many milliseconds to wait for a result
        :return: an unsorted list of results
        """
        if self.started:
            return result_group(
                self.group, wait=wait, count=self.length(), cached=self.cached
            )

    def fetch(self, failures=True, wait=0):
        """
        get the task result objects from the chain when it finishes. blocks until
        timeout.
        :param failures: include failed tasks
        :param int wait: how many milliseconds to wait for a result
        :return: an unsorted list of task objects
        """
        if self.started:
            return fetch_group(
                self.group,
                failures=failures,
                wait=wait,
                count=self.length(),
                cached=self.cached,
            )

    def current(self):
        """
        get the index of the currently executing chain element
        :return int: current chain index
        """
        if not self.started:
            return None
        return count_group(self.group, cached=self.cached)

    def length(self):
        """
        get the length of the chain
        :return int: length of the chain
        """
        return len(self.chain)


class AsyncTask:
    """
    an async task
    """

    def __init__(self, func, *args, **kwargs):
        self.id = ""
        self.started = False
        self.func = func
        self.args = args
        self.kwargs = kwargs

    @property
    def broker(self):
        return self._get_option("broker", None)

    @broker.setter
    def broker(self, value):
        self._set_option("broker", value)

    @property
    def sync(self):
        return self._get_option("sync", None)

    @sync.setter
    def sync(self, value):
        self._set_option("sync", value)

    @property
    def save(self):
        return self._get_option("save", None)

    @save.setter
    def save(self, value):
        self._set_option("save", value)

    @property
    def hook(self):
        return self._get_option("hook", None)

    @hook.setter
    def hook(self, value):
        self._set_option("hook", value)

    @property
    def group(self):
        return self._get_option("group", None)

    @group.setter
    def group(self, value):
        self._set_option("group", value)

    @property
    def cached(self):
        return self._get_option("cached", Conf.CACHED)

    @cached.setter
    def cached(self, value):
        self._set_option("cached", value)

    def _set_option(self, key, value):
        if self.kwargs.get("q_options") is not None:
            self.kwargs["q_options"][key] = value
        else:
            self.kwargs[key] = value
        self.started = False

    def _get_option(self, key, default=None):
        if self.kwargs.get("q_options") is not None:
            return self.kwargs["q_options"].get(key, default)
        else:
            return self.kwargs.get(key, default)

    def run(self):
        self.id = async_task(self.func, *self.args, **self.kwargs)
        self.started = True
        return self.id

    def result(self, wait=0):
        if self.started:
            return result(self.id, wait=wait, cached=self.cached)

    def fetch(self, wait=0):
        if self.started:
            return fetch(self.id, wait=wait, cached=self.cached)

    def result_group(self, failures=False, wait=0, count=None):
        if self.started and self.group:
            return result_group(
                self.group,
                failures=failures,
                wait=wait,
                count=count,
                cached=self.cached,
            )

    def fetch_group(self, failures=True, wait=0, count=None):
        if self.started and self.group:
            return fetch_group(
                self.group,
                failures=failures,
                wait=wait,
                count=count,
                cached=self.cached,
            )


def _sync(pack):
    """Simulate a package travelling through the cluster."""
    from django_q.monitor import monitor
    from django_q.worker import worker

    task_queue = Queue()
    result_queue = Queue()
    task = SignedPackage.loads(pack)
    task_queue.put(task)
    task_queue.put("STOP")
    # Inline within the function of another task, its hook and the receivers of its
    # signals are not part of that one. In a cluster they would be in other processes.
    with running({}):
        worker(task_queue, result_queue, get_context().Value("f", -1))
        result_queue.put("STOP")
        monitor(result_queue)
    task_queue.close()
    task_queue.join_thread()
    result_queue.close()
    result_queue.join_thread()
    return task["id"]
