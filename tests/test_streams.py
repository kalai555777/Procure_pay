"""Tests for the stream's pieces, streams.py (M2-05, CF-113 items 186 to 201)."""

import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, replies, streams
from procure_pay.models import ReplyChunk, Task

KAB = "t-kabtest001"
TASK = "CB-3105-T01"


def _reply(number: int, text: str) -> str:
    return streams.format_event("reply", {"text": text}, number)


def _end(reason: str) -> str:
    return streams.format_event("end", {"reason": reason})


def _save(factory: sessionmaker[Session], text: str, *, is_last: bool = False) -> None:
    with factory() as writer:
        replies.save_chunk(writer, KAB, TASK, text, is_last=is_last)


def _run(
    factory: sessionmaker[Session], last: int = 0, *, limit: float = 60.0
) -> list[str]:
    # A whole stream on a fake clock: each sleep moves the clock on at once.
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    cap = streams.StreamCap(1)
    assert cap.take()
    parts = list(
        streams.reply_stream(
            factory,
            KAB,
            TASK,
            last,
            cap,
            poll_seconds=1.0,
            keep_alive_seconds=15.0,
            limit_seconds=limit,
            clock=lambda: now[0],
            sleep=sleep,
        )
    )
    # However it ended, the slot came back (item 201).
    assert cap.open == 0
    return parts


def test_an_event_is_numbered_typed_and_one_data_line() -> None:
    event = streams.format_event("reply", {"text": 'He said "hi"\nthen left.'}, 3)
    assert (
        event
        == 'id: 3\nevent: reply\ndata: {"text": "He said \\"hi\\"\\nthen left."}\n\n'
    )
    assert _end("time_limit") == 'event: end\ndata: {"reason": "time_limit"}\n\n'


@pytest.mark.parametrize("environ", [{}, {"STREAM_CAP": "x"}, {"STREAM_CAP": "0"}])
def test_a_missing_or_bad_stream_cap_stops_the_api(environ: dict[str, str]) -> None:
    with pytest.raises(RuntimeError, match="STREAM_CAP"):
        streams.read_stream_cap(environ)


def test_the_stream_cap_is_read_as_a_whole_number() -> None:
    assert streams.read_stream_cap({"STREAM_CAP": "20"}).limit == 20


def test_the_cap_gives_out_no_more_slots_than_its_limit() -> None:
    cap = streams.StreamCap(2)
    assert [cap.take(), cap.take(), cap.take()] == [True, True, False]
    cap.give_back()
    assert cap.take()
    assert cap.open == 2


def test_the_cap_holds_under_many_threads_at_once() -> None:
    # The lock: 50 threads racing for 20 slots get exactly 20 (item 201).
    cap = streams.StreamCap(20)
    taken: list[bool] = []
    start = threading.Barrier(50)

    def race() -> None:
        start.wait()
        taken.append(cap.take())

    threads = [threading.Thread(target=race) for _ in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert taken.count(True) == 20
    assert cap.open == 20


def test_a_finished_reply_streams_in_order_then_ends(
    queued_task: Task, session_factory: sessionmaker[Session]
) -> None:
    _save(session_factory, "First.")
    _save(session_factory, "Second.", is_last=True)
    assert _run(session_factory) == [
        streams.OPENED,
        _reply(1, "First."),
        _reply(2, "Second."),
        _end(streams.REPLY_COMPLETE),
    ]


def test_a_reconnect_resumes_after_its_last_number(
    queued_task: Task, session_factory: sessionmaker[Session]
) -> None:
    _save(session_factory, "First.")
    _save(session_factory, "Second.")
    _save(session_factory, "Third.", is_last=True)
    assert _run(session_factory, last=1) == [
        streams.OPENED,
        _reply(2, "Second."),
        _reply(3, "Third."),
        _end(streams.REPLY_COMPLETE),
    ]


def test_a_quiet_live_task_gets_keep_alives_then_the_time_limit(
    queued_task: Task, session_factory: sessionmaker[Session]
) -> None:
    # No chunk yet: the connection's own 60 seconds (item 200).
    assert _run(session_factory) == [
        streams.OPENED,
        streams.KEEP_ALIVE,
        streams.KEEP_ALIVE,
        streams.KEEP_ALIVE,
        _end(streams.TIME_LIMIT),
    ]


def test_the_time_limit_counts_from_the_replys_first_chunk(
    queued_task: Task, session: Session, session_factory: sessionmaker[Session]
) -> None:
    # A first chunk saved 61 seconds ago on the database's clock (item 200).
    session.add(
        ReplyChunk(
            tenant_id=KAB,
            task_id=TASK,
            number=1,
            text="Old.",
            created_at=datetime.now(UTC) - timedelta(seconds=61),
        )
    )
    session.commit()
    assert _run(session_factory) == [
        streams.OPENED,
        _reply(1, "Old."),
        _end(streams.TIME_LIMIT),
    ]


def test_a_closed_task_with_nothing_saved_ends_at_once(
    queued_task: Task, session: Session, session_factory: sessionmaker[Session]
) -> None:
    queued_task.status = "completed"
    session.commit()
    assert _run(session_factory) == [streams.OPENED, _end(streams.TASK_CLOSED)]


def test_a_stream_holds_no_connection_between_polls(
    queued_task: Task, session_factory: sessionmaker[Session]
) -> None:
    # #36's Done when: while the stream waits, the app's pool lends nothing.
    engine = session_factory.kw["bind"]
    lent: list[int] = []
    cap = streams.StreamCap(1)
    assert cap.take()
    stream = streams.reply_stream(
        session_factory,
        KAB,
        TASK,
        0,
        cap,
        poll_seconds=1.0,
        keep_alive_seconds=15.0,
        limit_seconds=3.0,
        clock=iter(float(n) for n in range(100)).__next__,
        sleep=lambda seconds: lent.append(engine.pool.checkedout()),
    )
    list(stream)
    assert lent and all(count == 0 for count in lent)


def test_a_stream_closed_early_gives_its_slot_back(
    queued_task: Task, session_factory: sessionmaker[Session]
) -> None:
    cap = streams.StreamCap(1)
    assert cap.take()
    stream = streams.reply_stream(
        session_factory,
        KAB,
        TASK,
        0,
        cap,
        poll_seconds=1.0,
        keep_alive_seconds=15.0,
        limit_seconds=60.0,
    )
    assert next(stream) == streams.OPENED
    assert cap.open == 1
    stream.close()
    assert cap.open == 0


def test_a_reconnect_is_finished_only_when_nothing_more_can_come(
    queued_task: Task, session: Session, session_factory: sessionmaker[Session]
) -> None:
    # Item 198, read under KAB's badge as the route does.
    def finished(last: int) -> bool:
        with session_factory() as reader:
            db.set_tenant(reader, KAB)
            task = reader.get(Task, (KAB, TASK))
            assert task is not None
            return streams.finished_for_reconnect(reader, task, last)

    assert not finished(0)
    _save(session_factory, "First.")
    _save(session_factory, "Second.", is_last=True)
    assert finished(2)
    assert not finished(1)
    queued_task.status = "completed"
    session.commit()
    assert finished(2)
