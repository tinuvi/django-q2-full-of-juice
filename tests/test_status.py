import uuid

from django.test import TransactionTestCase

from django_q.cluster import Cluster
from django_q.conf import Conf
from django_q.status import Stat
from tests.test_abnormal_death import wait_until


class StatTests(TransactionTestCase):
    def test_a_cluster_that_is_not_running(self):
        stat = Stat.get(pid=0, cluster_id=uuid.uuid4())

        self.assertEqual(stat.sentinel, 0)
        self.assertEqual(stat.status, Conf.STOPPED)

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
        self.assertEqual(len(stat.workers), Conf.WORKERS)
        self.assertNotIn(0, (stat.monitor, stat.pusher))
        self.assertEqual(stat.status, Conf.IDLE)
        self.assertEqual(stat.reincarnations, 0)
        self.assertGreater(stat.uptime(), 0)
        self.assertTrue(stat.empty_queues())
