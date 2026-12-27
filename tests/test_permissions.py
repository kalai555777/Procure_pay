"""Tests for L2's permission check and the role assignments table (M2-03)."""

import contextlib
import time
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db
from procure_pay.errors import ClearbuyError
from procure_pay.identity import permissions
from procure_pay.identity.check import IdentityContext
from procure_pay.models import RoleAssignment
from procure_pay.policy import UnknownActionError, load_policy
from procure_pay.setup_database import TASKS_ROLE

type ConnectAs = Callable[[str, str], psycopg.Connection[Any]]

# Item 143: job 5's default privileges, and nothing for anyone else.
RIGHTS = (
    "SELECT grantee, string_agg(privilege_type, ', ' ORDER BY privilege_type)"
    " FROM information_schema.role_table_grants"
    " WHERE table_schema = 'settings' AND table_name = 'role_assignments'"
    " AND grantee <> 'clearbuy_owner'"
    " GROUP BY grantee ORDER BY grantee"
)
# Item 115: the agents' login may not read or change role assignments.
TASKS_TRIES = [
    "SELECT count(*) FROM settings.role_assignments",
    "INSERT INTO settings.role_assignments (tenant_id, identity_id, role,"
    " assigned_by) VALUES ('t-kabtest001', 'x', 'requester', 'x')",
    "UPDATE settings.role_assignments SET role = 'requester'",
    "DELETE FROM settings.role_assignments",
]


def _person(tenant_id: str, identity_id: str) -> IdentityContext:
    return IdentityContext(
        identity_id=identity_id,
        tenant_id=tenant_id,
        kind="person",
        client="clearbuy-test",
        teams=(),
        confirmed_by=("pwd",),
        issued_at=0,
        expires_at=0,
    )


@contextlib.contextmanager
def _no_session() -> Iterator[None]:
    yield None


def _stand_in_factory() -> sessionmaker[Session]:
    # For tests that replace roles_of: no database is touched.
    factory: Any = _no_session
    return factory  # type: ignore[no-any-return]


def test_the_seeded_administrator_may_set_roles(
    settings_factory: sessionmaker[Session], seeded: dict[str, str], administrator: str
) -> None:
    kab = _person(seeded["KAB Company"], administrator)
    assert permissions.is_allowed(settings_factory, load_policy(), kab, "set_roles")


def test_a_person_without_the_action_is_refused(
    settings_factory: sessionmaker[Session], seeded: dict[str, str], arun: str
) -> None:
    arun_at_kab = _person(seeded["KAB Company"], arun)
    with pytest.raises(ClearbuyError) as refused:
        permissions.ensure_allowed(
            settings_factory, load_policy(), arun_at_kab, "set_roles"
        )
    assert (refused.value.code, refused.value.status_code) == ("permission_denied", 403)


def test_roles_are_read_under_the_tenant_badge(
    settings_factory: sessionmaker[Session], seeded: dict[str, str]
) -> None:
    # Both seeded tenants have role rows; KAB's badge shows only KAB's two:
    # its administrator and test Arun as requester (item 178).
    with settings_factory() as session:
        db.set_tenant(session, seeded["KAB Company"])
        tenants = session.scalars(select(RoleAssignment.tenant_id)).all()
    assert tenants == [seeded["KAB Company"]] * 2


def test_the_check_retries_once_then_answers_no(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def failing(session: Session, tenant_id: str, identity_id: str) -> list[str]:
        calls.append(identity_id)
        raise OperationalError("SELECT 1", {}, Exception("canceled"))

    monkeypatch.setattr(permissions, "roles_of", failing)
    with pytest.raises(ClearbuyError) as refused:
        permissions.is_allowed(
            _stand_in_factory(),
            load_policy(),
            _person("t-kabtest001", "a"),
            "set_roles",
        )
    # One try and one retry, then no (AD-079, item 152).
    assert len(calls) == 2
    assert (refused.value.code, refused.value.status_code) == (
        "permission_check_failed",
        403,
    )


def test_one_failed_attempt_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[Exception | list[str]] = [
        PoolTimeoutError(),
        ["tenant_administrator"],
    ]

    def flaky(session: Session, tenant_id: str, identity_id: str) -> list[str]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(permissions, "roles_of", flaky)
    assert permissions.is_allowed(
        _stand_in_factory(), load_policy(), _person("t-kabtest001", "a"), "set_roles"
    )


@pytest.mark.parametrize(
    ("roles", "scopes"),
    [
        (["requester"], {"their_own_requests"}),
        (["requester", "procurement"], {"their_own_requests", "all_purchases"}),
        (["manager", "requester"], {"their_own_requests"}),
    ],
    ids=["requester", "requester and procurement", "manager and requester"],
)
def test_ensure_can_see_returns_the_scopes_that_have_a_filter(
    monkeypatch: pytest.MonkeyPatch, roles: list[str], scopes: set[str]
) -> None:
    monkeypatch.setattr(permissions, "roles_of", lambda session, tenant, who: roles)
    seen = permissions.ensure_can_see(
        _stand_in_factory(), load_policy(), _person("t-kabtest001", "a")
    )
    assert seen == scopes


@pytest.mark.parametrize(
    "roles",
    [[], ["tenant_administrator"], ["manager"]],
    ids=["no role", "administrator only", "manager only"],
)
def test_ensure_can_see_refuses_someone_who_sees_no_purchases(
    monkeypatch: pytest.MonkeyPatch, roles: list[str]
) -> None:
    # A manager's team scope has no filter yet, so it counts as none (174).
    monkeypatch.setattr(permissions, "roles_of", lambda session, tenant, who: roles)
    with pytest.raises(ClearbuyError) as refused:
        permissions.ensure_can_see(
            _stand_in_factory(), load_policy(), _person("t-kabtest001", "a")
        )
    assert (refused.value.code, refused.value.status_code) == (
        "permission_denied",
        403,
    )


def test_ensure_can_see_retries_once_then_answers_no(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def failing(session: Session, tenant_id: str, identity_id: str) -> list[str]:
        calls.append(identity_id)
        raise OperationalError("SELECT 1", {}, Exception("canceled"))

    monkeypatch.setattr(permissions, "roles_of", failing)
    with pytest.raises(ClearbuyError) as refused:
        permissions.ensure_can_see(
            _stand_in_factory(), load_policy(), _person("t-kabtest001", "a")
        )
    assert len(calls) == 2
    assert refused.value.code == "permission_check_failed"


def test_test_arun_sees_his_own_requests_through_the_seeded_row(
    settings_factory: sessionmaker[Session], seeded: dict[str, str], arun: str
) -> None:
    # The real register, through L2's real pool (items 176, 178).
    arun_at_kab = _person(seeded["KAB Company"], arun)
    seen = permissions.ensure_can_see(settings_factory, load_policy(), arun_at_kab)
    assert seen == {"their_own_requests"}


def test_an_undefined_action_fails_before_any_database_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(session: Session, tenant_id: str, identity_id: str) -> list[str]:
        pytest.fail("roles_of must not run for an undefined action")

    monkeypatch.setattr(permissions, "roles_of", never)
    with pytest.raises(UnknownActionError):
        permissions.is_allowed(
            _stand_in_factory(),
            load_policy(),
            _person("t-kabtest001", "a"),
            "set_rolez",
        )


def test_a_statement_past_one_second_is_cancelled(
    settings_factory: sessionmaker[Session],
) -> None:
    # PostgreSQL itself stops it (item 152): QueryCanceled, well before 2 s.
    started = time.monotonic()
    with settings_factory() as session, pytest.raises(OperationalError) as cancelled:
        session.execute(text("SELECT pg_sleep(2)"))
    assert isinstance(cancelled.value.orig, psycopg.errors.QueryCanceled)
    assert time.monotonic() - started < 2


def test_clearbuy_settings_has_exactly_its_four_rights(
    migrated_database: str, superuser: tuple[Any, str], connect_as: ConnectAs
) -> None:
    # A change to job 5's default privileges fails here (item 143).
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        rows = connection.execute(RIGHTS).fetchall()
    assert rows == [("clearbuy_settings", "DELETE, INSERT, SELECT, UPDATE")]


@pytest.mark.parametrize("statement", TASKS_TRIES)
def test_clearbuy_tasks_cannot_read_or_change_role_assignments(
    migrated_database: str, connect_as: ConnectAs, statement: str
) -> None:
    with connect_as(TASKS_ROLE, migrated_database) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(statement)
