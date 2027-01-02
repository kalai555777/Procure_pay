"""Tests for the reply writer, replies.py (M2-05, CF-113 items 188 and 192)."""

from collections.abc import Callable

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, guardrails, replies
from procure_pay.models import ReplyChunk, Task, Tenant

type Badge = Callable[[Session, str], None]

KAB = "t-kabtest001"
TEST_CO = "t-testco0001"
TASK = "CB-3105-T01"


def _chunks(
    factory: sessionmaker[Session], tenant_id: str
) -> list[tuple[str, int, str, bool]]:
    # Read as clearbuy_tasks under the tenant's badge, as the stream does.
    with factory() as reader:
        db.set_tenant(reader, tenant_id)
        rows = reader.scalars(
            select(ReplyChunk).order_by(ReplyChunk.task_id, ReplyChunk.number)
        )
        return [(r.task_id, r.number, r.text, r.is_last) for r in rows]


def _save(
    factory: sessionmaker[Session],
    text: str,
    *,
    task_id: str = TASK,
    tenant_id: str = KAB,
    is_last: bool = False,
) -> int:
    with factory() as writer:
        return replies.save_chunk(writer, tenant_id, task_id, text, is_last=is_last)


def test_chunks_are_numbered_from_one_in_order(
    queued_task: Task, session_factory: sessionmaker[Session]
) -> None:
    assert _save(session_factory, "First.") == 1
    assert _save(session_factory, "Second.", is_last=True) == 2
    assert _chunks(session_factory, KAB) == [
        (TASK, 1, "First.", False),
        (TASK, 2, "Second.", True),
    ]


def test_each_task_counts_on_its_own(
    queued_task: Task, session: Session, session_factory: sessionmaker[Session]
) -> None:
    # A second KAB task (the session wears KAB's badge from queued_task).
    session.add(
        Task(
            tenant_id=KAB,
            task_id="TK-0001",
            requester=queued_task.requester,
            status="queued",
            trace_id=queued_task.trace_id,
        )
    )
    session.commit()
    assert _save(session_factory, "A.") == 1
    assert _save(session_factory, "B.", task_id="TK-0001") == 1
    assert _save(session_factory, "C.") == 2


def test_p1_checks_each_chunk_before_it_is_saved(
    queued_task: Task,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def check(text: str) -> str:
        seen.append(text)
        return text.upper()

    monkeypatch.setattr(guardrails, "check_stream_chunk", check)
    _save(session_factory, "hello.")
    # P1 saw the text, and what it returned is what was saved (item 192).
    assert seen == ["hello."]
    assert _chunks(session_factory, KAB) == [(TASK, 1, "HELLO.", False)]


def test_a_blocked_chunk_is_never_saved(
    queued_task: Task,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def block(text: str) -> str:
        raise ValueError("blocked")

    monkeypatch.setattr(guardrails, "check_stream_chunk", block)
    with pytest.raises(ValueError, match="blocked"):
        _save(session_factory, "Not allowed.")
    assert _chunks(session_factory, KAB) == []


def test_another_tenant_sees_no_chunks_and_cannot_point_at_them(
    queued_task: Task,
    owner_session: Session,
    badge: Badge,
    session_factory: sessionmaker[Session],
) -> None:
    badge(owner_session, TEST_CO)
    owner_session.add(Tenant(tenant_id=TEST_CO, name="Test Co."))
    owner_session.commit()
    _save(session_factory, "KAB's sentence.")
    assert _chunks(session_factory, TEST_CO) == []
    # Under Test Co.'s badge, KAB's task doesn't exist: the foreign key refuses.
    with pytest.raises(IntegrityError):
        _save(session_factory, "Sneaky.", tenant_id=TEST_CO)
    assert _chunks(session_factory, KAB) == [(TASK, 1, "KAB's sentence.", False)]
