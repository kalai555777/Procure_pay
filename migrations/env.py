"""Alembic's environment: connects through procure_pay.db and builds the schemas."""

import re
from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy import text

from procure_pay import db
from procure_pay.models import Base

VERSION_SCHEMA = "migrations"
OWNED_SCHEMAS = {"tasks", "settings", "records"}
LANGGRAPH_TABLES = {
    "checkpoint_migrations",
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
}
# A records table's monthly or DEFAULT partition, such as events_2026_12 or
# events_default. models.py describes only the parent (records.events).
RECORDS_PARTITION = re.compile(r"^[a-z_]+_(\d{4}_\d{2}|default)$")

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def include_name(name: str | None, type_: str, parent_names: Any) -> bool:
    """Compare only Clearbuy's own schemas and tables when drafting a migration.

    LangGraph's checkpoint tables are made by its own setup, run by job 4
    (LangGraph's checkpoint tables), so autogenerate never offers to change or
    drop them. The records partitions are made by job 8 (the records schema
    and table) and, later, M5's monthly job; only their parent is described in
    models.py, so they are skipped too.
    """
    if type_ == "schema":
        return name in OWNED_SCHEMAS
    if type_ == "table":
        schema = parent_names.get("schema_name")
        if schema == "tasks" and name in LANGGRAPH_TABLES:
            return False
        return not (schema == "records" and RECORDS_PARTITION.match(name or ""))
    return True


def run_migrations_online() -> None:
    """Run the migrations against the database, through db.py's engine."""
    engine = db.create_app_engine(db.load_settings())
    try:
        with engine.connect() as connection:
            connection.execute(text("CREATE SCHEMA IF NOT EXISTS migrations"))
            connection.commit()
            context.configure(
                connection=connection,
                target_metadata=Base.metadata,
                include_schemas=True,
                include_name=include_name,
                version_table_schema=VERSION_SCHEMA,
                transaction_per_migration=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Clearbuy runs migrations online only: alembic upgrade head")
run_migrations_online()
