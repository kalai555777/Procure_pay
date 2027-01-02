"""The stub LangGraph graph that M1 runs for a task (L3, the orchestrator).

One node, saved by LangGraph's PostgreSQL saver with sync durability: each
checkpoint is written before the graph carries on (AD-061). Each task runs on
one checkpoint connection set to its tenant (CF-113 item 69). Since M2-05,
given a session factory, the node also writes a fixed, made-up two-sentence
reply through replies.py, so the stream has something to send (items 189,
204, 205). M2-08 replaces the stub with the real request conversation.
"""

from collections.abc import Callable
from typing import TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg_pool import ConnectionPool
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, replies

# Made up, never a real reply (item 205); the second ends the reply.
STUB_REPLY = (
    "This is a made-up reply from Clearbuy's stub graph.",
    "M2-08 replaces it with the real request conversation.",
)

# Saves one sentence of the task's reply: (text, is_last).
type ReplyWriter = Callable[[str, bool], None]


class StubState(TypedDict):
    """What the stub graph keeps for a task: plain data only (strict msgpack)."""

    task_id: str
    steps_done: int


def thread_id_for(tenant_id: str, task_id: str) -> str:
    """Join the tenant ID and the task ID with a colon (Appendix F, point 2)."""
    return f"{tenant_id}:{task_id}"


def build_graph(
    saver: PostgresSaver, write_reply: ReplyWriter | None = None
) -> CompiledStateGraph[StubState, None, StubState, StubState]:
    """Build the one-node stub graph, saved by the given checkpoint saver.

    With write_reply, the node writes the stub's reply before it returns, so
    before its checkpoint is saved (item 204).
    """

    def stub_step(state: StubState) -> dict[str, int]:
        # Both sentences are committed before the step ends; the last ends it.
        if write_reply is not None:
            write_reply(STUB_REPLY[0], False)
            write_reply(STUB_REPLY[1], True)
        return {"steps_done": state["steps_done"] + 1}

    builder = StateGraph(StubState)
    builder.add_node("stub_step", stub_step)
    builder.add_edge(START, "stub_step")
    builder.add_edge("stub_step", END)
    return builder.compile(checkpointer=saver)


def run_task(
    graph: CompiledStateGraph[StubState, None, StubState, StubState],
    tenant_id: str,
    task_id: str,
) -> None:
    """Run the graph for one task; it returns only once the run has finished."""
    graph.invoke(
        {"task_id": task_id, "steps_done": 0},
        {"configurable": {"thread_id": thread_id_for(tenant_id, task_id)}},
        durability="sync",
    )


def _reply_writer(
    session_factory: sessionmaker[Session], tenant_id: str, task_id: str
) -> ReplyWriter:
    # Bound to one task; each sentence in its own short session (app's pool).
    def write(text: str, is_last: bool) -> None:
        with session_factory() as session:
            replies.save_chunk(session, tenant_id, task_id, text, is_last=is_last)

    return write


def run_task_for_tenant(
    pool: ConnectionPool[Connection[DictRow]],
    tenant_id: str,
    task_id: str,
    *,
    session_factory: sessionmaker[Session] | None = None,
) -> None:
    """Run one task on one checkpoint connection set to the task's tenant.

    LangGraph's connections autocommit, so the tenant is set for the whole
    connection; the pool's reset clears it when the connection goes back.
    Without session_factory, the stub writes no reply (item 204).
    """
    write_reply = (
        None
        if session_factory is None
        else _reply_writer(session_factory, tenant_id, task_id)
    )
    # One connection for the whole task: every save carries this tenant.
    with pool.connection() as connection:
        db.set_connection_tenant(connection, tenant_id)
        saver = PostgresSaver(connection)
        run_task(build_graph(saver, write_reply), tenant_id, task_id)
