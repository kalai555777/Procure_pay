"""Tests for the purchase routes: submit, read one, and search (CB-3105)."""

import re
import uuid
from collections.abc import Callable
from datetime import UTC
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Row, func, select, text
from sqlalchemy.orm import Session

from procure_pay.main import app
from procure_pay.models import Purchase, PurchaseCounter, RoleAssignment, Task, Tenant

type Badge = Callable[[Session, str], None]
type IssueToken = Callable[..., str]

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


def _grant(
    owner: Session, badge: Badge, tenant_id: str, identity_id: str, role: str
) -> None:
    # A role assignment written as clearbuy_owner under the tenant's badge, as
    # the seed writes its rows; the routes are not what these tests are about.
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


def _wear_kab(session: Session, badge: Badge, seeded: dict[str, str]) -> None:
    # The seed's KAB ID is random: take it from the seed, then wear its badge.
    badge(session, seeded["KAB Company"])


def test_submit_saves_cb_3105_and_its_task(
    seeded_client: TestClient,
    session: Session,
    badge: Badge,
    seeded: dict[str, str],
    arun: str,
) -> None:
    reply = seeded_client.post(URL, json=BODY, headers=_headers())
    assert reply.status_code == 202
    data = reply.json()
    assert data["purchase_number"] == "CB-3105"
    assert data["task_id"] == "CB-3105-T01"
    assert REQUEST_ID.fullmatch(data["request_id"])
    _wear_kab(session, badge, seeded)
    session.expire_all()
    purchase = session.scalars(select(Purchase)).one()
    assert purchase.stage == "ST1"
    assert purchase.status == "in_progress"
    # Item 122: the requester is the token's identity, test Arun.
    assert purchase.requester == arun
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
    seeded_client: TestClient, session: Session, badge: Badge, seeded: dict[str, str]
) -> None:
    headers = _headers()
    first = seeded_client.post(URL, json=BODY, headers=headers)
    second = seeded_client.post(URL, json=BODY, headers=headers)
    assert second.status_code == 202
    assert second.json() == first.json()
    _wear_kab(session, badge, seeded)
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
    seeded_client: TestClient, session: Session, badge: Badge, seeded: dict[str, str]
) -> None:
    sent = {"summary": "A request", "price": 10}
    reply = seeded_client.post(URL, json=sent, headers=_headers())
    assert reply.status_code == 422
    assert reply.json()["error"]["code"] == "request_invalid"
    # With KAB's badge, so "nothing saved" means nothing, not "nothing visible".
    _wear_kab(session, badge, seeded)
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(Task)) == 0


def test_a_tenant_without_a_counter_is_not_ready(
    client: TestClient,
    owner_session: Session,
    badge: Badge,
    issue_token: IssueToken,
    arun: str,
) -> None:
    # A real tenant with a valid token, but never seeded, so it has no counter.
    # Test Arun is its requester, so the permission check lets him through to
    # the counter (item 157).
    badge(owner_session, "t-notready01")
    owner_session.add(Tenant(tenant_id="t-notready01", name="Not Ready Co."))
    owner_session.flush()
    _grant(owner_session, badge, "t-notready01", arun, "requester")
    headers = {**_headers(), "Authorization": f"Bearer {issue_token('t-notready01')}"}
    reply = client.post(URL, json=BODY, headers=headers)
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "tenant_not_ready"


def _kab_records(owner: Session, badge: Badge) -> tuple[str, list[Row[Any]]]:
    # No app role may read records (M1-23, E6): read them as clearbuy_owner,
    # which under FORCE sees only the tenant on its badge, KAB's here.
    kab: str = owner.scalars(
        text("SELECT * FROM tasks.tenant_id_for_name(:name)"),
        {"name": "KAB Company"},
    ).one()
    badge(owner, kab)
    return kab, list(owner.execute(text(RECORDS)).all())


def test_the_submit_leaves_one_record_with_its_ids(
    seeded_client: TestClient, owner_session: Session, badge: Badge, arun: str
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
        arun,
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
    seeded_client: TestClient, owner_session: Session, badge: Badge, arun: str
) -> None:
    # CB-3105 is taken, so saving the purchase fails; the record written in the
    # same transaction must be undone with it (Chapter 15.3).
    kab, _ = _kab_records(owner_session, badge)
    owner_session.add(
        Purchase(
            tenant_id=kab,
            purchase_number="CB-3105",
            requester=arun,
            request_details={"summary": "Already here"},
            stage="ST1",
            status="in_progress",
        )
    )
    owner_session.commit()
    # Its own client, so the failure comes back as a 500; with Arun's token too.
    token = seeded_client.headers["Authorization"]
    reply = TestClient(app, raise_server_exceptions=False).post(
        URL, json=BODY, headers={**_headers(), "Authorization": token}
    )
    assert reply.status_code == 500
    _, rows = _kab_records(owner_session, badge)
    assert rows == []
    assert owner_session.scalar(select(func.count()).select_from(Task)) == 0


def test_a_person_without_request_cannot_submit(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    session: Session,
    badge: Badge,
) -> None:
    # Submit's refused case (items 157, 172): Meera holds no role at KAB.
    headers = {**_headers(), **_as(issue_token, seeded["KAB Company"], "meera")}
    assert _code(client.post(URL, json=BODY, headers=headers)) == (
        403,
        "permission_denied",
    )
    _wear_kab(session, badge, seeded)
    assert session.scalar(select(func.count()).select_from(Purchase)) == 0


def test_arun_reads_cb_3105(seeded_client: TestClient, arun: str) -> None:
    # Done when (#34): Arun reads CB-3105, with no keys or IDs in the reply.
    seeded_client.post(URL, json=BODY, headers=_headers())
    reply = seeded_client.get(f"{URL}/CB-3105")
    assert reply.status_code == 200
    data = reply.json()
    assert set(data) == {
        "purchase_number",
        "stage",
        "status",
        "summary",
        "requester",
        "created_at",
    }
    assert (data["purchase_number"], data["stage"], data["status"]) == (
        "CB-3105",
        "ST1",
        "in_progress",
    )
    assert (data["summary"], data["requester"]) == (BODY["summary"], arun)


def test_a_person_without_a_seeing_role_is_refused(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    owner_session: Session,
    badge: Badge,
    administrator: str,
) -> None:
    # Done when (#34), and item 175: no purchase-seeing scope at all is 403.
    # A manager only has a team scope with no filter yet, so also 403 (174).
    seeded_client.post(URL, json=BODY, headers=_headers())
    kab = seeded["KAB Company"]
    _grant(owner_session, badge, kab, "mona", "manager")
    for who in ("meera", administrator, "mona"):
        headers = _as(issue_token, kab, who)
        assert _code(client.get(f"{URL}/CB-3105", headers=headers)) == (
            403,
            "permission_denied",
        )
        assert _code(client.get(URL, headers=headers)) == (403, "permission_denied")


def test_someone_elses_purchase_is_the_same_404_as_a_missing_one(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    owner_session: Session,
    badge: Badge,
) -> None:
    # L2-R18: Bob, another KAB requester, can't tell them apart (item 175).
    seeded_client.post(URL, json=BODY, headers=_headers())
    kab = seeded["KAB Company"]
    _grant(owner_session, badge, kab, "bob", "requester")
    bob = _as(issue_token, kab, "bob")
    theirs = client.get(f"{URL}/CB-3105", headers=bob)
    missing = client.get(f"{URL}/CB-9999", headers=bob)
    assert _code(theirs) == _code(missing) == (404, "purchase_not_found")
    assert client.get(URL, headers=bob).json() == {"purchases": []}


def test_procurement_sees_all_and_a_requester_only_their_own(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    owner_session: Session,
    badge: Badge,
    arun: str,
) -> None:
    kab = seeded["KAB Company"]
    _grant(owner_session, badge, kab, "bob", "requester")
    _grant(owner_session, badge, kab, "pat", "procurement")
    seeded_client.post(URL, json=BODY, headers=_headers())
    bob = {**_headers(), **_as(issue_token, kab, "bob")}
    assert client.post(URL, json={"summary": "Zoom"}, headers=bob).status_code == 202
    pat = _as(issue_token, kab, "pat")

    def numbers(reply: Any) -> list[str]:
        return [p["purchase_number"] for p in reply.json()["purchases"]]

    # Newest first (item 180); procurement sees the tenant's whole list.
    assert numbers(client.get(URL, headers=pat)) == ["CB-3106", "CB-3105"]
    assert client.get(f"{URL}/CB-3105", headers=pat).json()["requester"] == arun
    assert numbers(client.get(URL, params={"limit": 1}, headers=pat)) == ["CB-3106"]
    assert numbers(client.get(URL, params={"status": "in_progress"}, headers=pat)) == [
        "CB-3106",
        "CB-3105",
    ]
    assert numbers(client.get(URL, params={"mine": "true"}, headers=pat)) == []
    # A requester sees only their own, with or without "mine".
    assert numbers(seeded_client.get(URL)) == ["CB-3105"]
    assert numbers(seeded_client.get(URL, params={"mine": "true"})) == ["CB-3105"]


def test_test_co_sees_no_kab_purchase(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    owner_session: Session,
    badge: Badge,
) -> None:
    # Done when (#34): even procurement at Test Co. sees nothing of KAB's.
    seeded_client.post(URL, json=BODY, headers=_headers())
    test_co = seeded["Test Co."]
    _grant(owner_session, badge, test_co, "tia", "procurement")
    tia = _as(issue_token, test_co, "tia")
    assert _code(client.get(f"{URL}/CB-3105", headers=tia)) == (
        404,
        "purchase_not_found",
    )
    assert client.get(URL, headers=tia).json() == {"purchases": []}


def test_a_bad_search_is_422_even_before_the_permission_check(
    seeded_client: TestClient,
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
) -> None:
    # Item 180's 422s; item 172's order puts them before the 403.
    bad: list[dict[str, str | int]] = [
        {"colour": "red"},
        {"status": "closed"},
        {"limit": 101},
        {"limit": 0},
    ]
    for params in bad:
        assert _code(seeded_client.get(URL, params=params)) == (422, "request_invalid")
    nobody = _as(issue_token, seeded["KAB Company"], "meera")
    reply = client.get(URL, params={"colour": "red"}, headers=nobody)
    assert _code(reply) == (422, "request_invalid")
    assert _code(seeded_client.get(f"{URL}/{'X' * 21}")) == (422, "request_invalid")
