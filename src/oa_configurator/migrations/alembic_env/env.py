"""Alembic environment shared by every spec: runs revisions on the connection the runner supplies."""

from alembic import context

attributes = context.config.attributes

context.configure(
    connection=attributes["connection"],
    target_metadata=attributes["target_metadata"],
    version_table=attributes["version_table"],
    version_table_schema=attributes["version_table_schema"],
    transaction_per_migration=True,
    revision_extras=attributes["extras"],
)
with context.begin_transaction():
    context.run_migrations()
