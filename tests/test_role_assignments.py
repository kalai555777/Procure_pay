"""Tests for POST and DELETE /v1/role-assignments (M2-03, L1 calling L2)."""

import threading
import time
from collections.abc import Callable
from typing import Any

import psycopg
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db
from procure_pay.models import RoleAssignment

type ConnectAs = Callable[[str, str], psycopg.Connection[Any]]
type IssueToken = Callable[..., str]

URL = "/v1/role-assignments"
ADMIN_ROLE = "tenant_administrator"
# Records are read as the superuser: no app role may read them.
RECORDS = (
    "SELECT operation, identity_id, part, task_id FROM records.events"
    " WHERE tenant_id = %s AND part = 'L2' ORDER BY recorded_at"
)
WAITING = (
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE wait_event_type = 'Lock' AND datname = current_database()"
)


def _headers(
    issue_token: IssueToken, tenant_id: str, identity_id: str
) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(tenant_id, identity_id)}"}


def _assign(
    client: TestClient, headers: dict[str, str], identity_id: str, role: str
) -> Any:
    return client.post(
        URL, json={"identity_id": identity_id, "role": role}, headers=headers
    )


def _code(reply: Any) -> tuple[int, str]:
    return reply.status_code, reply.json()["error"]["code"]


def _records(
    connect_as: ConnectAs, superuser: tuple[Any, str], database: str, tenant_id: str
) -> list[tuple[Any, ...]]:
    settings, _ = superuser
    with connect_as(settings.user, database) as connection:
        return connection.execute(RECORDS, (tenant_id,)).fetchall()


def test_a_request_without_a_token_gets_401(client: TestClient) -> None:
    reply = client.post(URL, json={"identity_id": "x", "role": "requester"})
    assert _code(reply) == (401, "identity_missing")


def test_the_administrator_assigns_a_role_once_with_its_record(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
    arun: str,
    connect_as: ConnectAs,
    superuser: tuple[Any, str],
    migrated_database: str,
) -> None:
    kab = seeded["KAB Company"]
    headers = _headers(issue_token, kab, administrator)
    # Manager: test Arun already holds requester from the seed (item 178).
    first = _assign(client, headers, arun, "manager")
    assert first.status_code == 201
    body = first.json()
    assert (body["tenant_id"], body["identity_id"], body["role"]) == (
        kab,
        arun,
        "manager",
    )
    assert body["assigned_by"] == administrator
    # Already held: 200, the same row, nothing changes, no record (item 149).
    again = _assign(client, headers, arun, "manager")
    assert (again.status_code, again.json()) == (200, body)
    records = _records(connect_as, superuser, migrated_database, kab)
    assert records == [("role_assigned", administrator, "L2", None)]


def test_the_administrator_removes_a_role_with_its_record(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
    arun: str,
    settings_factory: sessionmaker[Session],
    connect_as: ConnectAs,
    superuser: tuple[Any, str],
    migrated_database: str,
) -> None:
    kab = seeded["KAB Company"]
    headers = _headers(issue_token, kab, administrator)
    # Manager: test Arun keeps the requester role the seed gave him (178).
    _assign(client, headers, arun, "manager")
    reply = client.delete(f"{URL}/{arun}/manager", headers=headers)
    assert (reply.status_code, reply.content) == (204, b"")
    with settings_factory() as session:
        db.set_tenant(session, kab)
        held = session.scalars(
            select(RoleAssignment.role).where(RoleAssignment.identity_id == arun)
        ).all()
    assert held == ["requester"]
    operations = [
        row[0] for row in _records(connect_as, superuser, migrated_database, kab)
    ]
    assert operations == ["role_assigned", "role_removed"]
    # Not held any more: 404 (item 168).
    again = client.delete(f"{URL}/{arun}/manager", headers=headers)
    assert _code(again) == (404, "role_assignment_not_found")


def test_a_person_without_set_roles_is_refused_on_both_routes(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
    arun: str,
) -> None:
    # The refused case for each route (item 172): Arun is only a requester.
    headers = _headers(issue_token, seeded["KAB Company"], arun)
    assert _code(_assign(client, headers, arun, ADMIN_ROLE)) == (
        403,
        "permission_denied",
    )
    removal = client.delete(f"{URL}/{administrator}/{ADMIN_ROLE}", headers=headers)
    assert _code(removal) == (403, "permission_denied")


def test_the_shape_is_checked_before_the_permission(
    client: TestClient, seeded: dict[str, str], issue_token: IssueToken, arun: str
) -> None:
    # Item 172's order: a bad body or path gets 422 even from Arun, and a
    # made-up role in a good body gets 403, because the policy comes later.
    headers = _headers(issue_token, seeded["KAB Company"], arun)
    assert _code(_assign(client, headers, "", "requester")) == (422, "request_invalid")
    long_path = client.delete(f"{URL}/{'x' * 65}/requester", headers=headers)
    assert _code(long_path) == (422, "request_invalid")
    assert _code(_assign(client, headers, arun, "wizard")) == (403, "permission_denied")


def test_a_role_not_in_the_policy_is_refused_before_anything_is_written(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
    arun: str,
    connect_as: ConnectAs,
    superuser: tuple[Any, str],
    migrated_database: str,
) -> None:
    kab = seeded["KAB Company"]
    headers = _headers(issue_token, kab, administrator)
    assert _code(_assign(client, headers, arun, "wizard")) == (422, "unknown_role")
    removal = client.delete(f"{URL}/{arun}/wizard", headers=headers)
    assert _code(removal) == (422, "unknown_role")
    assert _records(connect_as, superuser, migrated_database, kab) == []


def test_the_last_administrator_cannot_be_removed(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
    connect_as: ConnectAs,
    superuser: tuple[Any, str],
    migrated_database: str,
) -> None:
    kab = seeded["KAB Company"]
    headers = _headers(issue_token, kab, administrator)
    reply = client.delete(f"{URL}/{administrator}/{ADMIN_ROLE}", headers=headers)
    assert _code(reply) == (409, "last_administrator")
    # Nothing deleted, no record (item 171): the administrator can still act.
    assert _assign(client, headers, administrator, ADMIN_ROLE).status_code == 200
    assert _records(connect_as, superuser, migrated_database, kab) == []


def test_one_of_two_administrators_can_be_removed(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
) -> None:
    headers = _headers(issue_token, seeded["KAB Company"], administrator)
    assert _assign(client, headers, "admin-b", ADMIN_ROLE).status_code == 201
    reply = client.delete(f"{URL}/admin-b/{ADMIN_ROLE}", headers=headers)
    assert reply.status_code == 204


def test_a_removal_waits_for_the_lock_then_counts_again(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    administrator: str,
    settings_factory: sessionmaker[Session],
    connect_as: ConnectAs,
    superuser: tuple[Any, str],
    migrated_database: str,
) -> None:
    # Item 171's lock: two administrators, A (the seed's) and B. Another
    # transaction holds the administrator rows when A asks to remove B; A's
    # request waits at the lock. That transaction then removes A and commits;
    # A's request counts again, finds B is the last one, and gets 409.
    kab = seeded["KAB Company"]
    headers = _headers(issue_token, kab, administrator)
    assert _assign(client, headers, "admin-b", ADMIN_ROLE).status_code == 201
    replies: list[Any] = []
    with settings_factory() as holder:
        db.set_tenant(holder, kab)
        holder.scalars(
            select(RoleAssignment.identity_id)
            .where(RoleAssignment.role == ADMIN_ROLE)
            .with_for_update()
        ).all()
        request = threading.Thread(
            target=lambda: replies.append(
                client.delete(f"{URL}/admin-b/{ADMIN_ROLE}", headers=headers)
            )
        )
        request.start()
        settings, _ = superuser
        waiting = 0
        with connect_as(settings.user, migrated_database) as watcher:
            # L2's statements stop after 1 second, so release well before it.
            for _ in range(16):
                row = watcher.execute(WAITING).fetchone()
                assert row is not None
                waiting = row[0]
                if waiting:
                    break
                time.sleep(0.05)
        holder.execute(
            delete(RoleAssignment).where(RoleAssignment.identity_id == administrator)
        )
        holder.commit()
    request.join()
    assert waiting == 1
    assert _code(replies[0]) == (409, "last_administrator")
