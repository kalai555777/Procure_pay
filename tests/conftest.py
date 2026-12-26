"""Shared test fixtures: the roles, a fresh database, sessions under each role.

The tests service logs in as the superuser. These fixtures make the roles once,
create each test's database as the superuser with the shared database's gate
rules, run the migrations as clearbuy_owner, and leave the default login as
clearbuy_tasks, as the api service and the worker use (M1-17). Tests that touch
tables directly wear a tenant badge (the badge fixture), because row-level
security shows nothing without one (M1-18). Requests to /v1 carry a token from
the laptop's token maker, issued as clearbuy_settings (M2-02, items 114 and 131).
"""

import functools
import os
import uuid
from collections.abc import Callable, Iterator
from typing import Protocol

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import TupleRow
from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from procure_pay import db, seed, setup_database
from procure_pay.graph import run_task_for_tenant
from procure_pay.identity.make_token import make_token
from procure_pay.identity.permissions import get_settings_factory
from procure_pay.identity.signer import load_private_key
from procure_pay.main import app
from procure_pay.models import Purchase, Task, Tenant
from procure_pay.purchases import get_session
from procure_pay.setup_database import OWNER_ROLE, SETTINGS_ROLE, TASKS_ROLE

type ConnectAs = Callable[[str, str], psycopg.Connection[TupleRow]]
type Login = Callable[[str], None]
type Superuser = tuple[db.DatabaseSettings, str]
type Badge = Callable[[Session, str], None]
type RunGraph = Callable[[str, str], None]


class IssueToken(Protocol):
    """Issue a laptop token for a tenant ID, by default for test Arun."""

    def __call__(
        self, tenant_id: str, identity_id: str = ..., now: int | None = None
    ) -> str: ...


KAB_TEST = "t-kabtest001"


def _connect(
    settings: db.DatabaseSettings, user: str, password: str, dbname: str
) -> psycopg.Connection[TupleRow]:
    # An autocommit connection as one login to one database.
    return psycopg.connect(
        host=settings.host,
        port=settings.port,
        dbname=dbname,
        user=user,
        password=password,
        autocommit=True,
    )


@pytest.fixture(scope="session")
def superuser() -> Superuser:
    # The tests service's own login, kept before any fixture switches it.
    return db.load_settings(), os.environ["DATABASE_PASSWORD"]


@pytest.fixture(scope="session")
def role_passwords(superuser: Superuser) -> dict[str, str]:
    # Make the four roles once per test run (they don't exist yet in CI).
    settings, password = superuser
    passwords = setup_database.read_passwords()
    with _connect(settings, settings.user, password, settings.name) as connection:
        setup_database.ensure_roles(connection, passwords)
    return passwords


@pytest.fixture(scope="session")
def connect_as(superuser: Superuser, role_passwords: dict[str, str]) -> ConnectAs:
    # Open a connection as any role (or the superuser), never via the environment.
    settings, password = superuser
    passwords = {settings.user: password, **role_passwords}

    def open_connection(role: str, dbname: str) -> psycopg.Connection[TupleRow]:
        return _connect(settings, role, passwords[role], dbname)

    return open_connection


@pytest.fixture
def login(monkeypatch: pytest.MonkeyPatch, role_passwords: dict[str, str]) -> Login:
    # Switch the default login that db.py reads (undone after each test).
    def switch(role: str) -> None:
        monkeypatch.setenv("DATABASE_USER", role)
        monkeypatch.setenv("DATABASE_PASSWORD", role_passwords[role])

    return switch


def _badge_on_begin(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    # At the start of every transaction, put the test's tenant badge back on.
    connection.execute(
        text("SELECT set_config('app.tenant_id', :tenant, true)"),
        {"tenant": session.info["test_tenant"]},
    )


@pytest.fixture
def badge() -> Badge:
    # Tests read and write tables directly, so they wear a badge as the app does
    # (db.set_tenant): now, and again at the start of each later transaction.
    def wear(session: Session, tenant_id: str) -> None:
        if "test_tenant" not in session.info:
            event.listen(session, "after_begin", _badge_on_begin)
        session.info["test_tenant"] = tenant_id
        if session.in_transaction():
            db.set_tenant(session, tenant_id)

    return wear


@pytest.fixture
def alembic_cfg() -> Config:
    config = Config()
    config.set_main_option("script_location", "migrations")
    return config


@pytest.fixture
def empty_database(
    monkeypatch: pytest.MonkeyPatch,
    superuser: Superuser,
    connect_as: ConnectAs,
    login: Login,
) -> Iterator[str]:
    settings, _ = superuser
    name = f"test_{uuid.uuid4().hex[:8]}"
    database = sql.Identifier(name)
    with connect_as(settings.user, settings.name) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(database))
        setup_database.set_database_rights(
            connection, name, setup_database.SHARED_DATABASE_ROLES
        )
    monkeypatch.setenv("DATABASE_NAME", name)
    login(TASKS_ROLE)
    try:
        yield name
    finally:
        with connect_as(settings.user, settings.name) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(database)
            )


@pytest.fixture
def empty_database_as_owner(empty_database: str, login: Login) -> str:
    login(OWNER_ROLE)
    return empty_database


@pytest.fixture
def migrated_database(empty_database: str, alembic_cfg: Config, login: Login) -> str:
    login(OWNER_ROLE)
    command.upgrade(alembic_cfg, "head")
    login(TASKS_ROLE)
    return empty_database


@pytest.fixture
def migrated_database_as_owner(migrated_database: str, login: Login) -> str:
    login(OWNER_ROLE)
    return migrated_database


@pytest.fixture
def session(migrated_database: str) -> Iterator[Session]:
    engine = db.create_app_engine(db.load_settings())
    try:
        with db.create_session_factory(engine)() as test_session:
            yield test_session
    finally:
        engine.dispose()


@pytest.fixture
def owner_session(
    migrated_database: str, superuser: Superuser, role_passwords: dict[str, str]
) -> Iterator[Session]:
    # Set-up data (tenants, the seed) is clearbuy_owner's work. The password
    # goes in the URL: db.py's hook would send the default login's password.
    settings, _ = superuser
    engine = create_engine(
        URL.create(
            drivername="postgresql+psycopg",
            username=OWNER_ROLE,
            password=role_passwords[OWNER_ROLE],
            host=settings.host,
            port=settings.port,
            database=migrated_database,
        )
    )
    try:
        with db.create_session_factory(engine)() as owner:
            yield owner
    finally:
        engine.dispose()


# Test Arun's identity: a test-only constant since fixed_identity.py went (item 130).
REQUESTER = "6f1c2e9a-3b7d-4e2a-9c5f-0d8b7a1e4c23"


@pytest.fixture
def queued_task(session: Session, owner_session: Session, badge: Badge) -> Task:
    # Under FORCE even the owner needs a badge. Both sessions keep KAB's test
    # badge for the rest of the test, so its checks see KAB's rows.
    badge(owner_session, KAB_TEST)
    owner_session.add(Tenant(tenant_id=KAB_TEST, name="KAB Company"))
    owner_session.commit()
    badge(session, KAB_TEST)
    session.add(
        Purchase(
            tenant_id=KAB_TEST,
            purchase_number="CB-3105",
            requester=REQUESTER,
            request_details={"summary": "Renew Solid licences"},
            stage="ST1",
            status="in_progress",
        )
    )
    session.flush()
    task = Task(
        tenant_id=KAB_TEST,
        task_id="CB-3105-T01",
        purchase_number="CB-3105",
        requester=REQUESTER,
        status="queued",
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
    )
    session.add(task)
    session.commit()
    return task


@pytest.fixture
def settings_factory(
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
    role_passwords: dict[str, str],
) -> Iterator[sessionmaker[Session]]:
    # L2's real pool (1-second limits), as clearbuy_settings, on this
    # test's database (CF-113 items 144, 164).
    monkeypatch.setenv("SETTINGS_DATABASE_USER", SETTINGS_ROLE)
    monkeypatch.setenv("SETTINGS_DATABASE_PASSWORD", role_passwords[SETTINGS_ROLE])
    engine = db.create_settings_engine(db.load_settings(db.SETTINGS_LOGIN.user))
    try:
        yield db.create_session_factory(engine)
    finally:
        engine.dispose()


@pytest.fixture
def client(
    migrated_database: str, settings_factory: sessionmaker[Session]
) -> Iterator[TestClient]:
    engine = db.create_app_engine(db.load_settings())
    factory = db.create_session_factory(engine)

    def _test_session() -> Iterator[Session]:
        with factory() as request_session:
            yield request_session

    app.dependency_overrides[get_session] = _test_session
    app.dependency_overrides[get_settings_factory] = lambda: settings_factory
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


@pytest.fixture
def seeded(owner_session: Session) -> dict[str, str]:
    # The seed's tenants, name to ID: their IDs are random, so tests ask here.
    return seed.seed(owner_session)


@pytest.fixture
def issue_token(
    migrated_database: str, superuser: Superuser, role_passwords: dict[str, str]
) -> Iterator[IssueToken]:
    # The token maker as the token service runs it: L2's own login (item 124).
    settings, _ = superuser
    engine = create_engine(
        URL.create(
            drivername="postgresql+psycopg",
            username=SETTINGS_ROLE,
            password=role_passwords[SETTINGS_ROLE],
            host=settings.host,
            port=settings.port,
            database=migrated_database,
        )
    )
    factory = db.create_session_factory(engine)

    def issue(
        tenant_id: str, identity_id: str = REQUESTER, now: int | None = None
    ) -> str:
        with factory() as settings_session:
            key = load_private_key()
            return make_token(settings_session, tenant_id, identity_id, key, now)

    try:
        yield issue
    finally:
        engine.dispose()


@pytest.fixture
def seeded_client(
    client: TestClient, seeded: dict[str, str], issue_token: IssueToken
) -> TestClient:
    # Every request from this client carries test Arun's KAB token (item 122).
    token = issue_token(seeded["KAB Company"])
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def session_factory(migrated_database: str) -> Iterator[sessionmaker[Session]]:
    engine = db.create_app_engine(db.load_settings())
    try:
        yield db.create_session_factory(engine)
    finally:
        engine.dispose()


@pytest.fixture
def run_graph(migrated_database: str) -> Iterator[RunGraph]:
    # The real run function (one checkpoint connection per task, its tenant
    # set), bound to a checkpoint pool, as worker.main() does.
    pool = db.create_checkpoint_pool(db.load_settings())
    pool.open(wait=True, timeout=10)
    try:
        yield functools.partial(run_task_for_tenant, pool)
    finally:
        pool.close()


@pytest.fixture
def administrator() -> str:
    # The seed's first administrator of each tenant (item 150).
    return seed.SEED_ADMINISTRATOR


@pytest.fixture
def arun() -> str:
    # Test Arun's identity, for tests that check who a purchase belongs to.
    return REQUESTER
