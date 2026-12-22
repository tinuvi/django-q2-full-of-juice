from unittest.mock import patch

from django.test import TransactionTestCase

from django_q.conf import Conf
from django_q.models import OrmQ, Success
from django_q.signing import SignedPackage
from django_q.tasks import Chain, async_task


CALLS = []


def calls_recorder(name):
    CALLS.append(name)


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
