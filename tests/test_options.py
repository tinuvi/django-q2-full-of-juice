from datetime import timedelta
from multiprocessing import Event, Value
from time import monotonic
from unittest.mock import patch

from django.test import TransactionTestCase
from django.utils import timezone

from django_q.brokers import get_broker
from django_q.conf import Conf
from django_q.models import OrmQ, Schedule, Success
from django_q.monitor import monitor, save_cached, save_task
from django_q.pusher import pusher
from django_q.queues import Queue
from django_q.scheduler import scheduler
from django_q.signals import post_enqueue, pre_enqueue
from django_q.signing import SignedPackage
from django_q.tasks import (
    AsyncTask,
    Chain,
    Iter,
    async_chain,
    async_iter,
    async_task,
    fetch_group_cached,
    result,
    result_group_cached,
    schedule,
)
from django_q.worker import worker

CALLS = []


def calls_recorder(name):
    CALLS.append(name)


def fails_the_first_time(name):
    CALLS.append(name)
    if CALLS.count(name) == 1:
        raise RuntimeError("try again")


def run_the_queue(cluster=None):
    """What is in the queue goes through a worker and the monitor, once."""
    broker = get_broker(cluster)
    task_queue, result_queue, stop = Queue(), Queue(), Event()
    stop.set()
    pusher(task_queue, stop, broker=broker)
    task_queue.put("STOP")
    worker(task_queue, result_queue, Value("f", -1))
    result_queue.put("STOP")
    monitor(result_queue, broker=broker)


def queued():
    """The packages in the queue, oldest first."""
    return [SignedPackage.loads(q.payload) for q in OrmQ.objects.order_by("pk")]


class AsyncTaskOptionsTests(TransactionTestCase):
    def test_the_dictionary_of_the_caller_is_left_as_it_was(self):
        q_options = {"task_name": "nightly", "timeout": 30}

        async_task("math.floor", 1.5, q_options=q_options)
        async_task("math.floor", 2.5, q_options=q_options)

        self.assertEqual(q_options, {"task_name": "nightly", "timeout": 30})
        self.assertEqual([task["name"] for task in queued()], ["nightly", "nightly"])


class ChainOfUnsavedTasksTests(TransactionTestCase):
    def test_the_chain_goes_on_after_a_link_with_save_false(self):
        chain = Chain(sync=True)
        chain.append("math.floor", 1.5, save=False)
        chain.append("math.floor", 2.5)

        chain.run()

        self.assertEqual([task.result for task in Success.objects.all()], [2])

    def test_a_chain_given_to_async_task_does_not_need_a_group(self):
        # nothing in the monitor contains an error of the next link
        async_task(
            "math.floor", 1.5, chain=[("math.floor", (2.5,))], save=False, sync=True
        )

        self.assertEqual([task.result for task in Success.objects.all()], [2])

    def test_a_cached_chain_given_to_async_task_does_not_need_sync(self):
        async_task(
            "math.floor", 1.5, chain=[("math.floor", (2.5,))], cached=30, group="a"
        )
        with self.assertNoLogs("django-q", "ERROR"):
            run_the_queue()
        (link,) = queued()
        self.assertEqual((link["args"], link["cached"]), ((2.5,), 30))

    def test_the_chain_goes_on_when_no_success_is_saved(self):
        calls = []
        chain = Chain(sync=True)
        chain.append(calls_recorder, "first")
        chain.append(calls_recorder, "second")

        with (
            patch.object(Conf, "SAVE_LIMIT", -1),
            patch(f"{__name__}.CALLS", calls),
        ):
            chain.run()

        self.assertEqual(calls, ["first", "second"])
        self.assertFalse(Success.objects.exists())

    def test_a_retry_does_not_queue_the_next_link_again(self):
        for label, options, limit in (
            ("save=False", {"save": False}, Conf.SAVE_LIMIT),
            ("save_limit", {}, -1),
        ):
            calls = []
            with (
                self.subTest(label),
                patch.object(Conf, "SAVE_LIMIT", limit),
                patch.object(Conf, "RETRY", -1),
                patch(f"{__name__}.CALLS", calls),
            ):
                chain = Chain()
                chain.append(fails_the_first_time, "first", **options)
                chain.append(calls_recorder, "second")
                chain.run()
                run_the_queue()
                # the failure already moved the chain
                self.assertEqual(calls, ["first"])
                self.assertEqual(queued()[-1]["args"], ("second",))
                while OrmQ.objects.exists():
                    self.assertLess(len(calls), 10)
                    run_the_queue()

                self.assertEqual(sorted(calls), ["first", "first", "second"])


class CachedGroupOfAnotherClusterTests(TransactionTestCase):
    def test_the_count_looks_at_the_same_cluster(self):
        broker = get_broker("long")
        broker.cache.clear()
        for number in (1.5, 2.5):
            async_task("math.floor", number, group="g", cluster="long", cached=60)
            run_the_queue("long")

        for read in (result_group_cached, fetch_group_cached):
            with self.subTest(read.__name__):
                start = monotonic()

                found = read("g", count=2, wait=6000, broker=broker)

                self.assertEqual(len(found), 2)
                self.assertLess(monotonic() - start, 3)


class ClusterOfAChainTests(TransactionTestCase):
    def assert_runs_on(self, *clusters):
        for cluster in clusters:
            self.assertEqual([q.key for q in OrmQ.objects.all()], [cluster])
            run_the_queue(cluster)
        self.assertFalse(OrmQ.objects.exists())
        self.assertEqual(Success.objects.count(), len(clusters))

    def test_each_link_goes_to_the_cluster_it_names(self):
        async_chain(
            [
                ("math.floor", (1.5,), {"cluster": "long"}),
                ("math.floor", (2.5,), {"q_options": {"cluster": "short"}}),
                ("math.floor", (3.5,), {"cluster": "long"}),
            ]
        )

        self.assert_runs_on("long", "short", "long")

    def test_a_link_without_a_cluster_follows_the_one_before(self):
        chain = Chain()
        chain.append("math.floor", 1.5)
        chain.append("math.floor", 2.5, cluster="long")
        chain.append("math.floor", 3.5)

        chain.run()

        self.assert_runs_on(Conf.CLUSTER_NAME, "long", "long")

    def test_a_cached_link_without_a_cluster_follows_the_one_before(self):
        async_chain(
            [("math.floor", (1.5,), {"cluster": "long"}), ("math.floor", (2.5,))],
            cached=60,
        )

        run_the_queue("long")

        self.assertEqual(OrmQ.objects.get().key, "long")

    def test_a_link_wins_over_the_broker_of_the_chain(self):
        chain = Chain(broker=get_broker("long"))
        chain.append("math.floor", 1.5)
        chain.append("math.floor", 2.5, cluster="short")

        chain.run()

        self.assert_runs_on("long", "short")

    def test_q_options_wins_and_leaves_the_same_keyword_to_the_function(self):
        options = {"cluster": "long"}
        async_chain([("math.floor", (1.5,), {"q_options": options, "cluster": "mine"})])

        self.assertEqual(OrmQ.objects.get().key, "long")
        (task,) = queued()
        self.assertEqual(task["kwargs"], {"cluster": "mine"})


class ClusterOfAnIterTests(TransactionTestCase):
    def test_it_runs_on_the_cluster_it_names(self):
        ways = {
            "keyword": lambda args: async_iter("math.floor", args, cluster="long"),
            "q_options": lambda args: async_iter(
                "math.floor", args, q_options={"cluster": "long"}
            ),
            "Iter": lambda args: Iter(
                "math.floor", args, kwargs={"cluster": "long"}
            ).run(),
            "Iter with q_options": lambda args: Iter(
                "math.floor", args, kwargs={"q_options": {"cluster": "long"}}
            ).run(),
        }
        for name, enqueue in ways.items():
            with self.subTest(name):
                group = enqueue([1.5, 2.5])

                keys = [q.key for q in OrmQ.objects.all()]
                self.assertEqual(keys, ["long", "long"])
                for _ in keys:
                    run_the_queue("long")
                self.assertCountEqual(result(group), [1, 2])

    def test_in_sync_mode(self):
        # nothing goes to a cluster, and the monitor is the one of the default
        options = {"cluster": "long", "sync": True}
        for name, enqueue in {
            "keyword": lambda: async_iter("math.floor", [1.5, 2.5], **options),
            "q_options": lambda: async_iter(
                "math.floor", [1.5, 2.5], q_options=options
            ),
            "broker": lambda: async_iter(
                "math.floor", [1.5, 2.5], broker=get_broker("long"), sync=True
            ),
            "Iter": lambda: Iter(
                "math.floor", [1.5, 2.5], kwargs={"cluster": "long"}, sync=True
            ).run(),
        }.items():
            with self.subTest(name):
                self.assertEqual(result(enqueue()), [1, 2])
        with self.subTest("setting"), patch.object(Conf, "SYNC", True):
            group = async_iter("math.floor", [1.5, 2.5], cluster="long")
            self.assertEqual(result(group), [1, 2])
        with self.subTest("cached"):
            group = async_iter("math.floor", [1.5, 2.5], cached=60, **options)
            self.assertEqual(result(group, cached=True), [1, 2])

    def test_the_broker_wins(self):
        # as in async_task
        given = {"broker": get_broker("mine"), "cluster": "long"}

        async_iter("math.floor", [1.5], **given)
        Iter(
            "math.floor", [1.5], broker=given["broker"], kwargs={"cluster": "long"}
        ).run()

        self.assertEqual([q.key for q in OrmQ.objects.all()], ["mine", "mine"])


class IterOptionsTests(TransactionTestCase):
    def test_the_function_gets_its_keyword_arguments_next_to_q_options(self):
        q_options = {"timeout": 9, "group": "ignored", "hook": "hooks.ignored"}
        given = q_options.copy()

        group = async_iter("math.pow", [(1, 2), 3], q_options=q_options, factor=3)

        first, second = queued()
        self.assertEqual((first["args"], second["args"]), ((1, 2), (3,)))
        for task in (first, second):
            self.assertEqual(task["kwargs"], {"factor": 3})
            self.assertEqual(task["timeout"], 9)
            self.assertEqual(task["group"], group)
            self.assertEqual(task["iter_count"], 2)
            self.assertNotIn("hook", task)
        self.assertEqual(q_options, given)

    def test_options_and_arguments_as_keywords(self):
        async_iter("math.pow", [1], timeout=9, cached=60, task_name="power", factor=3)

        (task,) = queued()
        self.assertEqual(task["kwargs"], {"factor": 3})
        self.assertEqual((task["name"], task["timeout"]), ("power", 9))
        self.assertEqual((task["cached"], task["iter_cached"]), (True, 60))

    def test_q_options_wins_and_leaves_the_same_keyword_to_the_function(self):
        async_iter("math.pow", [1], q_options={"timeout": 9}, timeout="of the function")

        (task,) = queued()
        self.assertEqual(task["timeout"], 9)
        self.assertEqual(task["kwargs"], {"timeout": "of the function"})

    def test_a_hook_is_ignored_wherever_it_comes_from(self):
        hook = "hooks.ignored"
        for q_options in (None, {"timeout": 9}, {"timeout": 9, "hook": hook}):
            with self.subTest(q_options):
                OrmQ.objects.all().delete()
                async_iter("math.floor", [1], q_options=q_options, hook=hook)
                (task,) = queued()
                self.assertNotIn("hook", task)
                self.assertEqual(task["kwargs"], {})

    def test_no_broker_is_the_default_one(self):
        async_iter("math.floor", [1], broker=None)
        async_iter("math.floor", [1], q_options={"timeout": 9}, broker=None)
        async_iter("math.floor", [1], q_options={"broker": None})
        self.assertEqual(len(queued()), 3)

    def test_a_broker_in_both_places(self):
        mine, other = get_broker("mine"), get_broker("other")
        for given, key in ((None, "other"), (mine, "mine")):
            with self.subTest(given):
                OrmQ.objects.all().delete()
                async_iter("math.floor", [1], q_options={"broker": given}, broker=other)
                (task,) = queued()
                self.assertEqual(task["kwargs"], {})
                self.assertEqual(OrmQ.objects.get().key, key)

    def test_the_options_of_iter_never_reach_the_function(self):
        given = {"cached": 30, "sync": True, "broker": None, "factor": 3}
        for q_options in ({}, {"q_options": {"timeout": 9}}):
            with self.subTest(q_options):
                OrmQ.objects.all().delete()
                kwargs = {**given, **q_options}

                Iter("math.pow", [1], kwargs=kwargs, cached=60, sync=False).run()

                (task,) = queued()
                self.assertEqual(task["kwargs"], {"factor": 3})
                # those of the constructor win
                self.assertEqual((task["iter_cached"], task["sync"]), (60, False))
                self.assertEqual(kwargs, {**given, **q_options})

    def test_iter_keeps_its_own_options_next_to_q_options(self):
        kwargs = {"q_options": {"timeout": 9, "cached": 30}, "factor": 3}

        Iter("math.pow", [1], kwargs=kwargs, cached=60).run()
        Iter("math.pow", [1], kwargs={"q_options": {"timeout": 9}}, cached=60).run()
        Iter("math.pow", [1], kwargs={"factor": 3}, cached=60).run()

        first, second, third = queued()
        # q_options wins here too
        self.assertEqual((first["iter_cached"], first["timeout"]), (30, 9))
        self.assertEqual(first["kwargs"], {"factor": 3})
        self.assertEqual((second["iter_cached"], second["kwargs"]), (60, {}))
        self.assertEqual(third["iter_cached"], 60)
        self.assertEqual(third["kwargs"], {"factor": 3})
        self.assertEqual(
            kwargs, {"q_options": {"timeout": 9, "cached": 30}, "factor": 3}
        )


class UnknownOptionsTests(TransactionTestCase):
    TYPO = {"timout": 30, "group": "math"}

    def assert_refused(self, call, *args, **kwargs):
        with self.assertRaises(TypeError) as raised:
            call(*args, **kwargs)
        message = str(raised.exception)
        self.assertIn("'timout'", message)
        # says what is accepted, not what was given
        self.assertIn("timeout", message)
        self.assertNotIn("30", message)
        self.assertFalse(OrmQ.objects.exists())
        self.assertFalse(Schedule.objects.exists())

    def test_every_way_to_create_a_task_refuses(self):
        link = ("math.floor", (1.5,), {"q_options": self.TYPO})
        chain = Chain()
        chain.append("math.floor", 1.5, q_options=self.TYPO)
        for label, call, args, kwargs in (
            ("async_task", async_task, ("math.floor", 1.5), {"q_options": self.TYPO}),
            ("schedule", schedule, ("math.floor", 1.5), {"q_options": self.TYPO}),
            ("async_iter", async_iter, ("math.floor", [1]), {"q_options": self.TYPO}),
            ("async_chain", async_chain, ([link],), {}),
            (
                "AsyncTask",
                AsyncTask("math.floor", 1.5, q_options=self.TYPO).run,
                (),
                {},
            ),
            (
                "Iter",
                Iter("math.floor", [1], kwargs={"q_options": self.TYPO}).run,
                (),
                {},
            ),
            ("Chain", chain.run, (), {}),
        ):
            with self.subTest(label):
                self.assert_refused(call, *args, **kwargs)

    def test_a_chain_is_refused_for_its_last_link_and_left_as_it_was(self):
        chain = [
            "math.floor",
            ("math.floor", (1.5,)),
            ("math.floor", (2.5,), {"q_options": self.TYPO}),
        ]

        self.assert_refused(async_chain, chain)

        self.assertEqual(len(chain), 3)

    def test_async_iter_refuses_before_it_touches_the_cache(self):
        broker = get_broker()
        with patch.object(broker, "cache") as cache:
            self.assert_refused(
                async_iter, "math.floor", [], broker=broker, q_options=self.TYPO
            )
        cache.set.assert_not_called()

    def test_no_signal_is_sent_for_a_refused_task(self):
        sent = []

        def receiver(sender, **kwargs):
            sent.append(sender)

        for signal in (pre_enqueue, post_enqueue):
            signal.connect(receiver)
            self.addCleanup(signal.disconnect, receiver)

        self.assert_refused(async_task, "math.floor", 1.5, q_options=self.TYPO)

        self.assertEqual(sent, [])

    def test_a_keyword_that_is_not_an_option_belongs_to_the_function(self):
        async_task("math.floor", 1.5, timout=30, broker_name="mine")
        self.assertEqual(queued()[0]["kwargs"], {"timout": 30, "broker_name": "mine"})

    def test_broker_name_is_an_option_of_schedules_only(self):
        schedule("math.floor", 1.5, q_options={"broker_name": "other"})
        with self.assertRaisesMessage(TypeError, "'broker_name'"):
            async_task("math.floor", 1.5, q_options={"broker_name": "other"})

    def test_a_schedule_can_not_store_a_broker(self):
        with self.assertRaisesMessage(TypeError, "unexpected key: 'broker'"):
            schedule("math.floor", 1.5, q_options={"broker": get_broker()})
        self.assertFalse(Schedule.objects.exists())

    def test_what_is_not_a_dictionary_is_refused_without_its_content(self):
        for q_options in ([("timeout", "secret")], "secret", {"secret"}):
            for call in (async_task, schedule):
                with (
                    self.subTest(q_options, call=call.__name__),
                    self.assertRaises(TypeError) as raised,
                ):
                    call("math.floor", 1.5, q_options=q_options)
                message = str(raised.exception)
                self.assertIn(f"not {type(q_options).__name__}", message)
                self.assertNotIn("secret", message)

    def test_async_task_class_without_q_options(self):
        task = AsyncTask("math.floor", 1.5, q_options=None, group="numbers", sync=True)
        task.run()
        self.assertEqual(task.group, "numbers")
        self.assertEqual(task.result(), 1)
        task.sync = False
        task.run()
        self.assertEqual(len(queued()), 1)

    def test_no_q_options_at_all(self):
        async_task("math.floor", 1.5, q_options=None)
        async_iter("math.floor", [1.5], q_options=None)
        schedule("math.floor", 1.5, q_options=None)
        with self.assertNoLogs("django-q", "WARNING"):
            scheduler(broker=get_broker())
        self.assertEqual([task["kwargs"] for task in queued()], [{}, {}, {}])


class StoredUnknownOptionsTests(TransactionTestCase):
    """What was stored before the refusal goes on, with a warning."""

    def due(self, **fields):
        return Schedule.objects.create(
            func="math.floor",
            args="1.5",
            next_run=timezone.now() - timedelta(minutes=1),
            **fields,
        )

    def test_a_schedule_fires_and_warns(self):
        self.due(name="nightly", kwargs="q_options={'timout': 30, 'timeout': 9}")

        with self.assertLogs("django-q", "WARNING") as logs:
            scheduler(broker=get_broker())

        (task,) = queued()
        self.assertEqual((task["timeout"], task["group"]), (9, "nightly"))
        self.assertNotIn("timout", task)
        self.assertEqual(task["kwargs"], {})
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in logs.records],
            [
                (
                    "WARNING",
                    "Ignored an unexpected key in the q_options of "
                    "schedule [nightly]: 'timout'",
                )
            ],
        )

    def test_a_schedule_with_a_broker_fires_and_warns(self):
        self.due(name="nightly", kwargs="q_options={'broker': 'mine', 'timeout': 9}")

        with self.assertLogs("django-q", "WARNING") as logs:
            scheduler(broker=get_broker())

        self.assertEqual(queued()[0]["timeout"], 9)
        self.assertIn("schedule [nightly]: 'broker'", logs.output[0])

    def test_a_schedule_with_a_cluster_and_a_broker_name_fires(self):
        # broker_name is not an option of async_task and must not get there
        self.due(cluster=Conf.CLUSTER_NAME, kwargs="q_options={'broker_name': 'other'}")

        with self.assertNoLogs("django-q", "WARNING"):
            scheduler(broker=get_broker())

        self.assertEqual(queued()[0]["cluster"], Conf.CLUSTER_NAME)

    def test_the_monitor_queues_the_next_link_of_a_chain_and_warns(self):
        for save, cached in ((save_task, False), (save_cached, True)):
            with self.subTest(save.__name__):
                OrmQ.objects.all().delete()
                task = {
                    "id": "a" * 32,
                    "name": "first",
                    "func": "math.floor",
                    "args": (1.5,),
                    "kwargs": {},
                    "started": timezone.now(),
                    "stopped": timezone.now(),
                    "result": 1,
                    "success": True,
                    "group": "numbers",
                    "cached": cached,
                    "sync": False,
                    "chain": [
                        ("math.floor", (2.5,), {"q_options": {"timout": 1}}),
                        "math.floor",
                        ("math.floor", (3.5,), {"q_options": {"savee": True}}),
                    ],
                }

                with self.assertLogs("django-q", "WARNING") as logs:
                    save(task, get_broker())

                (link,) = queued()
                self.assertEqual((link["args"], link["kwargs"]), ((2.5,), {}))
                self.assertEqual(len(link["chain"]), 2)
                self.assertEqual(
                    [r.getMessage() for r in logs.records],
                    [
                        "Ignored an unexpected key in the q_options of "
                        "chain [numbers]: 'timout'",
                        "Ignored an unexpected key in the q_options of "
                        "chain [numbers]: 'savee'",
                    ],
                )
