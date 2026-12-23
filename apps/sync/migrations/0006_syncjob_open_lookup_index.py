from django.db import migrations, models

INDEX_NAME = "syncjob_open_lookup_idx"
INDEX_FIELDS = ["job_type", "entity_type", "entity_key", "status", "started_at"]
CREATE_SQL = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
    "syncjob_open_lookup_idx ON sync_syncjob "
    "(job_type, entity_type, entity_key, status, started_at)"
)
DROP_SQL = "DROP INDEX CONCURRENTLY IF EXISTS syncjob_open_lookup_idx"


def create_index(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(CREATE_SQL)
        return
    sync_job = apps.get_model("sync", "SyncJob")
    index = models.Index(fields=INDEX_FIELDS, name=INDEX_NAME)
    schema_editor.add_index(sync_job, index)


def drop_index(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(DROP_SQL)
        return
    sync_job = apps.get_model("sync", "SyncJob")
    index = models.Index(fields=INDEX_FIELDS, name=INDEX_NAME)
    schema_editor.remove_index(sync_job, index)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("sync", "0005_order_sync_types"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="syncjob",
                    index=models.Index(fields=INDEX_FIELDS, name=INDEX_NAME),
                ),
            ],
            database_operations=[
                migrations.RunPython(create_index, reverse_code=drop_index),
            ],
        ),
    ]
