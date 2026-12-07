"""Tests for POST /v1/purchases (CB-3105)."""

import re
import uuid
from collections.abc import Callable
from datetime import UTC
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Row, func, select, text
from sqlalchemy.orm import Session

from procure_pay.fixed_identity import FIXED_REQUESTER_ID, FIXED_TENANT_NAME
from procure_pay.main import app
from procure_pay.models import Purchase, PurchaseCounter, Task

type Badge = Callable[[Session, str], None]

BODY = {"summary": "Renew the Solid design licence for 12 seats"}
URL = "/v1/purchases"
REQUEST_ID = re.compile(r"req-[0-9a-f]{16}")
STEP_ID = re.compile(r"[0-9a-f]{16}")
# Every record the badge's tenant can see, with the partition each lives in.
RECORDS = (
    "SELECT tenant_id, trace_id, request_id, task_id, step_id, parent_step_id,"
    " identity_id, part, operation, outcome, recorded_at,"
    " tableoid::regclass::text AS partition FROM records.events"
)


def _headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid.uuid4())}


def _wear_kab(session: Session, badge: Badge) -> None:
    # The seed's KAB ID is random: look it up, then wear its badge to check.
    kab: str = session.scalars(
        text("SELECT * FROM tasks.tenant_id_for_name(:name)"),
        {"name": FIXED_TENANT_NAME},
    ).one()
    badge(session, kab)


def test_submit_saves_cb_3105_and_its_task(
    seeded_client: TestClient, session: Session, badge: Badge
) -> None:
    reply = seeded_client.post(URL, json=BODY, headers=_headers())
    assert reply.status_code == 202
    data = reply.json()
    assert data["purchase_number"] == "CB-3105"
    assert data["task_id"] == "CB-3105-T01"
    assert REQUEST_ID.fullmatch(data["request_id"])
    _wear_kab(session, badge)
    session.expire_all()
    purchase = session.scalars(select(Purchase)).one()
    assert purchase.stage == "ST1"
    assert purchase.status == "in_progress"
    assert purchase.requester == FIXED_REQUESTER_ID
    assert purchase.request_details == BODY
    task = session.scalars(select(Task)).one()
    assert task.status == "queued"
    assert task.version == 1
    assert task.purchase_number == "CB-3105"
    assert task.trace_id.startswith(data["request_id"][4:])
    counter = session.get(PurchaseCounter, purchase.tenant_id)
    assert counter is not None
    assert counter.next_number == 3106


def test_the_next_submit_gets_cb_3106(seeded_client: TestClient) -> None:
    seeded_client.post(URL, json=BODY, headers=_headers())
    reply = seeded_client.post(
        URL, json={"summary": "Another request"}, headers=_headers()
    )
    assert reply.json()["purchase_number"] == "CB-3106"
    assert reply.json()["task_id"] == "CB-3106-T01"


def test_a_repeat_gets_the_identical_reply(
    seeded_client: TestClient, session: Session, badge: Badge
) -> None:
    headers = _headers()
    first = seeded_client.post(URL, json=BODY, headers=headers)
    second = seeded_client.post(URL, json=BODY, headers=headers)
    assert second.status_code == 202
    assert second.json() == first.json()
    _wear_kab(session, badge)
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(Task)) == 1


def test_the_same_key_with_another_body_is_refused(
    seeded_client: TestClient,
) -> None:
    headers = _headers()
    seeded_client.post(URL, json=BODY, headers=headers)
    reply = seeded_client.post(URL, json={"summary": "Something else"}, headers=headers)
    assert reply.status_code == 409
    error = reply.json()["error"]
    assert error["code"] == "idempotency_key_reused"
    assert REQUEST_ID.fullmatch(error["request_id"])


def test_a_missing_key_is_refused(seeded_client: TestClient) -> None:
    reply = seeded_client.post(URL, json=BODY)
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == "idempotency_key_missing"


def test_a_key_that_is_not_a_uuid_is_refused(seeded_client: TestClient) -> None:
    reply = seeded_client.post(URL, json=BODY, headers=_headers("not-a-uuid"))
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == "idempotency_key_invalid"


def test_other_fields_are_refused_and_nothing_is_saved(
    seeded_client: TestClient, session: Session, badge: Badge
) -> None:
    sent = {"summary": "A request", "price": 10}
    reply = seeded_client.post(URL, json=sent, headers=_headers())
    assert reply.status_code == 422
    assert reply.json()["error"]["code"] == "request_invalid"
    # With KAB's badge, so "nothing saved" means nothing, not "nothing visible".
    _wear_kab(session, badge)
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(Task)) == 0


def test_without_kab_the_service_is_not_ready(client: TestClient) -> None:
    reply = client.post(URL, json=BODY, headers=_headers())
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "fixed_tenant_unavailable"


def _kab_records(owner: Session, badge: Badge) -> tuple[str, list[Row[Any]]]:
    # No app role may read records (M1-23, E6): read them as clearbuy_owner,
    # which under FORCE sees only the tenant on its badge, KAB's here.
    kab: str = owner.scalars(
        text("SELECT * FROM tasks.tenant_id_for_name(:name)"),
        {"name": FIXED_TENANT_NAME},
    ).one()
    badge(owner, kab)
    return kab, list(owner.execute(text(RECORDS)).all())


def test_the_submit_leaves_one_record_with_its_ids(
    seeded_client: TestClient, owner_session: Session, badge: Badge
) -> None:
    # Done when (#23): the "purchase submitted" record carries its IDs.
    data = seeded_client.post(URL, json=BODY, headers=_headers()).json()
    kab, rows = _kab_records(owner_session, badge)
    assert len(rows) == 1
    record = rows[0]
    task = owner_session.scalars(select(Task)).one()
    assert record.tenant_id == kab
    assert record.request_id == data["request_id"]
    assert record.trace_id == task.trace_id
    assert record.task_id == "CB-3105-T01"
    assert STEP_ID.fullmatch(record.step_id)
    assert record.parent_step_id is None or STEP_ID.fullmatch(record.parent_step_id)
    assert (record.identity_id, record.part, record.operation, record.outcome) == (
        FIXED_REQUESTER_ID,
        "L1",
        "purchase_submitted",
        "ok",
    )
    month = record.recorded_at.astimezone(UTC).strftime("%Y_%m")
    assert record.partition == f"records.events_{month}"


def test_a_repeat_writes_no_second_record(
    seeded_client: TestClient, owner_session: Session, badge: Badge
) -> None:
    headers = _headers()
    seeded_client.post(URL, json=BODY, headers=headers)
    seeded_client.post(URL, json=BODY, headers=headers)
    _, rows = _kab_records(owner_session, badge)
    assert len(rows) == 1


def test_a_failed_submit_leaves_no_record(
    seeded_client: TestClient, owner_session: Session, badge: Badge
) -> None:
    # CB-3105 is taken, so saving the purchase fails; the record written in the
    # same transaction must be undone with it (Chapter 15.3).
    kab, _ = _kab_records(owner_session, badge)
    owner_session.add(
        Purchase(
            tenant_id=kab,
            purchase_number="CB-3105",
            requester=FIXED_REQUESTER_ID,
            request_details={"summary": "Already here"},
            stage="ST1",
            status="in_progress",
        )
    )
    owner_session.commit()
    reply = TestClient(app, raise_server_exceptions=False).post(
        URL, json=BODY, headers=_headers()
    )
    assert reply.status_code == 500
    _, rows = _kab_records(owner_session, badge)
    assert rows == []
    assert owner_session.scalar(select(func.count()).select_from(Task)) == 0
