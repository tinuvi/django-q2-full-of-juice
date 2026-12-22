from unittest.mock import patch

from django.test import TransactionTestCase

from django_q.conf import Conf
from django_q.models import OrmQ, Success
from django_q.signing import SignedPackage
from django_q.tasks import Chain, Iter, async_iter, async_task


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
