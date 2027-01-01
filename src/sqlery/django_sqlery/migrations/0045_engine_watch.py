"""Add the starts and the alarms of the native engine (issue #97).

Two new tables and nothing else: workers of either version run on either schema. They stay
empty unless a project asks for the native engine. Mirrors the Alembic ``20261231_0026``.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("sqlery", "0044_workflow_primitives"),
    ]

    operations = [
        migrations.CreateModel(
            name="EngineAlarm",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("kind", models.CharField(max_length=30)),
                (
                    "key",
                    models.CharField(
                        help_text="What it is about; one open alarm per key", max_length=255
                    ),
                ),
                ("node_id", models.CharField(blank=True, default="", max_length=255)),
                ("details", models.JSONField(blank=True, default=dict)),
                ("started_at", models.DateTimeField()),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "sqlery_engine_alarm",
                "indexes": [
                    models.Index(fields=["ended_at"], name="sqlery_engine_alarm_ended_idx")
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("ended_at__isnull", True)),
                        fields=("key",),
                        name="sqlery_engine_alarm_open",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="EngineRun",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("node_id", models.CharField(max_length=255)),
                ("pid", models.IntegerField()),
                (
                    "process_start",
                    models.BigIntegerField(
                        blank=True,
                        help_text="Kernel start time of the process: tells a reused PID",
                        null=True,
                    ),
                ),
                (
                    "pid_space",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="PID namespace, where the PID means something",
                        max_length=40,
                    ),
                ),
                ("queues", models.JSONField(blank=True, default=list)),
                (
                    "engine",
                    models.CharField(help_text="native, or python after a fallback", max_length=10),
                ),
                ("version", models.CharField(blank=True, default="", max_length=100)),
                (
                    "reason",
                    models.TextField(
                        blank=True, default="", help_text="Why the engine is not used"
                    ),
                ),
                ("started_at", models.DateTimeField()),
                (
                    "told_at",
                    models.DateTimeField(
                        blank=True, help_text="When sqlery told it to stop", null=True
                    ),
                ),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                (
                    "ended",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="stopped / crashed / hung / unknown",
                        max_length=10,
                    ),
                ),
                (
                    "exit_code",
                    models.IntegerField(
                        blank=True,
                        help_text="Exit status, or minus the signal; null: not seen",
                        null=True,
                    ),
                ),
            ],
            options={
                "db_table": "sqlery_engine_run",
                "indexes": [
                    models.Index(fields=["node_id", "pid"], name="sqlery_engine_run_addr_idx"),
                    models.Index(fields=["ended_at"], name="sqlery_engine_run_ended_idx"),
                ],
            },
        ),
    ]
