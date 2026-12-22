"""The upgrade of a database that a previous version is still using."""

from io import StringIO

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from django_q.models import OrmQ, Schedule

BEFORE = "0019_alter_task_options_alter_ormq_key_alter_ormq_lock_and_more"


def migrate(target=None):
    call_command("migrate", "django_q", *([target] if target else []), verbosity=0)


class UpgradeTests(TransactionTestCase):
    def setUp(self):
        migrate(BEFORE)
        self.addCleanup(self.back_to_the_last_one)
        # the models of the previous version, as its processes still use them
        state = MigrationExecutor(connection).loader.project_state(("django_q", BEFORE))
        self.OldSchedule = state.apps.get_model("django_q", "Schedule")
        self.OldOrmQ = state.apps.get_model("django_q", "OrmQ")

    def back_to_the_last_one(self):
        self.OldSchedule.objects.all().delete()
        migrate()

    def test_repeated_names_stop_it_and_nothing_is_lost(self):
        for name in ("a", "b", "a", "alone", "b", "a", None, None, "", ""):
            self.OldSchedule.objects.create(func="math.floor", name=name)
        ids = {
            name: ", ".join(
                str(pk)
                for pk in self.OldSchedule.objects.filter(name=name)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            for name in ("a", "b")
        }

        with self.assertRaises(CommandError) as raised:
            migrate()

        message = str(raised.exception)
        self.assertIn(f"  'a': ids {ids['a']}\n  'b': ids {ids['b']}\n", message)
        self.assertNotIn("alone", message)
        self.assertEqual(self.OldSchedule.objects.count(), 10)
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(
                cursor, "django_q_schedule"
            )
        self.assertNotIn("revision", [column.name for column in columns])

        # and it goes on once they are solved
        for name in ("a", "b"):
            first = self.OldSchedule.objects.filter(name=name).order_by("pk").first()
            self.OldSchedule.objects.filter(name=name).exclude(pk=first.pk).delete()
        migrate()
        self.assertEqual(Schedule.objects.count(), 7)

    def test_the_previous_version_goes_on_after_it(self):
        stored = self.OldSchedule.objects.create(func="math.floor", name="a")
        migrate()

        created = self.OldSchedule.objects.create(func="math.floor", name="b")
        for old in (stored, created):
            old.next_run = timezone.now()
            old.save()
        self.OldOrmQ.objects.create(key="k", payload="p", lock=timezone.now())
        with self.assertRaises(IntegrityError):
            self.OldSchedule.objects.create(func="math.floor", name="b")

        self.assertEqual(
            list(Schedule.objects.order_by("name").values_list("name", "revision")),
            [("a", None), ("b", None)],
        )
        self.assertIsNone(OrmQ.objects.get().schedule_name)


class QueueElsewhere:
    """A router with the queue in a database of its own, by the name of the model."""

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if app_label == "django_q" and model_name:
            return (model_name == "ormq") == (db == "queue")
        return None


class RouterTests(TransactionTestCase):
    databases = {"default", "queue"}

    def empty(self):
        with connections["queue"].cursor() as cursor:
            cursor.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")

    def test_a_database_without_the_table_of_the_schedules(self):
        self.empty()
        try:
            with override_settings(DATABASE_ROUTERS=[QueueElsewhere()]):
                for target in ([BEFORE], []):
                    call_command(
                        "migrate", "django_q", *target, database="queue", verbosity=0
                    )
            tables = connections["queue"].introspection.table_names()
        finally:
            self.empty()
            call_command("migrate", database="queue", verbosity=0)
        self.assertIn("django_q_ormq", tables)
        self.assertNotIn("django_q_schedule", tables)


class MissingMigrationTests(TransactionTestCase):
    def test_the_models_have_no_change_without_a_migration(self):
        out = StringIO()
        call_command("makemigrations", "django_q", check=True, dry_run=True, stdout=out)
        self.assertIn("No changes detected", out.getvalue())
