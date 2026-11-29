"""Add workflow primitives: ResultCache table and TagLock.concurrency_limit (issue #54)."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("sqlery", "0043_attempt_node_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="taglock",
            name="concurrency_limit",
            field=models.IntegerField(
                blank=True,
                help_text="Optional runtime concurrency limit override for this tag",
                null=True,
            ),
        ),
        migrations.CreateModel(
            name="ResultCache",
            fields=[
                ("cache_key", models.CharField(max_length=255, primary_key=True, serialize=False)),
                ("task_path", models.CharField(blank=True, default="", max_length=500)),
                ("output", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField(blank=True, db_index=True, null=True)),
            ],
            options={
                "verbose_name": "Result Cache",
                "verbose_name_plural": "Result Caches",
                "db_table": "sqlery_result_cache",
            },
        ),
    ]
