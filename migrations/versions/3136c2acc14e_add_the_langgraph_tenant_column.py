"""Add the tenant column to LangGraph's checkpoint tables.

LangGraph's checkpoints hold real task content, so they get a tenant column
like every other tasks table (Chapter 17.5, AD-216, CF-113 items 73 and 77).
Existing rows are filled from the thread ID; later rows take the tenant set
for the transaction. Runs before row-level security (job 7), while
clearbuy_owner can still see every row.

Revision ID: 3136c2acc14e
Revises: f0be2caa233c
Create Date: 2026-11-29 16:36:04.663801

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3136c2acc14e"
down_revision: str | Sequence[str] | None = "f0be2caa233c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "tasks"
# LangGraph's three content tables; checkpoint_migrations stays out (item 71).
TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
# Written out in full (Ruff S608): the tenant is the thread ID before the colon.
FILL_TENANT = (
    "UPDATE tasks.checkpoints SET tenant_id = split_part(thread_id, ':', 1)",
    "UPDATE tasks.checkpoint_blobs SET tenant_id = split_part(thread_id, ':', 1)",
    "UPDATE tasks.checkpoint_writes SET tenant_id = split_part(thread_id, ':', 1)",
)
# true = missing_ok (no error if never set); NULLIF turns empty into NULL,
# which NOT NULL then refuses: no tenant, no checkpoint.
TENANT_DEFAULT = "NULLIF(current_setting('app.tenant_id', true), '')"


def upgrade() -> None:
    """Add, fill, link, require, then default the tenant column."""
    for table in TABLES:
        # Empty at first: the existing rows have no tenant yet.
        op.add_column(
            table,
            sa.Column("tenant_id", sa.String(length=12), nullable=True),
            schema=SCHEMA,
        )
    # Fill before FORCE (job 7), while clearbuy_owner still sees every row.
    for statement in FILL_TENANT:
        op.execute(statement)
    for table in TABLES:
        # Before NOT NULL: a filled value that isn't a real tenant fails here.
        op.create_foreign_key(
            f"{table}_tenant_id_fkey",
            table,
            "tenants",
            ["tenant_id"],
            ["tenant_id"],
            source_schema=SCHEMA,
            referent_schema="settings",
            ondelete="RESTRICT",
        )
        op.alter_column(
            table,
            "tenant_id",
            existing_type=sa.String(length=12),
            nullable=False,
            schema=SCHEMA,
        )
        # sa.text: an SQL expression evaluated at each insert, not a literal.
        op.alter_column(
            table,
            "tenant_id",
            existing_type=sa.String(length=12),
            server_default=sa.text(TENANT_DEFAULT),
            schema=SCHEMA,
        )


def downgrade() -> None:
    """Remove the tenant column and its foreign key."""
    for table in TABLES:
        op.drop_constraint(
            f"{table}_tenant_id_fkey", table, type_="foreignkey", schema=SCHEMA
        )
        op.drop_column(table, "tenant_id", schema=SCHEMA)
