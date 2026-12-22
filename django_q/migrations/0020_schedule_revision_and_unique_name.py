from django.core.management.base import CommandError
from django.db import migrations, models


def refuse_repeated_names(apps, schema_editor):
    """
    Which schedule to keep is not for a migration to decide. The table is locked since
    the column was added, so no other process can repeat a name after this.
    """
    Schedule = apps.get_model("django_q", "Schedule")
    schedules = Schedule.objects.using(schema_editor.connection.alias)
    repeated = {}
    for name in (
        schedules.filter(name__gt="")
        .order_by("name")
        .values_list("name", flat=True)
        .annotate(count=models.Count("pk"))
        .filter(count__gt=1)
    ):
        ids = schedules.filter(name=name).order_by("pk").values_list("pk", flat=True)
        repeated[name] = ", ".join(str(pk) for pk in ids)
    if repeated:
        lines = "\n".join(f"  {name!r}: ids {ids}" for name, ids in repeated.items())
        raise CommandError(
            "The name of a schedule is now unique, and these are repeated:\n"
            f"{lines}\n"
            "Rename or delete the ones you do not need and migrate again. "
            "Nothing was changed."
        )


class Migration(migrations.Migration):
    # The queue is changed in a migration of its own: one transaction with locks on
    # both tables could wait for a process that has them in the opposite order.
    dependencies = [
        ("django_q", "0019_alter_task_options_alter_ormq_key_alter_ormq_lock_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="schedule",
            name="revision",
            field=models.PositiveIntegerField(
                editable=False,
                help_text="How many times it was armed. Null if never.",
                null=True,
                verbose_name="Revision",
            ),
        ),
        migrations.RunPython(
            refuse_repeated_names,
            migrations.RunPython.noop,
            # for the routers that decide by model, as the operations around it
            hints={"model_name": "schedule"},
        ),
        migrations.AddConstraint(
            model_name="schedule",
            constraint=models.UniqueConstraint(
                condition=models.Q(("name__gt", "")),
                fields=("name",),
                name="django_q_schedule_unique_name",
                violation_error_message="A schedule with the same name already exists.",
            ),
        ),
    ]
