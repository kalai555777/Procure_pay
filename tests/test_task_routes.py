"""Tests for the task routes: read and cancel (M2-04), and the stream (M2-05)."""

import gc
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request
from fastapi.responses import Response
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from procure_pay import replies, streams, task_routes
from procure_pay.errors import ClearbuyError
from procure_pay.identity.check import IdentityContext
from procure_pay.main import app
from procure_pay.models import RoleAssignment, Task

type Badge = Callable[[Session, str], None]
type IssueToken = Callable[..., str]

TASK = "CB-3105-T01"
URL = f"/v1/tasks/{TASK}"
STREAM = f"{URL}/stream"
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


# The stream (M2-05, items 186 to 203).


def _chunk(
    factory: sessionmaker[Session], kab: str, text: str, *, is_last: bool = False
) -> None:
    with factory() as writer:
        replies.save_chunk(writer, kab, TASK, text, is_last=is_last)


def _reply(number: int, text: str) -> str:
    return streams.format_event("reply", {"text": text}, number)


def _end(reason: str) -> str:
    return streams.format_event("end", {"reason": reason})


def _open(
    factory: sessionmaker[Session], kab: str, arun: str, cap: streams.StreamCap
) -> Response:
    # The route called directly, so its reply can be held without reading it.
    identity = IdentityContext(
        identity_id=arun,
        tenant_id=kab,
        kind="person",
        client="clearbuy-test",
        teams=(),
        confirmed_by=("pwd",),
        issued_at=0,
        expires_at=0,
    )
    state = SimpleNamespace(stream_cap=cap)
    request = cast("Request", SimpleNamespace(app=SimpleNamespace(state=state)))
    with factory() as check_session:
        return task_routes.stream_task(TASK, request, check_session, identity)


@pytest.fixture
def full_cap() -> Iterator[streams.StreamCap]:
    # A cap with its one slot taken, put back afterwards by hand: pytest's
    # monkeypatch would delete app.state's attribute when it undoes (State
    # keeps its values in _state, not in __dict__).
    real = app.state.stream_cap
    full = streams.StreamCap(1)
    assert full.take()
    app.state.stream_cap = full
    try:
        yield full
    finally:
        app.state.stream_cap = real


def test_the_stream_needs_a_token(client: TestClient) -> None:
    assert _code(client.get(STREAM)) == (401, "identity_missing")


def test_a_bad_last_event_id_is_422_before_the_owner_check(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
) -> None:
    # The form before the permission (items 183, 196); then not-the-owner
    # is the same 404 as a missing task (item 177).
    _submit(seeded_client)
    for bad in ("abc", "-1"):
        reply = seeded_client.get(STREAM, headers={"Last-Event-ID": bad})
        assert _code(reply) == (422, "request_invalid")
    bob = _as(issue_token, seeded["KAB Company"], "bob")
    reply = client.get(STREAM, headers={**bob, "Last-Event-ID": "abc"})
    assert _code(reply) == (422, "request_invalid")
    missing = client.get("/v1/tasks/CB-9999-T01/stream", headers=bob)
    assert _code(missing) == (404, "task_not_found")
    assert _code(client.get(STREAM, headers=bob)) == _code(missing)


def test_the_owner_receives_the_saved_reply_then_its_end(
    seeded_client: TestClient,
    seeded: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    _chunk(session_factory, kab, "First.")
    _chunk(session_factory, kab, "Second.", is_last=True)
    reply = seeded_client.get(STREAM)
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert reply.text == (
        streams.OPENED
        + _reply(1, "First.")
        + _reply(2, "Second.")
        + _end(streams.REPLY_COMPLETE)
    )


def test_a_reconnect_receives_every_later_chunk_once_in_order(
    seeded_client: TestClient,
    seeded: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    # #36's Done when: reconnecting with the last number received.
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    for text_ in ("First.", "Second."):
        _chunk(session_factory, kab, text_)
    _chunk(session_factory, kab, "Third.", is_last=True)
    reply = seeded_client.get(STREAM, headers={"Last-Event-ID": "1"})
    assert reply.text == (
        streams.OPENED
        + _reply(2, "Second.")
        + _reply(3, "Third.")
        + _end(streams.REPLY_COMPLETE)
    )


def test_a_reconnect_with_nothing_more_gets_204_even_when_the_cap_is_full(
    seeded_client: TestClient,
    seeded: dict[str, str],
    session_factory: sessionmaker[Session],
    full_cap: streams.StreamCap,
) -> None:
    # #36's Done when (item 198); 204 needs no slot, so it comes before 503 (196).
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    _chunk(session_factory, kab, "Only.", is_last=True)
    reply = seeded_client.get(STREAM, headers={"Last-Event-ID": "1"})
    assert (reply.status_code, reply.text) == (204, "")


def test_a_closed_task_ends_at_once_and_a_reconnect_to_it_gets_204(
    seeded_client: TestClient,
) -> None:
    # Cancelled with nothing saved: task_closed; reconnecting: 204 (item 198).
    _submit(seeded_client)
    assert seeded_client.post(f"{URL}/cancel").status_code == 200
    first = seeded_client.get(STREAM)
    assert first.text == streams.OPENED + _end(streams.TASK_CLOSED)
    again = seeded_client.get(STREAM, headers={"Last-Event-ID": "0"})
    assert again.status_code == 204


def test_a_stream_past_its_limit_ends_with_time_limit(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #36's Done when, with the 60 seconds set to none for the test (item 191).
    _submit(seeded_client)
    monkeypatch.setattr(streams, "LIMIT_SECONDS", 0.0)
    reply = seeded_client.get(STREAM)
    assert reply.text == streams.OPENED + _end(streams.TIME_LIMIT)


def test_a_full_cap_is_refused_with_503_and_retry_after(
    seeded_client: TestClient, full_cap: streams.StreamCap
) -> None:
    # #36's Done when (items 193, 202).
    _submit(seeded_client)
    reply = seeded_client.get(STREAM)
    assert _code(reply) == (503, "streams_busy")
    assert reply.headers["retry-after"] == "5"
    assert full_cap.open == 1


def test_streams_up_to_the_cap_then_503_and_unread_streams_give_slots_back(
    seeded_client: TestClient,
    seeded: dict[str, str],
    session_factory: sessionmaker[Session],
    arun: str,
) -> None:
    # Item 201: two streams held open, never read, as if each person left
    # before the first byte; a third is refused; dropping them frees both.
    _submit(seeded_client)
    kab = seeded["KAB Company"]
    cap = streams.StreamCap(2)
    held = [_open(session_factory, kab, arun, cap) for _ in range(2)]
    assert cap.open == 2
    with pytest.raises(ClearbuyError) as refused:
        _open(session_factory, kab, arun, cap)
    assert (refused.value.status_code, refused.value.code) == (503, "streams_busy")
    assert cap.open == 2
    held.clear()
    gc.collect()
    assert cap.open == 0
