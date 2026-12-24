from django.core.management import call_command
from django.db import connection, transaction
from django.test import TransactionTestCase

from django_q.models import Schedule
from django_q.utils import close_idle_connections


class CommandsTests(TransactionTestCase):
    # not a TestCase: the cluster `qcluster` forks would inherit the open
    # transaction of the test and, with it, a database connection it can not use
    def test_qcluster(self):
        call_command("qcluster", run_once=True)

    def test_qcluster_leaves_the_connection_of_who_starts_it(self):
        connection.ensure_connection()

        call_command("qcluster", run_once=True)

        self.assertFalse(Schedule.objects.exists())

    def test_a_transaction_goes_on_when_the_idle_connections_are_closed(self):
        with transaction.atomic():
            Schedule.objects.create(func="math.floor")
            close_idle_connections()

        self.assertTrue(Schedule.objects.exists())
