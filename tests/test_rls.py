"""Failure tests (M1-18, M1-23): row-level security keeps each tenant's rows apart.

Each test wears a tenant badge the way the app does (app.tenant_id) and checks
what PostgreSQL itself lets it see, write and call (CF-113 items 67 to 79, and
93 to 103 for records).
"""

import uuid
from collections.abc import Callable

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.errors import ForeignKeyViolation, InsufficientPrivilege, NotNullViolation
from psycopg.rows import TupleRow
from sqlalchemy import func, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, setup_database, worker
from procure_pay.graph import build_graph, run_task, run_task_for_tenant
from procure_pay.models import Task, Tenant
from procure_pay.setup_database import (
    DEFINER_ROLE,
    NOLOGIN_ROLES,
    OWNER_ROLE,
    RECORDS_ROLE,
    SETTINGS_ROLE,
    TASKS_ROLE,
)

type Badge = Callable[[Session, str], None]
type ConnectAs = Callable[[str, str], psycopg.Connection[TupleRow]]
type Superuser = tuple[db.DatabaseSettings, str]

KAB = "t-kabtest001"
TEST_CO = "t-testco0001"
TRACE_ID = "0" * 32

# Every tasks table with a tenant column, counted in full (Ruff S608).
ALL_ROWS = (
    "SELECT count(*) FROM tasks.purchase_counters",
    "SELECT count(*) FROM tasks.purchases",
    "SELECT count(*) FROM tasks.tasks",
    "SELECT count(*) FROM tasks.claims",
    "SELECT count(*) FROM tasks.checkpoints",
    "SELECT count(*) FROM tasks.checkpoint_blobs",
    "SELECT count(*) FROM tasks.checkpoint_writes",
)
CALLERS = (
    "SELECT r.rolname,"
    " has_function_privilege(r.oid, 'tasks.pick_next_task(text)', 'EXECUTE'),"
    " has_function_privilege(r.oid, 'tasks.tenant_id_for_name(text)', 'EXECUTE')"
    " FROM pg_roles r WHERE r.rolname = ANY(%s) ORDER BY 1"
)
FUNCTION_OWNERS = (
    "SELECT p.proname, p.proowner::regrole::text, p.prosecdef FROM pg_proc p"
    " JOIN pg_namespace n ON n.oid = p.pronamespace"
    " WHERE n.nspname = 'tasks' ORDER BY 1"
)
RECORD_CALLERS = (
    "SELECT r.rolname, has_function_privilege(r.oid,"
    " 'records.write_event(text, text, text, text, text, text, text, text)',"
    " 'EXECUTE') FROM pg_roles r WHERE r.rolname = ANY(%s) ORDER BY 1"
)
RECORD_FUNCTION_OWNERS = (
    "SELECT p.proname, p.proowner::regrole::text, p.prosecdef FROM pg_proc p"
    " JOIN pg_namespace n ON n.oid = p.pronamespace"
    " WHERE n.nspname = 'records' ORDER BY 1"
)
# Each month's partition and the DEFAULT one, made by job 8 (the records schema
# and table): rights taken off every partition, to show the parent's suffice.
PARTITION_INSERT_OFF = (
    "REVOKE INSERT ON records.events_2026_12, records.events_2027_01,"
    " records.events_2027_02, records.events_2027_03, records.events_2027_04,"
    " records.events_2027_05, records.events_2027_06, records.events_default"
    " FROM clearbuy_records"
)
TENANT_FOR_NAME = "SELECT * FROM tasks.tenant_id_for_name(%s)"
BADGE_ON = "SELECT set_config('app.tenant_id', %s, false)"
RECORD_COUNT = "SELECT count(*) FROM records.events"
SUBMIT = {"summary": "Renew the Solid design licence for 12 seats"}
# A made-up requester: these tests are about tenants, not about who asked.
OTHER_REQUESTER = "0e5f7a21-6c3b-4d8e-9a1f-2b7c4d6e8f10"


def _task(tenant_id: str, task_id: str) -> Task:
    return Task(
        tenant_id=tenant_id,
        task_id=task_id,
        purchase_number=None,
        requester=OTHER_REQUESTER,
        status="queued",
        trace_id=TRACE_ID,
    )


@pytest.fixture
def test_co(owner_session: Session, badge: Badge) -> str:
    # A second tenant, added under its own badge (FORCE: the owner too).
    badge(owner_session, TEST_CO)
    owner_session.add(Tenant(tenant_id=TEST_CO, name="Test Co."))
    owner_session.commit()
    return TEST_CO


def test_test_co_sees_no_kab_rows(
    session: Session, queued_task: Task, test_co: str, badge: Badge
) -> None:
    # Done when (#19): a query as Test Co. returns no KAB rows.
    badge(session, KAB)
    assert session.scalar(text("SELECT count(*) FROM tasks.tasks")) == 1
    badge(session, test_co)
    for statement in ALL_ROWS:
        assert session.scalar(text(statement)) == 0, statement


def test_without_a_badge_nothing_is_visible(
    migrated_database: str, connect_as: ConnectAs, queued_task: Task
) -> None:
    with connect_as(TASKS_ROLE, migrated_database) as connection:
        for statement in ALL_ROWS:
            assert connection.execute(statement).fetchone() == (0,), statement


def test_a_row_for_another_tenant_is_refused(
    session: Session, queued_task: Task, test_co: str, badge: Badge
) -> None:
    badge(session, test_co)
    session.add(_task(KAB, "TK-0099"))
    with pytest.raises(ProgrammingError, match="row-level security"):
        session.commit()
    session.rollback()


def test_the_owners_normal_session_sees_no_other_tenants_rows(
    migrated_database: str, connect_as: ConnectAs, queued_task: Task, test_co: str
) -> None:
    # Item 79: the owner may SET ROLE to clearbuy_definer but never inherits it.
    count = "SELECT count(*) FROM tasks.tasks"
    badge_on = "SELECT set_config('app.tenant_id', %s, false)"
    with connect_as(OWNER_ROLE, migrated_database) as connection:
        assert connection.execute(count).fetchone() == (0,)
        connection.execute(badge_on, (test_co,))
        assert connection.execute(count).fetchone() == (0,)
        connection.execute(badge_on, (KAB,))
        assert connection.execute(count).fetchone() == (1,)


def test_the_worker_takes_both_tenants_and_sees_only_its_own(
    session_factory: sessionmaker[Session], queued_task: Task, test_co: str
) -> None:
    # Done when (#19): a worker takes both through the pick function, and while
    # working on one tenant's task it cannot read the other's rows.
    with session_factory() as setup:
        db.set_tenant(setup, test_co)
        setup.add(_task(test_co, "TK-0001"))
        setup.commit()
    others_seen: dict[str, int | None] = {}

    def look(tenant_id: str, task_id: str) -> None:
        # Inside the task, as the worker's own role wearing the task's badge.
        with session_factory() as inside:
            db.set_tenant(inside, tenant_id)
            others_seen[task_id] = inside.scalar(
                select(func.count())
                .select_from(Task)
                .where(Task.tenant_id != tenant_id)
            )

    assert worker.work_once(session_factory, look, "worker-a") is True
    assert worker.work_once(session_factory, look, "worker-a") is True
    assert worker.work_once(session_factory, look, "worker-a") is False
    assert others_seen == {"CB-3105-T01": 0, "TK-0001": 0}


def test_a_returned_checkpoint_connection_has_no_tenant(migrated_database: str) -> None:
    # Done when (#19): the pool's reset wipes the badge (item 69).
    pool = db.create_checkpoint_pool(db.load_settings())
    pool.open(wait=True, timeout=10)
    pool.resize(1, 1)
    try:
        with pool.connection() as conn:
            db.set_connection_tenant(conn, KAB)
            first = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
        with pool.connection() as conn:
            again = conn.execute(
                "SELECT pg_backend_pid() AS pid,"
                " current_setting('app.tenant_id', true) AS tenant"
            ).fetchone()
    finally:
        pool.close()
    assert first is not None
    assert again == {"pid": first["pid"], "tenant": ""}


def test_a_checkpoint_for_an_unknown_tenant_is_refused(migrated_database: str) -> None:
    # Item 77: the rule passes (the badge matches), so the foreign key refuses it.
    pool = db.create_checkpoint_pool(db.load_settings())
    pool.open(wait=True, timeout=10)
    try:
        with pytest.raises(ForeignKeyViolation):
            run_task_for_tenant(pool, "t-nobody0000", "TK-0001")
    finally:
        pool.close()


def test_a_checkpoint_with_no_tenant_is_refused(migrated_database: str) -> None:
    # Job 6: with no badge the rule or NOT NULL refuses the row; either way, none.
    pool = db.create_checkpoint_pool(db.load_settings())
    pool.open(wait=True, timeout=10)
    try:
        with pool.connection() as conn:
            graph = build_graph(PostgresSaver(conn))
            with pytest.raises((InsufficientPrivilege, NotNullViolation)):
                run_task(graph, KAB, "CB-3105-T01")
    finally:
        pool.close()


@pytest.mark.parametrize("nologin_role", NOLOGIN_ROLES)
def test_check_roles_allows_only_the_owners_grant_on_each_no_login_role(
    superuser: Superuser, connect_as: ConnectAs, nologin_role: str
) -> None:
    # Items 78 and 79, widened in M1-23: the owner's SET-only row passes; any
    # other member of a no-login role fails.
    settings, _ = superuser
    member = sql.Identifier(f"test_member_{uuid.uuid4().hex[:8]}")
    granted = sql.Identifier(nologin_role)
    roles = (*setup_database.ROLE_PASSWORD_VARIABLES, *NOLOGIN_ROLES)
    with connect_as(settings.user, settings.name) as connection:
        setup_database.check_roles(connection, roles)
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(member))
        try:
            connection.execute(sql.SQL("GRANT {} TO {}").format(granted, member))
            with pytest.raises(setup_database.SetupError, match="can use"):
                setup_database.check_roles(connection, (nologin_role,))
        finally:
            connection.execute(sql.SQL("DROP ROLE {}").format(member))


@pytest.mark.parametrize("nologin_role", NOLOGIN_ROLES)
def test_no_login_roles_cannot_log_in(
    superuser: Superuser, connect_as: ConnectAs, nologin_role: str
) -> None:
    settings, _ = superuser
    with connect_as(settings.user, settings.name) as connection:
        row = connection.execute(
            "SELECT rolcanlogin FROM pg_roles WHERE rolname = %s", (nologin_role,)
        ).fetchone()
    assert row == (False,)


def test_only_the_right_roles_may_call_the_functions(
    migrated_database: str, superuser: Superuser, connect_as: ConnectAs
) -> None:
    # Decision D: the functions are the only doors. The owner can't call the pick
    # function: it never inherits the definer (INHERIT FALSE, item 79).
    settings, _ = superuser
    roles = [DEFINER_ROLE, OWNER_ROLE, SETTINGS_ROLE, TASKS_ROLE]
    with connect_as(settings.user, migrated_database) as connection:
        rows = connection.execute(CALLERS, (roles,)).fetchall()
    assert rows == [
        (DEFINER_ROLE, True, True),
        (OWNER_ROLE, False, True),
        (SETTINGS_ROLE, False, False),
        # The lookup: job 9 (the lookup function's EXECUTE taken from clearbuy_tasks).
        (TASKS_ROLE, True, False),
    ]


def test_both_functions_belong_to_the_definer_and_run_as_it(
    migrated_database: str, superuser: Superuser, connect_as: ConnectAs
) -> None:
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        rows = connection.execute(FUNCTION_OWNERS).fetchall()
    assert rows == [
        ("pick_next_task", DEFINER_ROLE, True),
        ("tenant_id_for_name", DEFINER_ROLE, True),
    ]


def _submit(client: TestClient) -> None:
    reply = client.post(
        "/v1/purchases", json=SUBMIT, headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    assert reply.status_code == 202


def test_only_tasks_and_settings_may_call_write_event(
    migrated_database: str, superuser: Superuser, connect_as: ConnectAs
) -> None:
    # Items 93 and 154: the doors into records; clearbuy_records owns it.
    settings, _ = superuser
    roles = [DEFINER_ROLE, OWNER_ROLE, RECORDS_ROLE, SETTINGS_ROLE, TASKS_ROLE]
    with connect_as(settings.user, migrated_database) as connection:
        rows = connection.execute(RECORD_CALLERS, (roles,)).fetchall()
    assert rows == [
        (DEFINER_ROLE, False),
        (OWNER_ROLE, False),
        (RECORDS_ROLE, True),
        (SETTINGS_ROLE, True),
        (TASKS_ROLE, True),
    ]


def test_write_event_belongs_to_clearbuy_records_and_runs_as_it(
    migrated_database: str, superuser: Superuser, connect_as: ConnectAs
) -> None:
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        rows = connection.execute(RECORD_FUNCTION_OWNERS).fetchall()
    assert rows == [("write_event", RECORDS_ROLE, True)]


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param(RECORD_COUNT, id="read"),
        pytest.param(
            "INSERT INTO records.events (trace_id, step_id, part, operation, outcome)"
            " VALUES ('0123456789abcdef0123456789abcdef', '0123456789abcdef',"
            " 'L1', 'purchase_submitted', 'ok')",
            id="write",
        ),
    ],
)
def test_clearbuy_tasks_cannot_read_or_write_records_directly(
    migrated_database: str, connect_as: ConnectAs, statement: str
) -> None:
    # Done when (#23): only records.write_event may write; nobody reads (E6).
    with connect_as(TASKS_ROLE, migrated_database) as connection:
        with pytest.raises(InsufficientPrivilege):
            connection.execute(statement)


def test_test_co_sees_no_kab_records(
    seeded_client: TestClient, migrated_database: str, connect_as: ConnectAs
) -> None:
    # Done when (#23): a query as Test Co. sees no KAB records. Read as the
    # owner, the only role that may read records, under each tenant's badge.
    _submit(seeded_client)
    with connect_as(OWNER_ROLE, migrated_database) as connection:
        kab_id = connection.execute(TENANT_FOR_NAME, ("KAB Company",)).fetchone()
        test_co_id = connection.execute(TENANT_FOR_NAME, ("Test Co.",)).fetchone()
        assert kab_id is not None and test_co_id is not None
        assert connection.execute(RECORD_COUNT).fetchone() == (0,)
        connection.execute(BADGE_ON, test_co_id)
        assert connection.execute(RECORD_COUNT).fetchone() == (0,)
        connection.execute(BADGE_ON, kab_id)
        assert connection.execute(RECORD_COUNT).fetchone() == (1,)


def test_the_default_partition_is_empty(
    seeded_client: TestClient,
    migrated_database: str,
    superuser: Superuser,
    connect_as: ConnectAs,
) -> None:
    # Done when (#23): records reach their month's partition, never DEFAULT.
    _submit(seeded_client)
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        assert connection.execute(RECORD_COUNT).fetchone() == (1,)
        default = "SELECT count(*) FROM records.events_default"
        assert connection.execute(default).fetchone() == (0,)


def test_an_insert_through_the_parent_needs_rights_on_the_parent_only(
    seeded_client: TestClient,
    migrated_database: str,
    superuser: Superuser,
    connect_as: ConnectAs,
) -> None:
    # E6: with INSERT taken off every partition, the submit's record still lands.
    with connect_as(OWNER_ROLE, migrated_database) as owner:
        owner.execute(PARTITION_INSERT_OFF)
    _submit(seeded_client)
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        assert connection.execute(RECORD_COUNT).fetchone() == (1,)
