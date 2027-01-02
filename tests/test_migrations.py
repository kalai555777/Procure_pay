"""Tests that the migrations build Clearbuy's tables from an empty database."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from procure_pay import db

EXPECTED_TABLES = {
    # job 8 (the records schema and table): the parent and its 8 partitions
    "records.events",
    "records.events_2026_12",
    "records.events_2027_01",
    "records.events_2027_02",
    "records.events_2027_03",
    "records.events_2027_04",
    "records.events_2027_05",
    "records.events_2027_06",
    "records.events_default",
    # job 10 (the role assignments table)
    "settings.role_assignments",
    "settings.tenants",
    "tasks.checkpoint_blobs",
    "tasks.checkpoint_migrations",
    "tasks.checkpoint_writes",
    "tasks.checkpoints",
    "tasks.claims",
    "tasks.purchase_counters",
    "tasks.purchases",
    # job 11 (the reply chunks table)
    "tasks.reply_chunks",
    "tasks.tasks",
}
HEAD = "eee5813a7a15"


def _clearbuy_tables() -> set[str]:
    engine = db.create_app_engine(db.load_settings())
    try:
        inspector = inspect(engine)
        schemas = set(inspector.get_schema_names())
        return {
            f"{schema}.{table}"
            for schema in ("records", "settings", "tasks")
            if schema in schemas
            for table in inspector.get_table_names(schema=schema)
        }
    finally:
        engine.dispose()


def _public_tables() -> list[str]:
    engine = db.create_app_engine(db.load_settings())
    try:
        return inspect(engine).get_table_names(schema="public")
    finally:
        engine.dispose()


def test_migrations_run_from_an_empty_database(
    empty_database_as_owner: str, alembic_cfg: Config
) -> None:
    command.upgrade(alembic_cfg, "head")
    assert _clearbuy_tables() == EXPECTED_TABLES
    assert _public_tables() == []
    command.downgrade(alembic_cfg, "base")
    assert _clearbuy_tables() == set()
    command.upgrade(alembic_cfg, "head")
    assert _clearbuy_tables() == EXPECTED_TABLES
    engine = db.create_app_engine(db.load_settings())
    try:
        version = (
            engine.connect()
            .execute(text("SELECT version_num FROM migrations.alembic_version"))
            .scalar_one()
        )
    finally:
        engine.dispose()
    assert version == HEAD


def test_autogenerate_finds_no_changes(
    empty_database_as_owner: str, alembic_cfg: Config
) -> None:
    command.upgrade(alembic_cfg, "head")
    command.check(alembic_cfg)
