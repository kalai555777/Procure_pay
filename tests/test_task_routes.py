"""Tests for GET /v1/tasks/{id} and POST /v1/tasks/{id}/cancel (M2-04)."""

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from procure_pay import task_routes
from procure_pay.models import RoleAssignment, Task

type Badge = Callable[[Session, str], None]
type IssueToken = Callable[..., str]

TASK = "CB-3105-T01"
URL = f"/v1/tasks/{TASK}"
# No app role may read records (M1-23): read as clearbuy_owner with a badge.
CANCEL_RECORDS = (
    "SELECT identity_id, part, operation, outcome, task_id FROM records.events"
    " WHERE operation = 'task_cancelled'"
)


def _submit(seeded_client: TestClient) -> None:
    # Test Arun submits CB-3105; its task CB-3105-T01 is queued.
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    reply = seeded_client.post("/v1/purchases", json={"summary": "x"}, headers=headers)
    assert reply.status_code == 202


def _grant(
    owner: Session, badge: Badge, tenant_id: str, identity_id: str, role: str
) -> None:
    badge(owner, tenant_id)
    owner.add(
        RoleAssignment(
            tenant_id=tenant_id, identity_id=identity_id, role=role, assigned_by="test"
        )
    )
    owner.commit()


def _as(issue_token: IssueToken, tenant_id: str, identity_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(tenant_id, identity_id)}"}


def _code(reply: Any) -> tuple[int, str]:
    return reply.status_code, reply.json()["error"]["code"]


def _task(owner: Session, badge: Badge, kab: str) -> Task:
    badge(owner, kab)
    owner.expire_all()
    return owner.scalars(select(Task).where(Task.task_id == TASK)).one()


def _cancel_records(owner: Session, badge: Badge, kab: str) -> list[tuple[Any, ...]]:
    badge(owner, kab)
    return [tuple(row) for row in owner.execute(text(CANCEL_RECORDS))]


def test_a_request_without_a_token_gets_401(client: TestClient) -> None:
    assert _code(client.get(URL)) == (401, "identity_missing")


def test_arun_reads_his_task(seeded_client: TestClient) -> None:
    # Done when (#34): Arun reads CB-3105's task, with no keys or trace.
    _submit(seeded_client)
    reply = seeded_client.get(URL)
    assert reply.status_code == 200
    data = reply.json()
    assert set(data) == {"task_id", "purchase_number", "status", "created_at"}
    assert (data["task_id"], data["purchase_number"], data["status"]) == (
        TASK,
        "CB-3105",
        "queued",
    )


def test_someone_other_than_the_owner_cannot_read_or_cancel_it(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    owner_session: Session,
    badge: Badge,
) -> None:
    # Done when (#34): Bob, another KAB requester, holds "cancel" but is not
    # the owner, so both routes give the same 404 as a missing task (177).
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    _grant(owner_session, badge, kab, "bob", "requester")
    bob = _as(issue_token, kab, "bob")
    missing = client.get("/v1/tasks/CB-9999-T01", headers=bob)
    assert _code(client.get(URL, headers=bob)) == _code(missing)
    assert _code(missing) == (404, "task_not_found")
    assert _code(client.post(f"{URL}/cancel", headers=bob)) == (404, "task_not_found")
    assert _task(owner_session, badge, kab).status == "queued"


def test_another_tenant_cannot_read_it(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    arun: str,
) -> None:
    # Test Arun's own identity, but at Test Co.: nothing of KAB's is there.
    _submit(seeded_client)
    elsewhere = _as(issue_token, seeded["Test Co."], arun)
    assert _code(client.get(URL, headers=elsewhere)) == (404, "task_not_found")


def test_a_person_without_cancel_is_refused(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    owner_session: Session,
    badge: Badge,
) -> None:
    # Cancel's refused case (items 172, 177): procurement holds no "cancel".
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    _grant(owner_session, badge, kab, "pat", "procurement")
    for who in ("pat", "meera"):
        reply = client.post(f"{URL}/cancel", headers=_as(issue_token, kab, who))
        assert _code(reply) == (403, "permission_denied")
    assert _task(owner_session, badge, kab).status == "queued"


def test_the_owner_cancels_a_queued_task_once_with_its_record(
    seeded_client: TestClient,
    seeded: dict[str, str],
    owner_session: Session,
    badge: Badge,
    arun: str,
) -> None:
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    first = seeded_client.post(f"{URL}/cancel")
    assert (first.status_code, first.json()["status"]) == (200, "cancelled")
    # A repeat: the same reply, and no second record (item 179).
    again = seeded_client.post(f"{URL}/cancel")
    assert (again.status_code, again.json()) == (200, first.json())
    task = _task(owner_session, badge, kab)
    assert (task.status, task.version) == ("cancelled", 2)
    assert _cancel_records(owner_session, badge, kab) == [
        (arun, "L1", "task_cancelled", "ok", TASK)
    ]


@pytest.mark.parametrize("status", ["running", "completed"])
def test_a_running_or_completed_task_cannot_be_cancelled(
    seeded_client: TestClient,
    seeded: dict[str, str],
    owner_session: Session,
    badge: Badge,
    status: str,
) -> None:
    # Only a queued task may be cancelled in M2-04 (item 179).
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    badge(owner_session, kab)
    owner_session.execute(
        text("UPDATE tasks.tasks SET status = :status WHERE task_id = :task"),
        {"status": status, "task": TASK},
    )
    owner_session.commit()
    reply = seeded_client.post(f"{URL}/cancel")
    assert _code(reply) == (409, "task_not_cancellable")
    assert _task(owner_session, badge, kab).status == status
    assert _cancel_records(owner_session, badge, kab) == []


def test_a_task_the_worker_just_took_is_not_cancelled(
    seeded_client: TestClient,
    seeded: dict[str, str],
    owner_session: Session,
    badge: Badge,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The version check lost the race (item 179): 409, and no record.
    _submit(seeded_client)

    def taken(session: Session, task: Task, new_status: str) -> None:
        raise StaleDataError("the worker took it first")

    monkeypatch.setattr(task_routes, "move_task", taken)
    assert _code(seeded_client.post(f"{URL}/cancel")) == (409, "task_not_cancellable")
    assert _cancel_records(owner_session, badge, seeded["KAB Company"]) == []


def test_a_task_id_longer_than_the_column_is_422(seeded_client: TestClient) -> None:
    long_id = "X" * 25
    assert _code(seeded_client.get(f"/v1/tasks/{long_id}")) == (422, "request_invalid")
    reply = seeded_client.post(f"/v1/tasks/{long_id}/cancel")
    assert _code(reply) == (422, "request_invalid")
