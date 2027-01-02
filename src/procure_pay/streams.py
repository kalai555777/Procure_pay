"""A task's reply as a Server-Sent Events stream (L1, the front door).

M2-05 (Clearbuy 9.4, AD-065, AD-070, AD-111; CF-113 items 186 to 201). The
route in task_routes.py runs the checks, takes a slot from the StreamCap, and
starts reply_stream() itself before handing it to StreamingResponse, so the
slot always comes back (item 201). The generator is plain, not async (item
30): Starlette runs each of its steps in a worker thread. Each poll opens a
short session and returns it at once (item 187). Every saved chunk has
already passed P1's check point in replies.py (item 192), so nothing here
checks again.
"""

import json
import os
import threading
import time
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db
from procure_pay.models import ReplyChunk, Task
from procure_pay.task_updates import QUEUED, RUNNING

# Item 191: the generator takes these as inputs; the route passes these.
POLL_SECONDS = 1.0
KEEP_ALIVE_SECONDS = 15.0
LIMIT_SECONDS = 60.0

# The reasons an end event can carry (item 190). task_paused is sent from
# M2-08, which adds pausing (item 199).
REPLY_COMPLETE = "reply_complete"
TASK_PAUSED = "task_paused"
TIME_LIMIT = "time_limit"
TASK_CLOSED = "task_closed"

# Comment lines: the browser ignores them. The first is sent at once, so the
# route can start the generator without waiting (item 201).
OPENED = ": open\n\n"
KEEP_ALIVE = ": keep-alive\n\n"

STREAM_CAP_VARIABLE = "STREAM_CAP"
LIVE_STATUSES = frozenset({QUEUED, RUNNING})


class StreamCap:
    """How many streams this api process may hold open at once (item 193).

    Streams run in worker threads, so the count sits behind a lock (item 201).
    """

    def __init__(self, limit: int) -> None:
        """Start with no streams open, allowing at most limit."""
        self.limit = limit
        self._open = 0
        self._lock = threading.Lock()

    @property
    def open(self) -> int:
        """The number of streams open now."""
        with self._lock:
            return self._open

    def take(self) -> bool:
        """Take a slot if one is free; False if all are taken."""
        with self._lock:
            if self._open >= self.limit:
                return False
            self._open += 1
            return True

    def give_back(self) -> None:
        """Return one slot."""
        with self._lock:
            self._open -= 1


def read_stream_cap(environ: Mapping[str, str] = os.environ) -> StreamCap:
    """Read STREAM_CAP once, at start-up (item 197).

    Raises:
        RuntimeError: STREAM_CAP is missing, not a whole number, or below 1.
    """
    raw = environ.get(STREAM_CAP_VARIABLE)
    try:
        limit = int(raw) if raw is not None else 0
    except ValueError:
        limit = 0
    if limit < 1:
        raise RuntimeError(f"{STREAM_CAP_VARIABLE} must be a whole number of 1 or more")
    return StreamCap(limit)


def format_event(event: str, data: Mapping[str, Any], number: int | None = None) -> str:
    """One SSE message: its number (if any), its type, one data line, a blank line."""
    lines = [] if number is None else [f"id: {number}"]
    # json.dumps without indent never writes a line break, so one data line.
    lines += [f"event: {event}", f"data: {json.dumps(data)}"]
    return "\n".join(lines) + "\n\n"


@dataclass(frozen=True)
class Poll:
    """What one poll found: the task's status, new chunks, the reply's age."""

    status: str | None
    chunks: list[ReplyChunk]
    reply_age: float | None


def _chunks(tenant_id: str, task_id: str) -> Select[ReplyChunk]:
    return select(ReplyChunk).where(
        ReplyChunk.tenant_id == tenant_id, ReplyChunk.task_id == task_id
    )


def finished_for_reconnect(session: Session, task: Task, last: int) -> bool:
    """True if a reconnect from last has nothing more to receive (item 198).

    Nothing is saved after last, and either chunk last ended its reply or
    the task is no longer queued or running. The caller has set the badge.
    """
    chunks = _chunks(task.tenant_id, task.task_id)
    if session.scalars(chunks.where(ReplyChunk.number > last).limit(1)).first():
        return False
    at_last = session.scalars(chunks.where(ReplyChunk.number == last)).one_or_none()
    return (at_last is not None and at_last.is_last) or task.status not in LIVE_STATUSES


def poll(
    factory: sessionmaker[Session], tenant_id: str, task_id: str, last: int
) -> Poll:
    """Read the task's status and its chunks after last, in one short session."""
    with factory() as session:
        db.set_tenant(session, tenant_id)
        status = session.scalar(
            select(Task.status).where(
                Task.tenant_id == tenant_id, Task.task_id == task_id
            )
        )
        chunks = list(
            session.scalars(
                _chunks(tenant_id, task_id)
                .where(ReplyChunk.number > last)
                .order_by(ReplyChunk.number)
            )
        )
        # The current reply starts after the last is_last chunk up to last;
        # its age is measured on the database's clock (item 200).
        start = (
            select(func.coalesce(func.max(ReplyChunk.number), 0))
            .where(
                ReplyChunk.tenant_id == tenant_id,
                ReplyChunk.task_id == task_id,
                ReplyChunk.is_last,
                ReplyChunk.number <= last,
            )
            .scalar_subquery()
        )
        age = session.scalar(
            select(
                func.extract("epoch", func.now() - func.min(ReplyChunk.created_at))
            ).where(
                ReplyChunk.tenant_id == tenant_id,
                ReplyChunk.task_id == task_id,
                ReplyChunk.number > start,
            )
        )
    return Poll(status, chunks, None if age is None else float(age))


def reply_stream(
    factory: sessionmaker[Session],
    tenant_id: str,
    task_id: str,
    last: int,
    cap: StreamCap,
    *,
    poll_seconds: float,
    keep_alive_seconds: float,
    limit_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Generator[str]:
    """Stream the task's reply chunks after last, then an end event.

    Always gives its cap slot back when it ends, however it ends, once it has
    started (item 201).
    """
    try:
        yield OPENED
        opened = quiet_since = clock()
        while True:
            found = poll(factory, tenant_id, task_id, last)
            for chunk in found.chunks:
                yield format_event("reply", {"text": chunk.text}, chunk.number)
                last, quiet_since = chunk.number, clock()
                if chunk.is_last:
                    yield format_event("end", {"reason": REPLY_COMPLETE})
                    return
            if not found.chunks and found.status not in LIVE_STATUSES:
                yield format_event("end", {"reason": TASK_CLOSED})
                return
            # Before any chunk exists, this connection's own clock (item 200).
            waited = (
                found.reply_age if found.reply_age is not None else clock() - opened
            )
            if waited >= limit_seconds:
                yield format_event("end", {"reason": TIME_LIMIT})
                return
            if clock() - quiet_since >= keep_alive_seconds:
                yield KEEP_ALIVE
                quiet_since = clock()
            sleep(poll_seconds)
    finally:
        cap.give_back()
