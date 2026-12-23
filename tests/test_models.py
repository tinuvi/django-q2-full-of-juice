from functools import partial

from django.test import TestCase
from django.utils import timezone

from django_q.humanhash import uuid
from django_q.models import OrmQ, Schedule, Task
from django_q.signing import SignedPackage


def save_task(**fields):
    name, task_id = uuid()
    moment = timezone.now()
    fields = {"func": "math.floor", "started": moment, "stopped": moment, **fields}
    return Task.objects.create(id=task_id, name=name, **fields)


class TaskTests(TestCase):
    def test_it_is_found_by_id_and_by_name(self):
        save_task(result="another")
        task = save_task(result="this one")
        for key in (task.id, task.name):
            with self.subTest(key):
                self.assertEqual(Task.get_task(key), task)
                self.assertEqual(Task.get_result(key), "this one")
        for key in ("a" * 32, "not-there"):
            with self.subTest(key):
                self.assertIsNone(Task.get_task(key))
                self.assertIsNone(Task.get_result(key))

    def test_the_results_of_a_group(self):
        done = save_task(group="g", result=1)
        failed = save_task(group="g", result="error", success=False)
        save_task(group="another", result=2)

        everything, only_done = {done, failed}, {done}
        for options, tasks, results in (
            ({}, everything, {1}),
            ({"failures": True}, everything, {1, "error"}),
            ({"failures": False}, only_done, {1}),
        ):
            with self.subTest(**options):
                self.assertEqual(set(Task.get_task_group("g", **options)), tasks)
                self.assertEqual(set(Task.get_result_group("g", **options)), results)
                self.assertEqual(set(done.group_result(**options)), results)
        self.assertEqual(Task.get_group_count("g"), 2)
        self.assertEqual(Task.get_group_count("g", failures=True), 1)
        self.assertEqual(done.group_count(), 2)
        self.assertEqual(done.group_count(failures=True), 1)

    def test_a_group_is_deleted_with_or_without_its_tasks(self):
        for delete, left in (
            (Task.group_delete, 3),
            (partial(Task.group_delete, tasks=True), 1),
            (lambda task: Task.delete_group("g"), 3),
        ):
            with self.subTest(delete=delete):
                Task.objects.all().delete()
                task = save_task(group="g")
                save_task(group="g")
                another = save_task(group="another")

                delete(task)

                self.assertEqual(Task.objects.count(), left)
                self.assertEqual(Task.objects.exclude(group=None).get(), another)

    def test_its_text_is_the_name(self):
        task = save_task()

        self.assertEqual(str(task), task.name)
        task.name = ""
        self.assertEqual(str(task), task.id)


class ScheduleTests(TestCase):
    def test_the_last_run_links_to_the_task(self):
        for success, page in ((True, "success"), (False, "failure")):
            with self.subTest(page):
                task = save_task(success=success)
                schedule = Schedule(func="math.floor", task=task.id)

                self.assertIs(schedule.success(), success)
                self.assertHTMLEqual(
                    schedule.last_run(),
                    f'<a href="/admin/django_q/{page}/{task.id}/change/">'
                    f"[{task.name}]</a>",
                )

    def test_no_last_run(self):
        for task_id in (None, "a" * 32):
            with self.subTest(task_id):
                schedule = Schedule(func="math.floor", task=task_id)

                self.assertIsNone(schedule.success())
                self.assertIsNone(schedule.last_run())

    def test_save_takes_the_fields_to_update(self):
        for saved in (Schedule.objects.create(func="math.floor"), save_task()):
            with self.subTest(type(saved).__name__):
                type(saved).objects.update(func="math.ceil")
                saved.name = "renamed"

                saved.save(update_fields=["name"])

                saved.refresh_from_db()
                self.assertEqual((saved.name, saved.func), ("renamed", "math.ceil"))


class OrmQTests(TestCase):
    def test_it_shows_what_is_in_the_package(self):
        package = {
            "id": "1",
            "name": "n",
            "group": "g",
            "func": "math.floor",
            "args": (1.5,),
            "kwargs": {"a": 1},
            "cached": 60,
            "cluster": "long",
        }
        queued = OrmQ(payload=SignedPackage.dumps(package))

        for field in ("name", "group", "func", "args", "kwargs"):
            with self.subTest(field):
                self.assertEqual(getattr(queued, field)(), package[field])
        self.assertEqual(queued.task_id(), "1")
        self.assertEqual(queued.q_options(), {"cached": 60, "cluster": "long"})

    def test_a_package_that_can_not_be_read(self):
        queued = OrmQ(payload="broken")

        self.assertEqual(queued.task_id(), "*BadSignature")
        self.assertIsNone(queued.name())
