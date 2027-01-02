"""Create the reply chunks table: a task's conversation replies, numbered.

M2-05 (CF-113 items 188, 189): one row per chunk of a task's reply, about a
sentence each, numbered per task from 1 and never restarting, so a stream that
reconnects with the last number it received continues from the next one.
Written only through src/procure_pay/replies.py (L4), after P1's check point
(item 192). Locked to the tenant like every table (ENABLE, FORCE,
tenant_isolation), so M1-19's guard passes. clearbuy_tasks gets its rights
from job 5 (each role's rights), whose default privileges cover every table
clearbuy_owner makes in tasks. No record per chunk (item 188).

Revision ID: eee5813a7a15
Revises: 6a947c39c682
Create Date: 2026-12-30 20:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "eee5813a7a15"
down_revision: str | Sequence[str] | None = "6a947c39c682"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# As tasks.claims: a foreign key to the task and one to the tenant (item 188).
TABLE = """
CREATE TABLE tasks.reply_chunks (
    tenant_id varchar(12) NOT NULL
        REFERENCES settings.tenants (tenant_id) ON DELETE RESTRICT,
    task_id varchar(24) NOT NULL,
    number integer NOT NULL,
    text text NOT NULL,
    is_last boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, task_id, number),
    FOREIGN KEY (tenant_id, task_id)
        REFERENCES tasks.tasks (tenant_id, task_id) ON DELETE RESTRICT
)
"""

# As job 7 (row-level security and FORCE): the owner obeys it too.
LOCK = (
    "ALTER TABLE tasks.reply_chunks"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.reply_chunks"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
)


def upgrade() -> None:
    """Create the table and lock it to the tenant."""
    op.execute(TABLE)
    for statement in LOCK:
        op.execute(statement)


def downgrade() -> None:
    """Drop the table (its policy goes with it)."""
    op.execute("DROP TABLE tasks.reply_chunks")
