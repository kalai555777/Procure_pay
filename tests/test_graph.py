"""Tests for the stub graph: its checkpoint, thread ID, tenant and strict reading."""

from collections.abc import Iterator

import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde import _msgpack
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg_pool import ConnectionPool

from procure_pay import db
from procure_pay.graph import build_graph, run_task_for_tenant, thread_id_for
from procure_pay.models import Task

TENANT = "t-kabtest001"
THREAD = "t-kabtest001:CB-3105-T01"


@pytest.fixture
def checkpoint_pool(
    migrated_database: str,
) -> Iterator[ConnectionPool[Connection[DictRow]]]:
    pool = db.create_checkpoint_pool(db.load_settings())
    pool.open(wait=True, timeout=10)
    try:
        yield pool
    finally:
        pool.close()


def test_the_thread_id_joins_tenant_and_task() -> None:
    assert thread_id_for("t-jri9l63xto", "CB-3105-T01") == "t-jri9l63xto:CB-3105-T01"


def test_the_checkpoint_is_saved_under_the_joined_thread_id(
    checkpoint_pool: ConnectionPool[Connection[DictRow]], queued_task: Task
) -> None:
    # queued_task makes KAB's test tenant: a checkpoint's tenant must exist.
    run_task_for_tenant(checkpoint_pool, TENANT, "CB-3105-T01")
    with checkpoint_pool.connection() as conn:
        # Read it back wearing KAB's badge (a checkpoint connection autocommits).
        db.set_connection_tenant(conn, TENANT)
        rows = conn.execute(
            "SELECT DISTINCT thread_id, tenant_id FROM tasks.checkpoints"
        ).fetchall()
        state = build_graph(PostgresSaver(conn)).get_state(
            {"configurable": {"thread_id": THREAD}}
        )
    assert rows == [{"thread_id": THREAD, "tenant_id": TENANT}]
    assert state.values == {"task_id": "CB-3105-T01", "steps_done": 1}


def test_strict_msgpack_is_on() -> None:
    assert _msgpack.STRICT_MSGPACK_ENABLED is True
