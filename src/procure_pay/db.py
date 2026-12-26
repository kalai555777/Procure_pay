"""Database connections for Clearbuy: settings, passwords, the pools, the tenant."""

import os
from dataclasses import dataclass
from typing import Any, NamedTuple

from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.engine import Dialect, Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import ConnectionPoolEntry


@dataclass(frozen=True)
class DatabaseSettings:
    """Where the database is and who connects; never the password."""

    host: str
    port: int
    name: str
    user: str


class Login(NamedTuple):
    """The names of the environment variables holding one login: never values."""

    user: str
    password: str


# The service's own login, and L2's clearbuy_settings login in the api and the
# worker (CF-113 item 144).
MAIN_LOGIN = Login("DATABASE_USER", "DATABASE_PASSWORD")
SETTINGS_LOGIN = Login("SETTINGS_DATABASE_USER", "SETTINGS_DATABASE_PASSWORD")
# L2's checks get 1 second per attempt (AD-079, CF-113 item 152).
SETTINGS_STATEMENT_TIMEOUT_MS = 1000
SETTINGS_CHECKOUT_SECONDS = 1


def load_settings(user_variable: str = MAIN_LOGIN.user) -> DatabaseSettings:
    """Read the database settings from environment variables."""
    return DatabaseSettings(
        host=os.environ["DATABASE_HOST"],
        port=int(os.environ.get("DATABASE_PORT", "5432")),
        name=os.environ["DATABASE_NAME"],
        user=os.environ[user_variable],
    )


def get_password(variable: str = MAIN_LOGIN.password) -> str:
    """Return the database password for a new connection.

    Called each time a pool opens a connection. Today it reads an
    environment variable; M1-15 replaces it with the IAM login.
    """
    return os.environ[variable]


def _url(settings: DatabaseSettings) -> URL:
    return URL.create(
        drivername="postgresql+psycopg",
        username=settings.user,
        host=settings.host,
        port=settings.port,
        database=settings.name,
    )


def _provide_password(engine: Engine, variable: str) -> None:
    # Every new connection asks get_password() afresh (M1-15's IAM token).
    @event.listens_for(engine, "do_connect")
    def _password(
        dialect: Dialect,
        conn_rec: ConnectionPoolEntry,
        cargs: tuple[Any, ...],
        cparams: dict[str, Any],
    ) -> None:
        cparams["password"] = get_password(variable)


def create_app_engine(settings: DatabaseSettings) -> Engine:
    """Create SQLAlchemy's engine and pool for Clearbuy's own code."""
    engine = create_engine(
        _url(settings),
        pool_size=5,
        max_overflow=0,
        pool_pre_ping=True,
    )
    _provide_password(engine, MAIN_LOGIN.password)
    return engine


def create_settings_engine(settings: DatabaseSettings) -> Engine:
    """Create L2's engine and pool, logged in as clearbuy_settings (item 144).

    Two connections at most. Each statement is stopped by PostgreSQL after
    1 second, and waiting for a free connection is limited to 1 second
    (item 152); the caller retries once and otherwise answers no.
    """
    engine = create_engine(
        _url(settings),
        pool_size=2,
        max_overflow=0,
        pool_pre_ping=True,
        pool_timeout=SETTINGS_CHECKOUT_SECONDS,
        # Set on every new connection: PostgreSQL ends a longer statement.
        connect_args={
            "options": f"-c statement_timeout={SETTINGS_STATEMENT_TIMEOUT_MS}"
        },
    )
    _provide_password(engine, SETTINGS_LOGIN.password)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create the factory that hands out SQLAlchemy sessions."""
    return sessionmaker(bind=engine, expire_on_commit=False)


def set_tenant(session: Session, tenant_id: str) -> None:
    """Set the tenant for the session's current transaction only.

    Row-level security then shows and accepts only this tenant's rows until
    the transaction ends (Chapter 17.5, CF-113 item 68).
    """
    # true = is_local: the setting ends with the transaction, like SET LOCAL.
    session.execute(
        text("SELECT set_config('app.tenant_id', :tenant, true)"),
        {"tenant": tenant_id},
    )


def set_connection_tenant(connection: Connection[DictRow], tenant_id: str) -> None:
    """Set the tenant for a whole checkpoint connection (CF-113 item 69).

    LangGraph's connections use autocommit, so a transaction-only setting
    would end after one statement. The pool's reset clears it on return.
    """
    # false = for the whole connection: only ever on a checkpoint connection.
    connection.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_id,))


def _clear_tenant(connection: Connection[DictRow]) -> None:
    # The checkpoint pool's reset, run on every return. Empty means no tenant
    # (NULLIF in the policies); if this fails, the pool discards the connection.
    connection.execute("SELECT set_config('app.tenant_id', '', false)")


def _checkpoint_connect_kwargs() -> dict[str, Any]:
    """Return the per-connection settings for the checkpoint pool.

    LangGraph's saver needs autocommit, so each checkpoint is saved at once,
    and dict rows, because it reads columns by name.
    """
    return {
        "password": get_password(),
        "autocommit": True,
        "row_factory": dict_row,
    }


def create_checkpoint_pool(
    settings: DatabaseSettings,
) -> ConnectionPool[Connection[DictRow]]:
    """Create psycopg's pool for LangGraph's checkpoint saver."""
    conninfo = make_conninfo(
        host=settings.host,
        port=str(settings.port),
        dbname=settings.name,
        user=settings.user,
        # LangGraph tables live in the tasks schema (Chapter 17.2).
        options="-c search_path=tasks",
    )
    return ConnectionPool(
        conninfo,
        connection_class=Connection[DictRow],
        kwargs=_checkpoint_connect_kwargs,
        # Clears the tenant every time a connection comes back (item 69).
        reset=_clear_tenant,
        min_size=1,
        max_size=4,
        open=False,
    )
