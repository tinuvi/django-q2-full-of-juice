import time
from copy import deepcopy
from multiprocessing import Event, Value
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings

from django_q.brokers import get_broker
from django_q.conf import Conf
from django_q.models import OrmQ, Schedule, Task
from django_q.monitor import monitor
from django_q.pusher import pusher
from django_q.queues import Queue
from django_q.tasks import (
    AsyncTask,
    Chain,
    Iter,
    async_chain,
    async_iter,
    async_task,
    count_group,
    delete_cached,
    delete_group,
    fetch,
    fetch_group,
    result,
    result_group,
)
from django_q.worker import worker

HOOKED = []
CALLS = []


def _sleeping_func(_):
    time.sleep(1)


def run_the_queue():
    """The next task in the queue goes through a worker and the monitor."""
    task_queue, result_queue, stop = Queue(), Queue(), Event()
    stop.set()
    pusher(task_queue, stop)
    task_queue.put("STOP")
    worker(task_queue, result_queue, Value("f", -1))
    result_queue.put("STOP")
    monitor(result_queue)


def _saving_hook(task):
    HOOKED.append(task)
    # or it would be called again
    task.hook = None
    task.save()


def _hook(task):
    # the database, as a hook would
    HOOKED.append((task, Task.objects.count()))


def _recording_hook(task):
    CALLS.append("hook")


def _failing_hook(task):
    raise RuntimeError("the hook failed")


class CachedTests(TransactionTestCase):
    def setUp(self):
        self.broker = get_broker()

    def test_cached(self):
        broker = self.broker
        broker.purge_queue()
        broker.cache.clear()
        group = "cache_test"
        # queue the tests
        task_id = async_task("math.copysign", 1, -1, cached=True, broker=broker)
        async_task("math.copysign", 1, -1, cached=True, broker=broker, group=group)
        async_task("math.copysign", 1, -1, cached=True, broker=broker, group=group)
        async_task("math.copysign", 1, -1, cached=True, broker=broker, group=group)
        async_task("math.copysign", 1, -1, cached=True, broker=broker, group=group)
        async_task("math.copysign", 1, -1, cached=True, broker=broker, group=group)
        async_task("math.popysign", 1, -1, cached=True, broker=broker, group=group)
        iter_id = async_iter("math.floor", [i for i in range(10)], cached=True)
        # test wait on cache
        # test wait timeout
        self.assertIsNone(result(task_id, wait=10, cached=True))
        self.assertIsNone(fetch(task_id, wait=10, cached=True))
        self.assertIsNone(result_group(group, wait=10, cached=True))
        self.assertIsNone(result_group(group, count=2, wait=10, cached=True))
        self.assertIsNone(fetch_group(group, wait=10, cached=True))
        self.assertIsNone(fetch_group(group, count=2, wait=10, cached=True))
        # run a single inline cluster
        task_count = 17
        self.assertEqual(broker.queue_size(), task_count)
        task_queue = Queue()
        stop_event = Event()
        stop_event.set()
        for _ in range(task_count):
            pusher(task_queue, stop_event, broker=broker)
        self.assertEqual(broker.queue_size(), 0)
        self.assertEqual(task_queue.qsize(), task_count)
        task_queue.put("STOP")
        result_queue = Queue()
        worker(task_queue, result_queue, Value("f", -1))
        self.assertEqual(result_queue.qsize(), task_count)
        result_queue.put("STOP")
        monitor(result_queue)
        self.assertEqual(result_queue.qsize(), 0)
        # assert results
        self.assertEqual(result(task_id, wait=500, cached=True), -1)
        self.assertEqual(fetch(task_id, wait=500, cached=True).result, -1)
        # make sure it's not in the db backend
        self.assertIsNone(fetch(task_id))
        # assert group
        self.assertEqual(count_group(group, cached=True), 6)
        self.assertEqual(count_group(group, cached=True, failures=True), 1)
        self.assertEqual(result_group(group, cached=True), [-1, -1, -1, -1, -1])
        self.assertEqual(len(result_group(group, cached=True, failures=True)), 6)
        self.assertEqual(len(fetch_group(group, cached=True)), 6)
        self.assertEqual(len(fetch_group(group, cached=True, failures=False)), 5)
        delete_group(group, cached=True)
        self.assertIsNone(count_group(group, cached=True))
        delete_cached(task_id)
        self.assertIsNone(result(task_id, cached=True))
        self.assertIsNone(fetch(task_id, cached=True))
        # iter cached
        self.assertIsNone(result(iter_id))
        self.assertIsNotNone(result(iter_id, cached=True))
        broker.cache.clear()

    def test_iter(self):
        broker = self.broker
        broker.purge_queue()
        broker.cache.clear()
        it = [i for i in range(10)]
        it2 = [(1, -1), (2, -1), (3, -4), (5, 6)]
        it3 = (1, 2, 3, 4, 5)
        t = async_iter("math.floor", it, sync=True)
        t2 = async_iter("math.copysign", it2, sync=True)
        t3 = async_iter("math.floor", it3, sync=True)
        t4 = async_iter("math.floor", (1,), sync=True)
        result_t = result(t)
        self.assertIsNotNone(result_t)
        task_t = fetch(t)
        self.assertEqual(task_t.result, result_t)
        self.assertIsNotNone(result(t2))
        self.assertIsNotNone(result(t3))
        self.assertEqual(result(t4)[0], 1)
        # test iter class
        i = Iter("math.copysign", sync=True, cached=True)
        i.append(1, -1)
        i.append(2, -1)
        i.append(3, -4)
        i.append(5, 6)
        self.assertFalse(i.started)
        self.assertEqual(i.length(), 4)
        self.assertIsNotNone(i.run())
        self.assertEqual(len(i.result()), 4)
        self.assertEqual(len(i.fetch().result), 4)
        i.append(1, -7)
        self.assertIsNone(i.result())
        i.run()
        self.assertEqual(len(i.result()), 5)

    def test_iter_default_cache_timeout(self):
        """async_iter when it completes after the default Django cache timeout expires."""
        broker = self.broker
        cache_settings = deepcopy(self._cache_settings())
        cache_settings["default"]["TIMEOUT"] = 1
        with override_settings(CACHES=cache_settings):
            broker.purge_queue()
            broker.cache.clear()
            it = [i for i in range(2)]
            t = async_iter(_sleeping_func, it, sync=True)
            result_t = result(t)
            self.assertIsNotNone(result_t)

    def test_iter_over_a_queryset(self):
        for number in (1, 2):
            Schedule.objects.create(func=f"tests.tasks.{number}", repeats=number)
        schedules = Schedule.objects.order_by("-repeats")
        numbers = schedules.values_list("repeats", flat=True)
        for func, queryset, results in (
            ("operator.neg", numbers, [-2, -1]),
            ("builtins.str", schedules, ["tests.tasks.2", "tests.tasks.1"]),
        ):
            with self.subTest(func):
                task = fetch(async_iter(func, queryset, sync=True))

                self.assertEqual(task.result, results)
                self.assertEqual(task.args, list(queryset))

    @staticmethod
    def _cache_settings():
        from django.conf import settings

        return settings.CACHES

    def test_chain(self):
        broker = self.broker
        broker.purge_queue()
        broker.cache.clear()
        task_chain = Chain(sync=True)
        task_chain.append("math.floor", 1)
        task_chain.append("math.copysign", 1, -1)
        task_chain.append("math.floor", 2)
        self.assertEqual(task_chain.length(), 3)
        self.assertIsNone(task_chain.current())
        task_chain.run()
        r = task_chain.result(wait=1000)
        self.assertEqual(task_chain.current(), task_chain.length())
        self.assertEqual(len(r), task_chain.length())
        t = task_chain.fetch()
        self.assertEqual(len(t), task_chain.length())
        task_chain.cached = True
        task_chain.append("math.floor", 3)
        self.assertEqual(task_chain.length(), 4)
        task_chain.run()
        r = task_chain.result(wait=1000)
        self.assertEqual(task_chain.current(), task_chain.length())
        self.assertEqual(len(r), task_chain.length())
        t = task_chain.fetch()
        self.assertEqual(len(t), task_chain.length())
        # test single
        rid = async_chain(
            ["tests.tasks.hello", "tests.tasks.hello"],
            sync=True,
            cached=True,
        )
        self.assertEqual(result_group(rid, cached=True), ["hello", "hello"])

    def test_asynctask_class(self):
        broker = self.broker
        broker.purge_queue()
        broker.cache.clear()
        a = AsyncTask("math.copysign")
        self.assertEqual(a.func, "math.copysign")
        a.args = (1, -1)
        self.assertFalse(a.started)
        a.cached = True
        self.assertTrue(a.cached)
        a.sync = True
        self.assertTrue(a.sync)
        a.broker = broker
        self.assertEqual(a.broker, broker)
        a.run()
        self.assertEqual(a.result(), -1)
        self.assertEqual(a.fetch().result, -1)
        # again with kwargs
        a = AsyncTask("math.copysign", 1, -1, cached=True, sync=True, broker=broker)
        a.run()
        self.assertEqual(a.result(), -1)
        # with q_options
        a = AsyncTask(
            "math.copysign",
            1,
            -1,
            q_options={"cached": True, "sync": False, "broker": broker},
        )
        self.assertFalse(a.sync)
        a.sync = True
        self.assertTrue(a.kwargs["q_options"]["sync"])
        a.run()
        self.assertEqual(a.result(), -1)
        a.group = "async_class_test"
        self.assertEqual(a.group, "async_class_test")
        a.save = False
        self.assertFalse(a.save)
        a.hook = "djq.tests.tasks.hello"
        self.assertEqual(a.hook, "djq.tests.tasks.hello")
        self.assertFalse(a.started)
        a.run()
        self.assertEqual(a.result_group(), [-1])
        self.assertEqual(a.fetch_group(), [a.fetch()])
        # global overrides
        with patch.object(Conf, "SYNC", True), patch.object(Conf, "CACHED", True):
            a = AsyncTask("math.floor", 1.5)
            a.run()
            self.assertEqual(a.result(), 1)


class QuerysetAsAResultTests(TransactionTestCase):
    def setUp(self):
        get_broker().cache.clear()

    def test_it_is_saved_as_a_list(self):
        self.assertEqual(self.returned_by("tests.tasks.schedules"), [])
        for number in (1, 2):
            Schedule.objects.create(func="math.floor", repeats=number)
        found = list(Schedule.objects.order_by("-repeats"))

        self.assertEqual(self.returned_by("tests.tasks.schedules"), found)
        self.assertEqual(self.returned_by("tests.tasks.schedules", "repeats"), [2, 1])
        self.assertEqual(
            self.returned_by("tests.tasks.schedules", "repeats", "func"),
            [(2, "math.floor"), (1, "math.floor")],
        )

    def returned_by(self, func, *args):
        task = fetch(async_task(func, *args, sync=True))
        self.assertTrue(task.success)
        self.assertIs(type(task.result), list)
        return task.result

    def test_its_query_is_part_of_the_task(self):
        # it used to run when the result was handed over: nobody saw the failure
        for func, options, error in (
            ("tests.tasks.a_queryset_that_fails", {}, "no_such_column"),
            ("tests.tasks.a_slow_queryset", {"timeout": 1}, "maximum timeout value"),
        ):
            with self.subTest(func):
                task_id = async_task(func, **options)

                run_the_queue()

                task = fetch(task_id)
                self.assertFalse(task.success)
                self.assertIn(error, task.result)
                OrmQ.objects.all().delete()

    def test_the_one_of_a_cached_task_is_still_a_queryset(self):
        Schedule.objects.create(func="math.floor", repeats=3)
        task_id = async_task("tests.tasks.schedules", cached=30, sync=True)

        self.assertEqual(result(task_id, cached=True).get().repeats, 3)

    def test_in_a_later_attempt(self):
        Schedule.objects.create(func="math.floor", repeats=3)
        func = "tests.tasks.fails_the_first_time_and_then_returns_a_queryset"
        with patch.object(Conf, "RETRY", 0):
            task_id = async_task(func)
            for success in (False, True):
                run_the_queue()
                self.assertEqual(fetch(task_id).success, success)

        self.assertEqual(result(task_id), [3])

    def test_a_cached_task_that_is_saved_later(self):
        Schedule.objects.create(func="math.floor", repeats=3)
        task_id = async_task("tests.tasks.schedules", "repeats", cached=30, sync=True)

        fetch(task_id, cached=True).save()

        self.assertEqual(result(task_id), [3])

    def test_what_was_not_read_is_not_read_to_save(self):
        task_id = async_task("math.floor", 1.5, sync=True)
        task = Task.objects.only("name", "hook").get(id=task_id)
        task.name = "renamed"

        with self.assertNumQueries(1):
            task.save()

        self.assertEqual((fetch(task_id).name, result(task_id)), ("renamed", 1))


class HookOfACachedTaskTests(TransactionTestCase):
    HOOK = "tests.test_cached._hook"

    def setUp(self):
        get_broker().cache.clear()
        HOOKED.clear()

    def test_the_hook_gets_the_task(self):
        for hook in (self.HOOK, _hook):
            with self.subTest(hook):
                HOOKED.clear()
                task_id = async_task(
                    _sleeping_func, 0, cached=30, group="a", task_name="b", hook=hook
                )

                run_the_queue()

                ((task, saved),) = HOOKED
                self.assertEqual((task.id, task.name), (task_id, "b"))
                self.assertEqual(task.func, "tests.test_cached._sleeping_func")
                self.assertEqual((task.args, task.kwargs), ((0,), {}))
                self.assertEqual((task.hook, task.group), (hook, "a"))
                self.assertEqual(task.cluster, Conf.CLUSTER_NAME)
                self.assertEqual((task.success, task.result), (True, None))
                self.assertLess(task.started, task.stopped)
                # it is only in the cache
                self.assertEqual(saved, 0)
                self.assertTrue(fetch(task_id, cached=True).success)

    def test_the_hook_of_a_task_that_failed(self):
        async_task("tests.tasks.raise_exception", cached=True, hook=self.HOOK)

        run_the_queue()

        ((task, _),) = HOOKED
        self.assertFalse(task.success)
        self.assertIn("this is an exception!", task.result)

    def test_a_hook_that_fails_leaves_the_result(self):
        with self.assertLogs("django-q", "ERROR") as logs:
            task_id = async_task(
                "math.floor", 1.5, cached=True, hook=_failing_hook, sync=True
            )

        self.assertIn("the hook failed", logs.output[0])
        self.assertEqual(result(task_id, cached=True), 1)

    def test_a_hook_that_can_not_be_imported_leaves_the_monitor_alive(self):
        task_id = async_task("math.floor", 1.5, cached=True, hook="settings.of_a.hook")
        with patch("django_q.signals.importlib") as importlib:
            importlib.import_module.side_effect = KeyError("NOT_IN_THE_ENVIRONMENT")
            with self.assertLogs("django-q", "ERROR") as logs:
                run_the_queue()

        self.assertIn("NOT_IN_THE_ENVIRONMENT", logs.output[0])
        self.assertEqual(result(task_id, cached=True), 1)
        self.assertFalse(OrmQ.objects.exists())

    def test_a_hook_that_saves_the_task(self):
        task_id = async_task("math.floor", 1.5, cached=30, hook=_saving_hook)

        run_the_queue()

        self.assertEqual(len(HOOKED), 1)
        self.assertEqual(result(task_id), 1)

    def test_no_hook_without_a_result(self):
        cache = get_broker().cache
        with patch.object(type(cache), "set", side_effect=OSError("no space left")):
            with self.assertLogs("django-q", "ERROR"):
                async_task("math.floor", 1.5, cached=True, hook=self.HOOK, sync=True)

        self.assertEqual(HOOKED, [])

    def test_the_hook_does_not_get_an_old_connection(self):
        for sync, closed in ((False, 1), (True, 0)):
            with self.subTest(sync=sync):
                CALLS.clear()
                with patch(
                    "django_q.monitor.close_old_django_connections",
                    lambda: CALLS.append("closed"),
                ):
                    async_task(
                        "math.floor", 1.5, cached=True, sync=sync, hook=_recording_hook
                    )
                    if not sync:
                        run_the_queue()

                self.assertEqual(CALLS, ["closed"] * closed + ["hook"])
