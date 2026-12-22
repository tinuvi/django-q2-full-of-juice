from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("django_q", "0020_schedule_revision_and_unique_name"),
    ]

    operations = [
        migrations.AddField(
            model_name="ormq",
            name="schedule_name",
            field=models.CharField(
                editable=False,
                help_text="Name of the schedule that created it, if any",
                max_length=100,
                null=True,
                verbose_name="Schedule name",
            ),
        ),
        migrations.AddIndex(
            model_name="ormq",
            index=models.Index(
                condition=models.Q(("schedule_name__isnull", False)),
                fields=["schedule_name"],
                name="django_q_ormq_schedule_name",
            ),
        ),
    ]
