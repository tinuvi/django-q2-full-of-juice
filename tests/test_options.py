from django.test import TransactionTestCase

from django_q.models import OrmQ
from django_q.signing import SignedPackage
from django_q.tasks import async_task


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
