from multiprocessing.process import current_process
from multiprocessing.queues import Queue

from django import core, db
from django.apps.registry import apps
from django.utils.translation import gettext_lazy as _

try:
    apps.check_apps_ready()
except core.exceptions.AppRegistryNotReady:
    import django

    django.setup()

from django_q.brokers import Broker, get_broker
from django_q.conf import Conf, logger, setproctitle
from django_q.models import Success, Task
from django_q.options import drop_unknown_options, link_options
from django_q.signals import (
    call_hook,
    post_chain_progress,
    post_execute,
    pre_chain_progress,
)
from django_q.signing import SignedPackage
from django_q.tasks import async_chain
from django_q.utils import close_old_django_connections, get_func_repr

try:
    import setproctitle
except ModuleNotFoundError:
    setproctitle = None


def monitor(result_queue: Queue, broker: Broker = None):
    """
    Gets finished tasks from the result queue and saves them to Django
    :type broker: brokers.Broker
    :type result_queue: multiprocessing.Queue
    """
    if not broker:
        broker = get_broker()
    proc_name = current_process().name
    if setproctitle:
        setproctitle.setproctitle(f"qcluster {proc_name} monitor")
    logger.info(
        _("%(name)s monitoring at %(id)s")
        % {"name": proc_name, "id": current_process().pid}
    )
    for task in iter(result_queue.get, "STOP"):
        # save the result
        if task.get("cached", False):
            save_cached(task, broker)
        else:
            save_task(task, broker)
        # acknowledge result
        ack_id = task.pop("ack_id", False)
        if ack_id and (task["success"] or task.get("ack_failure", False)):
            broker.acknowledge(ack_id)
        # signal execution done
        post_execute.send(sender="django_q", task=task)
        # log the result
        info_name = get_func_repr(task["func"])
        if task["success"]:
            # log success
            logger.info(
                _("Processed '%(info_name)s' (%(task_name)s)")
                % {"info_name": info_name, "task_name": task["name"]}
            )
        else:
            # log failure
            logger.error(
                _("Failed '%(info_name)s' (%(task_name)s) - %(task_result)s")
                % {
                    "info_name": info_name,
                    "task_name": task["name"],
                    "task_result": task["result"],
                }
            )
    logger.info(_("%(name)s stopped monitoring results") % {"name": proc_name})


def drop_unknown_chain_options(task):
    """
    Clean the links still to run. `async_chain` refuses what is not an option, but
    the chain may have been queued by a version that did not, and an exception here
    ends the monitor.
    """
    for link in task["chain"]:
        drop_unknown_options(link_options(link), "chain", task.get("group"))


def save_task(task, broker: Broker):
    """
    Saves the task package to Django or the cache
    :param task: the task package
    :type broker: brokers.Broker
    """
    # SAVE LIMIT < 0 : Don't save success
    unsaved = task["success"] and not task.get("save", Conf.SAVE_LIMIT >= 0)
    # Enqueues next in a chain, whether or not this one is saved. A failure does it
    # too, so a retry that is not saved has nothing to add: the next link is not
    # queued a second time. It is known to be a retry while the failure is stored.
    if task.get("chain", None) and not (unsaved and task.get("attempt", 1) > 1):
        drop_unknown_chain_options(task)
        # Give observers a chance to set up cross-process state (e.g. restoring
        # OpenTelemetry trace context from task["otel_carrier"]) before
        # async_chain fires pre_enqueue for the next link, and to tear it down
        # afterwards.
        pre_chain_progress.send(sender="django_q", task=task)
        try:
            async_chain(
                task["chain"],
                # given to async_task directly, a chain can come without these
                group=task.get("group"),
                cached=task.get("cached", False),
                sync=task.get("sync", False),
                broker=broker,
            )
        finally:
            post_chain_progress.send(sender="django_q", task=task)
    if unsaved:
        return
    # SAVE LIMIT > 0: Prune database, SAVE_LIMIT 0: No pruning
    if not task.get("sync", False):
        close_old_django_connections()

    try:
        filters = {}
        if (
            Conf.SAVE_LIMIT_PER
            and Conf.SAVE_LIMIT_PER in {"group", "name", "func"}
            and Conf.SAVE_LIMIT_PER in task
        ):
            value = task[Conf.SAVE_LIMIT_PER]
            if Conf.SAVE_LIMIT_PER == "func":
                value = get_func_repr(value)
            filters[Conf.SAVE_LIMIT_PER] = value

        # check if we should clean the success tasks
        if Conf.SAVE_LIMIT > 0:
            with db.transaction.atomic(using=db.router.db_for_write(Success)):
                success_tasks_qs = Success.objects.filter(**filters)
                success_tasks_pks = [
                    success_task.pk
                    for success_task in success_tasks_qs.select_for_update()
                ]
                if task["success"] and len(success_tasks_pks) >= Conf.SAVE_LIMIT:
                    success_tasks_qs.last().delete()  # type: ignore

        # check if this task has previous results
        try:
            task_obj = Task.objects.get(id=task["id"], name=task["name"])
            # only update the result if it hasn't succeeded yet
            if not task_obj.success:
                task_obj.stopped = task["stopped"]
                task_obj.result = task["result"]
                task_obj.success = task["success"]
                task_obj.attempt_count = task_obj.attempt_count + 1
                task_obj.save()

        except Task.DoesNotExist:
            # convert func to string
            func = get_func_repr(task["func"])
            task_obj = Task.objects.create(
                id=task["id"],
                name=task["name"],
                func=func,
                hook=task.get("hook"),
                args=task["args"],
                kwargs=task["kwargs"],
                cluster=task.get("cluster"),
                started=task["started"],
                stopped=task["stopped"],
                result=task["result"],
                group=task.get("group"),
                success=task["success"],
                attempt_count=1,
            )

        if (
            Conf.MAX_ATTEMPTS > 0
            and task_obj.attempt_count >= Conf.MAX_ATTEMPTS
            and task.get("ack_id")
        ):
            broker.acknowledge(task["ack_id"])

    except Exception:
        logger.exception("Could not save task result")


def save_cached(task, broker: Broker):
    task_key = f"{broker.list_key}:{task['id']}"
    timeout = task["cached"]
    if timeout is True:
        timeout = None
    try:
        group = task.get("group", None)
        iter_count = task.get("iter_count", 0)
        # if it's a group append to the group list
        if group:
            group_key = f"{broker.list_key}:{group}:keys"
            group_list = broker.cache.get(group_key) or []
            # if it's an iter group, check if we are ready
            if iter_count and len(group_list) == iter_count - 1:
                group_args = f"{broker.list_key}:{group}:args"
                # collate the results into a Task result
                results = [
                    SignedPackage.loads(broker.cache.get(k))["result"]
                    for k in group_list
                ]
                results.append(task["result"])
                task["result"] = results
                task["id"] = group
                task["args"] = SignedPackage.loads(broker.cache.get(group_args))
                task.pop("iter_count", None)
                task.pop("group", None)
                if task.get("iter_cached", None):
                    task["cached"] = task.pop("iter_cached", None)
                    save_cached(task, broker=broker)
                else:
                    save_task(task, broker)
                broker.cache.delete_many(group_list)
                broker.cache.delete_many([group_key, group_args])
                return
            # save the group list
            group_list.append(task_key)
            broker.cache.set(group_key, group_list, timeout)
            # async_task next in a chain
            if task.get("chain", None):
                drop_unknown_chain_options(task)
                # Mirror save_task: paired pre/post signals around chain
                # progression so observers see this branch too (used by cached
                # groups that nest a chain).
                pre_chain_progress.send(sender="django_q", task=task)
                try:
                    async_chain(
                        task["chain"],
                        group=group,
                        cached=task["cached"],
                        sync=task.get("sync", False),
                        broker=broker,
                    )
                finally:
                    post_chain_progress.send(sender="django_q", task=task)
        # save the task
        broker.cache.set(task_key, SignedPackage.dumps(task), timeout)
    except Exception:
        logger.exception("Could not save task result")
        return
    if task.get("hook"):
        # outside, an error would end the monitor before the task leaves the queue
        try:
            call_cached_hook(task)
        except Exception:
            logger.exception("Could not call the hook of a cached task")


def call_cached_hook(task):
    """
    Call the hook of a task that is only in the cache. The one of any other is called
    when the task is saved to the database.
    """
    if not task.get("sync", False):
        close_old_django_connections()
    call_hook(
        sender=Task,
        instance=Task(
            id=task["id"],
            name=task["name"],
            func=get_func_repr(task["func"]),
            hook=task["hook"],
            args=task["args"],
            kwargs=task["kwargs"],
            cluster=task.get("cluster"),
            started=task["started"],
            stopped=task["stopped"],
            result=task["result"],
            group=task.get("group"),
            success=task["success"],
        ),
    )
