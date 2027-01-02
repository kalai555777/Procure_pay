"""The task routes: read, cancel and stream one task (L1 calling L4, Clearbuy 10.2).

A task's status goes only to its owner, the identity that submitted it
(ASRA L4-R23, CF-113 item 177); anyone else gets the same 404 as for a missing
task (L2-R18). Cancelling also needs the "cancel" action, checked on the
route's first line (item 172), and only a queued task can be cancelled for
now (item 179): the version check refuses one the worker already took.
The stream sends the owner the task's reply chunks as Server-Sent Events
(M2-05, items 186 to 203); the generator lives in streams.py.
"""

from datetime import datetime
from itertools import chain
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from procure_pay import db, streams, tracing
from procure_pay.errors import ClearbuyError
from procure_pay.identity.check import IdentityContext, current_identity
from procure_pay.identity.permissions import ensure_allowed, get_settings_factory
from procure_pay.models import Task
from procure_pay.purchases import get_session
from procure_pay.task_updates import CANCELLED, MoveNotAllowedError, move_task

CANCEL_ACTION = "cancel"
# The record a cancel leaves (P3), as the submit's: L1 changed a task (179).
RECORD_PART = "L1"
RECORD_OPERATION = "task_cancelled"
RECORD_OUTCOME = "ok"

router = APIRouter(prefix="/v1", dependencies=[Depends(current_identity)])

Identity = Annotated[IdentityContext, Depends(current_identity)]
SettingsFactory = Annotated[sessionmaker[Session], Depends(get_settings_factory)]
AppSession = Annotated[Session, Depends(get_session)]
# Closed when the route's body ends, before the stream starts (item 187).
CheckSession = Annotated[Session, Depends(get_session, scope="function")]
# A whole number of 0 or more, else 422 before the owner check (items 183, 194).
LastEventId = Annotated[int | None, Header(alias="Last-Event-ID", ge=0)]
# The same limit as the column (String(24)), as item 170 did for its paths.
TaskId = Annotated[str, Path(min_length=1, max_length=24)]


class TaskReply(BaseModel):
    """One task, as its owner sees it (item 180): never its keys or trace."""

    task_id: str
    purchase_number: str | None
    status: str
    created_at: datetime


def _own_task(session: Session, identity: IdentityContext, task_id: str) -> Task:
    # Under the tenant badge, and only the owner's (item 177): missing and not
    # theirs give the same answer (item 175, L2-R18).
    db.set_tenant(session, identity.tenant_id)
    task = session.scalars(
        select(Task).where(
            Task.tenant_id == identity.tenant_id,
            Task.task_id == task_id,
            Task.requester == identity.identity_id,
        )
    ).one_or_none()
    if task is None:
        raise ClearbuyError("task_not_found", "No such task.", 404)
    return task


def _reply(task: Task) -> TaskReply:
    return TaskReply(
        task_id=task.task_id,
        purchase_number=task.purchase_number,
        status=task.status,
        created_at=task.created_at,
    )


def _record_cancel(session: Session, task: Task) -> None:
    # Same transaction as the move, through records.write_event only; the
    # tenant comes from the badge. The trace is this cancel request's own, as
    # the role-assignment records use theirs (item 169).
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
            "trace_id": tracing.format_trace_id(tracing.current_trace_id()),
            "task_id": task.task_id,
            "step_id": step_id,
            "parent_step_id": parent_step_id,
            "identity_id": task.requester,
        },
    )


@router.get("/tasks/{task_id}")
def read_task(task_id: TaskId, session: AppSession, identity: Identity) -> TaskReply:
    """Return one task to its owner; anyone else gets 404 (items 175, 177)."""
    return _reply(_own_task(session, identity, task_id))


@router.post("/tasks/{task_id}/cancel")
def cancel_task(
    task_id: TaskId,
    request: Request,
    session: AppSession,
    identity: Identity,
    factory: SettingsFactory,
) -> TaskReply:
    """Cancel the owner's queued task; already cancelled changes nothing (179)."""
    ensure_allowed(factory, request.app.state.policy, identity, CANCEL_ACTION)
    task = _own_task(session, identity, task_id)
    if task.status == CANCELLED:
        # A repeat: the same reply, and no second record (item 179).
        return _reply(task)
    try:
        move_task(session, task, CANCELLED)
    except MoveNotAllowedError, StaleDataError:
        # Running or completed, or the worker took it a moment ago (item 179).
        raise ClearbuyError(
            "task_not_cancellable", "Only a queued task can be cancelled.", 409
        ) from None
    _record_cancel(session, task)
    session.commit()
    return _reply(task)


@router.get("/tasks/{task_id}/stream")
def stream_task(
    task_id: TaskId,
    request: Request,
    session: CheckSession,
    identity: Identity,
    last_event_id: LastEventId = None,
) -> Response:
    """Stream the owner's task reply as Server-Sent Events (items 186 to 203).

    The answers, in order: 401, 422, 404, 204, 503, then the stream (item 196).
    """
    task = _own_task(session, identity, task_id)
    last = last_event_id or 0
    if last_event_id is not None and streams.finished_for_reconnect(
        session, task, last
    ):
        # A reconnect with nothing more to receive: the browser stops (198).
        return Response(status_code=204)
    # The pool this session came from, never the session itself, which
    # closes when this body ends (items 187, 203).
    factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    cap: streams.StreamCap = request.app.state.stream_cap
    # Creating a generator runs none of its code, so nothing to undo yet.
    stream = streams.reply_stream(
        factory,
        identity.tenant_id,
        task_id,
        last,
        cap,
        poll_seconds=streams.POLL_SECONDS,
        keep_alive_seconds=streams.KEEP_ALIVE_SECONDS,
        limit_seconds=streams.LIMIT_SECONDS,
    )
    if not cap.take():
        raise ClearbuyError(
            "streams_busy",
            "Too many streams are open; try again shortly.",
            503,
            headers={"Retry-After": "5"},
        )
    try:
        # Its first step, ": open", runs here: from now on its finally gives
        # the slot back, even if the person leaves before any byte (201).
        first = next(stream)
        return StreamingResponse(chain([first], stream), media_type="text/event-stream")
    except BaseException:
        # A started stream's finally gives the slot back; a failed one's ran.
        stream.close()
        raise
