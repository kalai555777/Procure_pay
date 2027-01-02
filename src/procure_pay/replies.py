"""A task's reply, saved chunk by chunk (L4, task state).

The only way into tasks.reply_chunks (CF-113 items 188, 189, 192). Each chunk
goes through P1's check point first, then gets the task's next number: per
task from 1, never restarting. One writer per task (the worker holding the
claim), so max + 1 is safe; the primary key refuses any double.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from procure_pay import db, guardrails
from procure_pay.models import ReplyChunk


def save_chunk(
    session: Session, tenant_id: str, task_id: str, text: str, *, is_last: bool = False
) -> int:
    """Check one chunk with P1, save it as the task's next number, and commit.

    Each chunk is its own transaction, so the stream sees it on its next poll.

    Returns:
        The chunk's number.
    """
    # P1 first, so blocked text is never stored (item 192).
    checked = guardrails.check_stream_chunk(text)
    try:
        # A new transaction: badge on, so only this tenant's rows count.
        db.set_tenant(session, tenant_id)
        last = session.scalar(
            select(func.max(ReplyChunk.number)).where(
                ReplyChunk.tenant_id == tenant_id, ReplyChunk.task_id == task_id
            )
        )
        number = (last or 0) + 1
        session.add(
            ReplyChunk(
                tenant_id=tenant_id,
                task_id=task_id,
                number=number,
                text=checked,
                is_last=is_last,
            )
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    return number
