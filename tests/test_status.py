import uuid

from django.test import TransactionTestCase

from django_q.cluster import Cluster
from django_q.conf import Conf
from django_q.status import Stat


class StatTests(TransactionTestCase):
    def test_a_cluster_that_is_not_running(self):
        stat = Stat.get(pid=0, cluster_id=uuid.uuid4())

        self.assertEqual(stat.sentinel, 0)
        self.assertEqual(stat.status, Conf.STOPPED)

    def test_a_cluster_that_is_running(self):
        cluster = Cluster()
        cluster.start()
        try:
            stats = {stat.cluster_id: stat for stat in Stat.get_all()}
            by_its_id = Stat.get(pid=cluster.pid, cluster_id=cluster.cluster_id)
        finally:
            cluster.stop()

        stat = stats[cluster.cluster_id]
        self.assertEqual(stat.pid, cluster.pid)
        self.assertEqual(len(stat.workers), Conf.WORKERS)
        self.assertGreater(stat.uptime(), 0)
        self.assertTrue(stat.empty_queues())
        self.assertEqual(by_its_id.sentinel, stat.sentinel)
