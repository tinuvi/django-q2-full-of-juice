import importlib.util
import unittest
import warnings
from time import sleep
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings

import django_q.conf
from django_q.brokers import Broker, get_broker
from django_q.brokers.orm import ORM
from django_q.conf import Conf, check_removed_settings
from django_q.models import OrmQ, Schedule
from django_q.monitor import monitor
from django_q.queues import Queue
from django_q.signals import post_execute
from django_q.tasks import async_task

REMOVED_BROKER_SETTINGS = (
    "redis",
    "django_redis",
    "iron_mq",
    "sqs",
    "mongo",
    "mongo_db",
    "broker_class",
)


def load_conf():
    """
    Evaluates `django_q/conf.py` against the current settings, in a module of its
    own: the `Conf` the rest of the suite uses is left alone.
    """
    spec = importlib.util.spec_from_file_location(
        "django_q_conf_under_test", django_q.conf.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Conf


class OnlyBrokerTests(SimpleTestCase):
    # a broker opens a connection to the database of the queue
    databases = {"default"}

    def test_get_broker_returns_the_orm_broker_without_any_broker_setting(self):
        self.assertNotIn("orm", settings.Q_CLUSTER)

        broker = get_broker()

        self.assertIsInstance(broker, ORM)
        self.assertEqual(broker.list_key, Conf.CLUSTER_NAME)
        self.assertEqual(broker.info(), "ORM default")

    def test_get_broker_takes_the_name_of_the_queue(self):
        self.assertEqual(get_broker("another_queue").list_key, "another_queue")

    def test_queue_lives_in_the_default_database_unless_told_otherwise(self):
        with override_settings(Q_CLUSTER={"name": "no_broker_setting"}):
            self.assertEqual(load_conf().ORM, "default")
        with override_settings(Q_CLUSTER={"orm": None}):
            self.assertEqual(load_conf().ORM, "default")
        with override_settings(Q_CLUSTER={"orm": "queue"}):
            self.assertEqual(load_conf().ORM, "queue")

    def test_settings_of_the_removed_brokers_are_gone(self):
        for name in (
            "REDIS",
            "DJANGO_REDIS",
            "IRON_MQ",
            "SQS",
            "MONGO",
            "MONGO_DB",
            "BROKER_CLASS",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(Conf, name))

    def test_project_that_was_on_a_removed_broker_does_not_start(self):
        # the names are spelled out: dropping one from the library must fail here
        for name in REMOVED_BROKER_SETTINGS:
            with self.subTest(name=name):
                with override_settings(Q_CLUSTER={"name": "upgraded", name: "value"}):
                    with self.assertRaisesMessage(ImproperlyConfigured, name):
                        load_conf()

    def test_setting_that_used_to_win_over_orm_is_refused_next_to_it(self):
        cases = (
            {"broker_class": "myapp.brokers.Custom"},
            {"iron_mq": {"token": "x"}},
            {"sqs": {}},
        )
        for removed in cases:
            with self.subTest(removed=removed):
                with self.assertRaises(ImproperlyConfigured):
                    check_removed_settings({"orm": "default", **removed})

    def test_project_already_on_the_orm_broker_is_only_told_to_clean_up(self):
        cases = (
            {"redis": {"host": "127.0.0.1", "port": 6379, "db": 0}},
            {"django_redis": "default"},
            {"mongo": {"host": "127.0.0.1"}, "mongo_db": "queue"},
            # these never selected a broker with such values
            {"broker_class": None},
            {"iron_mq": None},
            {"sqs": None},
        )
        for removed in cases:
            with self.subTest(removed=removed):
                q_cluster = {"name": "on_orm", "orm": "default", **removed}
                with override_settings(Q_CLUSTER=q_cluster):
                    with self.assertWarnsRegex(UserWarning, "They are ignored") as w:
                        conf = load_conf()
                self.assertEqual(conf.ORM, "default")
                for name in removed:
                    self.assertIn(name, str(w.warning))

    def test_setting_of_a_removed_broker_in_the_selected_alt_cluster_is_refused(self):
        q_cluster = {
            "name": "main",
            "ALT_CLUSTERS": {"long": {"redis": {"host": "localhost"}}},
        }
        with (
            override_settings(Q_CLUSTER=q_cluster),
            patch.dict("os.environ", {"Q_CLUSTER_NAME": "long"}),
        ):
            with self.assertRaisesMessage(ImproperlyConfigured, "redis"):
                load_conf()

    def test_error_names_every_removed_setting_and_where_to_go(self):
        with self.assertRaises(ImproperlyConfigured) as raised:
            check_removed_settings(
                {"name": "upgraded", "sqs": {}, "broker_class": "x.Y", "retry": 60}
            )

        message = str(raised.exception)
        self.assertIn("sqs, broker_class", message)
        self.assertNotIn("retry", message)
        self.assertIn("Only the ORM broker is supported", message)
        self.assertIn("https://github.com/django-q2/django-q2", message)

    def test_settings_of_the_orm_broker_are_accepted_in_silence(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            check_removed_settings(
                {"name": "kept", "orm": "default", "poll": 1, "bulk": 5, "retry": 60}
            )
            check_removed_settings({"name": "no_broker_setting"})


class BrokerBaseTests(unittest.TestCase):
    def test_broker(self):
        broker = Broker()
        broker.enqueue("test")
        broker.dequeue()
        broker.queue_size()
        broker.lock_size()
        broker.purge_queue()
        broker.delete("id")
        broker.delete_queue()
        broker.acknowledge("test")
        broker.ping()
        broker.info()
        # stats, without what the clusters of other tests left behind
        broker.cache.delete(Conf.Q_STAT)
        self.assertIsNone(broker.get_stat("test_1"))
        broker.set_stat("test_1", "test", 3)
        self.assertEqual(broker.get_stat("test_1"), "test")
        self.assertEqual(broker.get_stats("test:*")[0], "test")
        # stats with no cache
        with patch.object(Conf, "CACHE", "not_configured"):
            broker.cache = broker.get_cache()
            self.assertIsNone(broker.get_stat("test_1"))
            broker.set_stat("test_1", "test", 3)
            self.assertIsNone(broker.get_stat("test_1"))
            self.assertIsNone(broker.get_stats("test:*"))

    def test_broker_set_stat_prunes_stale_master_list(self):
        # regression: set_stat should prune stale master-list entries on register
        broker = Broker()
        a_key = f"{Conf.Q_STAT}:A"
        b_key = f"{Conf.Q_STAT}:B"
        broker.cache.delete(Conf.Q_STAT)

        broker.set_stat(a_key, "state_a", 3)
        self.assertIn(a_key, broker.cache.get(Conf.Q_STAT))

        # Drop A's per-stat value to simulate a dead cluster whose TTL expired,
        # leaving the master-list entry as a stale reference.
        broker.cache.delete(a_key)
        self.assertIsNone(broker.get_stat(a_key))
        self.assertIn(a_key, broker.cache.get(Conf.Q_STAT))

        # Registering B should prune stale A from the master list.
        broker.set_stat(b_key, "state_b", 3)
        key_list = broker.cache.get(Conf.Q_STAT)
        self.assertNotIn(a_key, key_list)
        self.assertIn(b_key, key_list)
        self.assertEqual(broker.get_stat(b_key), "state_b")

    def test_a_cluster_that_is_gone_does_not_hide_the_next_one(self):
        broker = Broker()
        keys = [f"{Conf.Q_STAT}:{name}" for name in "ABC"]
        broker.cache.delete(Conf.Q_STAT)
        for key in keys:
            broker.set_stat(key, f"state of {key}", 3)
        broker.cache.delete(keys[0])

        stats = broker.get_stats(f"{Conf.Q_STAT}:*")

        self.assertEqual(stats, [f"state of {key}" for key in keys[1:]])

    def test_broker_set_stat_skips_master_list_write_on_repeat(self):
        # set_stat should only write the master list when membership changes
        broker = Broker()
        a_key = f"{Conf.Q_STAT}:A"
        broker.cache.delete(Conf.Q_STAT)

        writes = []
        orig_set = broker.cache.set

        def counting_set(key, value, timeout=None, **kw):
            if key == Conf.Q_STAT:
                writes.append(key)
            return orig_set(key, value, timeout, **kw)

        with patch.object(broker.cache, "set", counting_set):
            # First call adds a new entry, one master-list write expected
            broker.set_stat(a_key, "state_a", 3)
            self.assertEqual(len(writes), 1)

            # Subsequent calls for the same key must not rewrite the master list
            broker.set_stat(a_key, "state_a", 3)
            broker.set_stat(a_key, "state_a", 3)
            broker.set_stat(a_key, "state_a", 3)
            self.assertEqual(len(writes), 1)


class BrokerDBTests(TransactionTestCase):
    def test_orm(self):
        # no broker setting at all: the suite never sets `orm`
        self.assertNotIn("orm", settings.Q_CLUSTER)
        # check broker
        broker = get_broker(list_key="orm_test")
        self.assertIsInstance(broker, ORM)
        self.assertTrue(broker.ping())
        self.assertIsNotNone(broker.info())
        # clear before we start
        broker.delete_queue()
        # async_task
        broker.enqueue("test")
        self.assertEqual(broker.queue_size(), 1)
        # dequeue
        task = broker.dequeue()[0]
        self.assertEqual(task[1], "test")
        broker.acknowledge(task[0])
        self.assertEqual(broker.queue_size(), 0)
        # Retry test
        with patch.object(Conf, "RETRY", 1):
            broker.enqueue("test")
            self.assertEqual(broker.queue_size(), 1)
            broker.dequeue()
            self.assertEqual(broker.queue_size(), 0)
            sleep(1.5)
            self.assertEqual(broker.queue_size(), 1)
            task = broker.dequeue()[0]
            self.assertEqual(broker.queue_size(), 0)
            broker.acknowledge(task[0])
            sleep(1.5)
            self.assertEqual(broker.queue_size(), 0)
        # delete job
        task_id = broker.enqueue("test")
        broker.delete(task_id)
        self.assertIsNone(broker.dequeue())
        # fail
        task_id = broker.enqueue("test")
        broker.fail(task_id)
        # bulk test
        for _ in range(5):
            broker.enqueue("test")
        with patch.object(Conf, "BULK", 5):
            tasks = broker.dequeue()
            self.assertEqual(broker.lock_size(), Conf.BULK)
            for task in tasks:
                self.assertIsNotNone(task)
                broker.acknowledge(task[0])
            # test lock size
            self.assertEqual(broker.lock_size(), 0)
            # test duplicate acknowledge
            broker.acknowledge(task[0])
        # delete queue
        broker.enqueue("test")
        broker.enqueue("test")
        broker.delete_queue()
        self.assertEqual(broker.queue_size(), 0)


class TransactionalEnqueueTests(TransactionTestCase):
    def setUp(self):
        self.broker = get_broker("transactional_enqueue_test")

    def test_task_queued_in_a_transaction_that_rolls_back_was_never_queued(self):
        with self.assertRaisesMessage(RuntimeError, "undo"):
            with transaction.atomic():
                async_task("math.copysign", 1, -1, broker=self.broker)
                # part of the transaction of the caller
                self.assertEqual(self.broker.queue_size(), 1)
                raise RuntimeError("undo")

        self.assertEqual(self.broker.queue_size(), 0)
        self.assertFalse(OrmQ.objects.exists())

    def test_task_queued_in_a_transaction_is_delivered_after_the_commit(self):
        with transaction.atomic():
            task_id = async_task("math.copysign", 1, -1, broker=self.broker)

        self.assertEqual(self.broker.queue_size(), 1)
        ((ack_id, package),) = self.broker.dequeue()
        self.assertEqual(OrmQ.objects.get(pk=ack_id).task_id(), task_id)
        self.assertEqual(package, OrmQ.objects.get(pk=ack_id).payload)


class QueueDatabaseTests(TransactionTestCase):
    databases = {"default", "queue"}

    def test_the_monitor_replaces_a_lost_connection_to_the_other_database(self):
        """It only uses it for a cached result, or in a receiver as here."""
        counted, results = [], Queue()

        def receiver(sender, task, **kwargs):
            counted.append(Schedule.objects.count())
            if task["name"] == "first":
                # as a restart or a failover
                pid = connections["default"].connection.info.backend_pid
                with connections["queue"].cursor() as cursor:
                    cursor.execute("SELECT pg_terminate_backend(%s)", [pid])

        post_execute.connect(receiver)
        self.addCleanup(post_execute.disconnect, receiver)
        with patch.object(Conf, "ORM", "queue"):
            broker = get_broker()
            for name in ("first", "second", "third"):
                task = {"name": name, "func": "math.floor", "save": False}
                task.update(success=True, ack_id=broker.enqueue(name))
                results.put(task)
            results.put("STOP")
            monitor(results, broker=broker)

        self.assertEqual(counted, [0, 0, 0])

    def test_orm_setting_says_which_database_holds_the_queue(self):
        with patch.object(Conf, "ORM", "queue"):
            broker = get_broker("queue_database_test")
            self.assertEqual(broker.info(), "ORM queue")

            async_task("math.copysign", 1, -1, broker=broker)

            self.assertEqual(OrmQ.objects.using("queue").count(), 1)
            self.assertFalse(OrmQ.objects.using("default").exists())
            self.assertEqual(broker.queue_size(), 1)
            ((ack_id, _),) = broker.dequeue()
            self.assertEqual(broker.lock_size(), 1)
            broker.acknowledge(ack_id)
            self.assertFalse(OrmQ.objects.using("queue").exists())

    def test_a_transaction_on_the_other_database_goes_on(self):
        with patch.object(Conf, "ORM", "queue"):
            with transaction.atomic():
                Schedule.objects.create(func="math.floor", name="before")
                async_task("math.floor", 1.5)
                Schedule.objects.create(func="math.floor", name="after")

        self.assertEqual(Schedule.objects.count(), 2)
        self.assertEqual(OrmQ.objects.using("queue").count(), 1)
