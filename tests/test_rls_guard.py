"""Guard test (M1-19): every table is locked to its tenant, or named.

Reads PostgreSQL's catalogue and fails on any table, in any schema but
PostgreSQL's own, without row-level security enabled, forced and a policy,
and on any materialized view (CF-113 items 71 and 80 to 86).
"""

from collections.abc import Callable, Mapping

import psycopg
import pytest
from psycopg.rows import TupleRow

from procure_pay import db
from procure_pay.setup_database import OWNER_ROLE

type ConnectAs = Callable[[str, str], psycopg.Connection[TupleRow]]
type Superuser = tuple[db.DatabaseSettings, str]

# The only tables allowed without row-level security, each with its reason.
EXCEPTIONS: dict[str, str] = {
    "tasks.checkpoint_migrations": "LangGraph's version table (CF-113 item 71)",
    "migrations.alembic_version": (
        "Alembic's version table: no tenant data, and no app role can read it"
    ),
}

# Kinds: r ordinary (partitions too), p partitioned, m materialized view.
# Schemas starting with pg_, and information_schema, are PostgreSQL's own.
LOCK_STATE = (
    "SELECT n.nspname || '.' || c.relname, c.relkind,"
    " c.relrowsecurity, c.relforcerowsecurity,"
    " EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid)"
    " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE c.relkind IN ('r', 'p', 'm')"
    " AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
    " ORDER BY 1"
)


def _problems(
    connection: psycopg.Connection[TupleRow], exceptions: Mapping[str, str]
) -> list[str]:
    # One line for every table or view that breaks the rule.
    problems: list[str] = []
    rows = connection.execute(LOCK_STATE).fetchall()
    for name, kind, enabled, forced, has_policy in rows:
        if kind == "m":
            problems.append(f"{name}: a materialized view can't be locked")
            continue
        if name in exceptions:
            continue
        checks = (("ENABLE", enabled), ("FORCE", forced), ("a policy", has_policy))
        missing = [label for label, present in checks if not present]
        if missing:
            problems.append(f"{name}: missing {', '.join(missing)}")
    return problems


def test_every_table_is_locked_or_named(
    migrated_database: str, superuser: Superuser, connect_as: ConnectAs
) -> None:
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        problems = _problems(connection, EXCEPTIONS)
    assert problems == []


# Each bad object, made by clearbuy_owner, and the one line the check must report.
BAD_OBJECTS = [
    pytest.param(
        (
            "CREATE TABLE tasks.no_policy (id integer)",
            "ALTER TABLE tasks.no_policy ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE tasks.no_policy FORCE ROW LEVEL SECURITY",
        ),
        "tasks.no_policy: missing a policy",
        id="no-policy",
    ),
    pytest.param(
        (
            "CREATE TABLE tasks.no_enable (id integer)",
            "ALTER TABLE tasks.no_enable FORCE ROW LEVEL SECURITY",
            "CREATE POLICY anyone ON tasks.no_enable USING (true)",
        ),
        "tasks.no_enable: missing ENABLE",
        id="no-enable",
    ),
    pytest.param(
        (
            "CREATE TABLE tasks.no_force (id integer)",
            "ALTER TABLE tasks.no_force ENABLE ROW LEVEL SECURITY",
            "CREATE POLICY anyone ON tasks.no_force USING (true)",
        ),
        "tasks.no_force: missing FORCE",
        id="no-force",
    ),
    pytest.param(
        ("CREATE MATERIALIZED VIEW tasks.snapshot AS SELECT 1 AS n",),
        "tasks.snapshot: a materialized view can't be locked",
        id="materialized-view",
    ),
]


@pytest.mark.parametrize(("statements", "expected"), BAD_OBJECTS)
def test_the_check_names_each_bad_object(
    migrated_database: str,
    superuser: Superuser,
    connect_as: ConnectAs,
    statements: tuple[str, ...],
    expected: str,
) -> None:
    # Done when (#21): each bad object is named; nothing else is reported.
    with connect_as(OWNER_ROLE, migrated_database) as owner:
        for statement in statements:
            owner.execute(statement)
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        problems = _problems(connection, EXCEPTIONS)
    assert problems == [expected]


@pytest.mark.parametrize("name", sorted(EXCEPTIONS))
def test_a_named_table_passes_only_because_it_is_named(
    migrated_database: str, superuser: Superuser, connect_as: ConnectAs, name: str
) -> None:
    # Item 85: off the list, the check reports it; the real list is unchanged.
    shorter = {table: why for table, why in EXCEPTIONS.items() if table != name}
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        problems = _problems(connection, shorter)
    assert problems == [f"{name}: missing ENABLE, FORCE, a policy"]
