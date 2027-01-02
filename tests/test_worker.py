"""Tests for the worker: one pass, the renewal thread, the loop, SIGTERM, its wiring."""

import signal
import threading
import time
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, graph, worker
from procure_pay.models import Claim, Task
from procure_pay.task_updates import COMPLETED, RUNNING

type RunGraph = Callable[[str, str], None]

KEY = ("t-kabtest001", "CB-3105-T01")


@pytest.fixture
def restore_signal_handlers() -> Iterator[None]:
    """Put pytest's own signal handlers back after the test."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def test_nothing_queued_means_no_work(
    session_factory: sessionmaker[Session], run_graph: RunGraph
) -> None:
    assert worker.work_once(session_factory, run_graph, "worker-a") is False


def test_one_pass_completes_cb_3105(
    session: Session,
    queued_task: Task,
    session_factory: sessionmaker[Session],
    run_graph: RunGraph,
) -> None:
    assert worker.work_once(session_factory, run_graph, "worker-a") is True
    session.refresh(queued_task)
    assert (queued_task.status, queued_task.version) == (COMPLETED, 3)
    assert session.get(Claim, KEY) is None
    threads = session.scalars(
        text("SELECT DISTINCT thread_id FROM tasks.checkpoints")
    ).all()
    assert threads == ["t-kabtest001:CB-3105-T01"]
    # The checkpoint took its tenant from the connection's badge (job 6's default).
    tenants = session.scalars(
        text("SELECT DISTINCT tenant_id FROM tasks.checkpoints")
    ).all()
    assert tenants == [KEY[0]]


def test_the_claim_is_renewed_during_a_long_step(
    session: Session,
    queued_task: Task,
    session_factory: sessionmaker[Session],
) -> None:
    def slow(tenant_id: str, task_id: str) -> None:
        time.sleep(0.2)

    assert worker.work_once(session_factory, slow, "worker-a", renew_seconds=0.05)
    session.refresh(queued_task)
    assert queued_task.status == COMPLETED


def test_a_lost_claim_is_not_finished(
    session: Session,
    queued_task: Task,
    session_factory: sessionmaker[Session],
) -> None:
    def stolen(tenant_id: str, task_id: str) -> None:
        with session_factory() as other:
            # The helper session needs the task's badge to see its claim.
            db.set_tenant(other, tenant_id)
            other.execute(text("UPDATE tasks.claims SET worker_id = 'worker-b'"))
            other.commit()
        time.sleep(0.2)

    assert worker.work_once(session_factory, stolen, "worker-a", renew_seconds=0.05)
    session.refresh(queued_task)
    assert queued_task.status == RUNNING
    claim = session.get(Claim, KEY)
    assert claim is not None
    assert claim.worker_id == "worker-b"


def test_a_failed_step_is_not_finished(
    session: Session,
    queued_task: Task,
    session_factory: sessionmaker[Session],
) -> None:
    def broken(tenant_id: str, task_id: str) -> None:
        raise RuntimeError("stub step failed")

    assert worker.work_once(session_factory, broken, "worker-a")
    session.refresh(queued_task)
    assert queued_task.status == RUNNING
    assert session.get(Claim, KEY) is not None


def test_a_changed_task_is_not_finished(
    session: Session,
    queued_task: Task,
    session_factory: sessionmaker[Session],
) -> None:
    def changed(tenant_id: str, task_id: str) -> None:
        with session_factory() as other:
            db.set_tenant(other, tenant_id)
            other.execute(text("UPDATE tasks.tasks SET version = 9"))
            other.commit()

    assert worker.work_once(session_factory, changed, "worker-a")
    session.refresh(queued_task)
    assert (queued_task.status, queued_task.version) == (RUNNING, 9)
    assert session.get(Claim, KEY) is not None


def test_run_returns_at_once_when_stop_is_already_set() -> None:
    stop = threading.Event()
    stop.set()
    assert worker.run(stop, lambda: False, poll_seconds=0.01) == 0


def test_run_counts_the_tasks_it_handles() -> None:
    stop = threading.Event()
    results = iter([True, True])
    threading.Timer(0.1, stop.set).start()
    assert worker.run(stop, lambda: next(results, False), poll_seconds=0.01) == 2


@pytest.mark.usefixtures(
    "restore_signal_handlers", "migrated_database", "settings_factory"
)
def test_main_stops_cleanly_on_sigterm() -> None:
    threading.Timer(0.5, signal.raise_signal, args=(signal.SIGTERM,)).start()
    worker.main()


def test_the_workers_own_wiring_writes_the_stub_reply(
    session: Session, queued_task: Task
) -> None:
    # Item 204's pin: make_work() hands the graph the session factory, so one
    # real pass leaves the stub's two chunks; without it there would be none.
    engine = db.create_app_engine(db.load_settings())
    pool = db.create_checkpoint_pool(db.load_settings())
    pool.open(wait=True, timeout=10)
    try:
        assert worker.make_work(engine, pool)() is True
    finally:
        pool.close()
        engine.dispose()
    rows = session.execute(
        text("SELECT number, text, is_last FROM tasks.reply_chunks ORDER BY number")
    ).all()
    assert [tuple(row) for row in rows] == [
        (1, graph.STUB_REPLY[0], False),
        (2, graph.STUB_REPLY[1], True),
    ]
    session.refresh(queued_task)
    assert queued_task.status == COMPLETED
