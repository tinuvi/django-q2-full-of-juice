import signal
import uuid
from multiprocessing import Event

from django.test import TransactionTestCase

from django_q.brokers import get_broker
from django_q.cluster import Cluster, Sentinel
from django_q.conf import Conf
from django_q.status import Stat
from tests.test_abnormal_death import wait_until


class StatTests(TransactionTestCase):
    def stat(self, cluster_id, broker):
        # a sentinel changes them
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        return Stat(Sentinel(Event(), Event(), cluster_id, broker, start=False))

    def test_a_cluster_that_is_not_running(self):
        stat = Stat.get(pid=0, cluster_id=uuid.uuid4())

        self.assertEqual(stat.sentinel, 0)
        self.assertEqual(stat.status, Conf.STOPPED)
        self.assertIsNone(stat.cluster_name)

    def test_tells_which_queue_each_cluster_works_on(self):
        default, long = uuid.uuid4(), uuid.uuid4()
        self.stat(default, get_broker()).save()
        self.stat(long, get_broker("long")).save()

        for cluster_id, name in ((default, Conf.CLUSTER_NAME), (long, "long")):
            stat = Stat.get(pid=0, cluster_id=cluster_id)
            self.assertEqual(stat.cluster_name, name)

    def test_a_status_saved_before_it_had_the_name(self):
        cluster_id = uuid.uuid4()
        old = self.stat(cluster_id, get_broker())
        del old.cluster_name
        old.save()

        stat = Stat.get(pid=old.pid, cluster_id=cluster_id)

        self.assertEqual(stat.sentinel, old.sentinel)
        self.assertIsNone(stat.cluster_name)

    def test_a_cluster_that_is_running(self):
        cluster = Cluster()
        cluster.start()

        def running():
            # the first ones are from before the workers start
            for stat in Stat.get_all():
                if stat.cluster_id == cluster.cluster_id and stat.workers:
                    return stat

        try:
            stat = wait_until(running, 10)
            by_its_id = Stat.get(pid=cluster.pid, cluster_id=cluster.cluster_id)
            sentinel = cluster.sentinel.pid
        finally:
            cluster.stop()

        self.assertEqual(stat.sentinel, sentinel)
        self.assertEqual(by_its_id.sentinel, sentinel)
        self.assertEqual(stat.cluster_name, Conf.CLUSTER_NAME)
        self.assertEqual(len(stat.workers), Conf.WORKERS)
        self.assertNotIn(0, (stat.monitor, stat.pusher))
        self.assertEqual(stat.status, Conf.IDLE)
        self.assertEqual(stat.reincarnations, 0)
        self.assertGreater(stat.uptime(), 0)
        self.assertTrue(stat.empty_queues())
