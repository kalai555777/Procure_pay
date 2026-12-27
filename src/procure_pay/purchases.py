"""The purchase routes: submit, read one, and search (L1, the front door).

Every route runs in one order: 401 (token), 422 (shape, checked by FastAPI),
403 (L2's check, called on the route's first line, CF-113 item 172), then the
work. Submitting needs the "request" action (item 157); reading needs a
seeing scope, and a purchase outside it is the same 404 as a missing one
(items 175, 176, L2-R18).
"""

import functools
import hashlib
import json
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, select, text
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, tracing
from procure_pay.errors import INTERNAL_ERROR_MESSAGE, ClearbuyError
from procure_pay.identity.check import IdentityContext, current_identity
from procure_pay.identity.permissions import (
    ensure_allowed,
    ensure_can_see,
    get_settings_factory,
)
from procure_pay.models import Purchase, PurchaseCounter, Task
from procure_pay.policy import ALL_PURCHASES

# Every /v1 route needs a valid identity context (item 114); FastAPI runs the
# check once per request even when a route also asks for it.
router = APIRouter(prefix="/v1", dependencies=[Depends(current_identity)])

FIRST_STAGE = "ST1"
NEW_PURCHASE_STATUS = "in_progress"
NEW_TASK_STATUS = "queued"
# The record a new submit leaves (P3): L1, the front door, saved a purchase.
RECORD_PART = "L1"
RECORD_OPERATION = "purchase_submitted"
RECORD_OUTCOME = "ok"
SUBMIT_ACTION = "request"
# The statuses a search may ask for: only those that exist today. M2-07 adds
# the rest of 10.2's statuses with their IDs; any other value is 422 (item 180).
SearchableStatus = Literal["in_progress"]

Identity = Annotated[IdentityContext, Depends(current_identity)]
SettingsFactory = Annotated[sessionmaker[Session], Depends(get_settings_factory)]
# The same limit as the column (String(20)), as item 170 did for its paths.
PurchaseNumber = Annotated[str, Path(min_length=1, max_length=20)]


class SubmitPurchase(BaseModel):
    """What the requester sends: a summary of what they want, and nothing else."""

    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=500)


class PurchaseSearch(BaseModel):
    """The search's query: by status and "my own", newest first (item 180)."""

    # Any other query parameter is refused with 422 (item 180).
    model_config = ConfigDict(extra="forbid")
    status: SearchableStatus | None = None
    mine: bool = False
    limit: int = Field(default=50, ge=1, le=100)


class PurchaseReply(BaseModel):
    """One purchase, as a reader sees it (item 180): never its keys or IDs."""

    purchase_number: str
    stage: str
    status: str
    summary: str
    requester: str
    created_at: datetime


class SearchReply(BaseModel):
    """The purchases a search found, newest first."""

    purchases: list[PurchaseReply]


class SubmitReply(BaseModel):
    """What a submit returns at once: the purchase number, task ID and request ID."""

    purchase_number: str
    task_id: str
    request_id: str


@functools.cache
def _session_factory() -> sessionmaker[Session]:
    return db.create_session_factory(db.create_app_engine(db.load_settings()))


def get_session() -> Iterator[Session]:
    """Lend one session for one request, from the app's pool."""
    with _session_factory()() as session:
        yield session


def _parse_key(raw: str | None) -> uuid.UUID:
    if raw is None:
        raise ClearbuyError(
            "idempotency_key_missing",
            "Send an Idempotency-Key header holding a UUID.",
            400,
        )
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ClearbuyError(
            "idempotency_key_invalid", "The Idempotency-Key header must be a UUID.", 400
        ) from None


def _fingerprint(body: SubmitPurchase) -> str:
    canonical = json.dumps(body.model_dump(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _not_ready() -> ClearbuyError:
    return ClearbuyError(
        "tenant_not_ready", "Clearbuy is not ready to take requests yet.", 503
    )


def _record_submit(session: Session, task: Task) -> None:
    # In the same transaction as the purchase and task (Chapter 15.3), through
    # records.write_event, the only way in, made by job 8 (the records schema
    # and table). The tenant comes from the badge, never from here.
    step_id, parent_step_id = tracing.current_step_ids()
    session.execute(
        text(
            "SELECT records.write_event(:part, :operation, :outcome, :trace_id,"
            " :task_id, :step_id, :parent_step_id, :identity_id)"
        ),
        {
            "part": RECORD_PART,
            "operation": RECORD_OPERATION,
            "outcome": RECORD_OUTCOME,
            "trace_id": task.trace_id,
            "task_id": task.task_id,
            "step_id": step_id,
            "parent_step_id": parent_step_id,
            "identity_id": task.requester,
        },
    )


def _reply_for(task: Task) -> SubmitReply:
    if task.purchase_number is None:
        raise ClearbuyError("internal_error", INTERNAL_ERROR_MESSAGE, 500)
    return SubmitReply(
        purchase_number=task.purchase_number,
        task_id=task.task_id,
        request_id=tracing.request_id_for(int(task.trace_id, 16)),
    )


@router.post("/purchases", status_code=202)
def submit_purchase(
    body: SubmitPurchase,
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    identity: Identity,
    factory: SettingsFactory,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> SubmitReply:
    """Save a new purchase and its first task, or return the original for a repeat."""
    ensure_allowed(factory, request.app.state.policy, identity, SUBMIT_ACTION)
    key = _parse_key(idempotency_key)
    # From the checked token (items 114 and 122): the tenant and who is asking.
    tenant_id = identity.tenant_id
    requester = identity.identity_id
    # Badge on for this transaction: every query below sees only this tenant.
    db.set_tenant(session, tenant_id)
    fingerprint = _fingerprint(body)

    counter_query = (
        select(PurchaseCounter)
        .where(PurchaseCounter.tenant_id == tenant_id)
        .with_for_update()
    )
    counter = session.scalars(counter_query).one_or_none()
    if counter is None:
        raise _not_ready()

    earlier_query = select(Task).where(
        Task.tenant_id == tenant_id,
        Task.requester == requester,
        Task.idempotency_key == key,
    )
    earlier = session.scalars(earlier_query).one_or_none()
    if earlier is not None:
        if earlier.request_fingerprint != fingerprint:
            raise ClearbuyError(
                "idempotency_key_reused",
                "This Idempotency-Key was already used for a different request.",
                409,
            )
        return _reply_for(earlier)

    purchase_number = f"CB-{counter.next_number}"
    counter.next_number += 1
    trace_id = tracing.format_trace_id(tracing.current_trace_id())
    session.add(
        Purchase(
            tenant_id=tenant_id,
            purchase_number=purchase_number,
            requester=requester,
            request_details=body.model_dump(),
            stage=FIRST_STAGE,
            status=NEW_PURCHASE_STATUS,
        )
    )
    task = Task(
        tenant_id=tenant_id,
        task_id=f"{purchase_number}-T01",
        purchase_number=purchase_number,
        requester=requester,
        status=NEW_TASK_STATUS,
        idempotency_key=key,
        request_fingerprint=fingerprint,
        trace_id=trace_id,
    )
    session.add(task)
    _record_submit(session, task)
    session.commit()
    return _reply_for(task)


def _visible(identity: IdentityContext, scopes: frozenset[str]) -> Select[Purchase]:
    # The tenant's purchases this person may see (items 173, 176). The badge
    # already limits rows to the tenant; the requester filter limits "own".
    query = select(Purchase).where(Purchase.tenant_id == identity.tenant_id)
    if ALL_PURCHASES not in scopes:
        query = query.where(Purchase.requester == identity.identity_id)
    return query


def _reply(purchase: Purchase) -> PurchaseReply:
    return PurchaseReply(
        purchase_number=purchase.purchase_number,
        stage=purchase.stage,
        status=purchase.status,
        summary=purchase.request_details["summary"],
        requester=purchase.requester,
        created_at=purchase.created_at,
    )


@router.get("/purchases/{purchase_number}")
def read_purchase(
    purchase_number: PurchaseNumber,
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    identity: Identity,
    factory: SettingsFactory,
) -> PurchaseReply:
    """Return one purchase the person may see; otherwise 404 (items 175, 176)."""
    scopes = ensure_can_see(factory, request.app.state.policy, identity)
    db.set_tenant(session, identity.tenant_id)
    purchase = session.scalars(
        _visible(identity, scopes).where(Purchase.purchase_number == purchase_number)
    ).one_or_none()
    if purchase is None:
        # Missing, or not this person's to see: the same answer (L2-R18).
        raise ClearbuyError("purchase_not_found", "No such purchase.", 404)
    return _reply(purchase)


@router.get("/purchases")
def search_purchases(
    search: Annotated[PurchaseSearch, Query()],
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    identity: Identity,
    factory: SettingsFactory,
) -> SearchReply:
    """Search the purchases the person may see, newest first (item 180)."""
    scopes = ensure_can_see(factory, request.app.state.policy, identity)
    db.set_tenant(session, identity.tenant_id)
    query = _visible(identity, scopes)
    if search.status is not None:
        query = query.where(Purchase.status == search.status)
    if search.mine:
        query = query.where(Purchase.requester == identity.identity_id)
    query = query.order_by(
        Purchase.created_at.desc(), Purchase.purchase_number.desc()
    ).limit(search.limit)
    return SearchReply(purchases=[_reply(p) for p in session.scalars(query)])
