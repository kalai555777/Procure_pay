"""Take the name lookup away from clearbuy_tasks: the tenant now comes from the token.

M2-02 removes the stand-in (CF-113 items 70 and 114): the api service (L1,
the front door) reads the tenant from the identity context, so clearbuy_tasks
no longer needs tasks.tenant_id_for_name. clearbuy_owner keeps it for the seed.
The function belongs to clearbuy_definer, so the change runs as that role
(item 79); a revoke creates nothing, so no CREATE is lent.

Revision ID: dff425e0eaf6
Revises: f9900da07086
Create Date: 2026-12-10 01:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "dff425e0eaf6"
down_revision: str | Sequence[str] | None = "f9900da07086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# As the function's owner: only the owner may change who may call it (item 79).
REVOKE = (
    "SET ROLE clearbuy_definer",
    "REVOKE EXECUTE ON FUNCTION tasks.tenant_id_for_name(text) FROM clearbuy_tasks",
    "RESET ROLE",
)

# The reverse: the right as job 7 (row-level security and FORCE) left it.
UNDO = (
    "SET ROLE clearbuy_definer",
    "GRANT EXECUTE ON FUNCTION tasks.tenant_id_for_name(text) TO clearbuy_tasks",
    "RESET ROLE",
)


def upgrade() -> None:
    """Take EXECUTE on the lookup function from clearbuy_tasks."""
    for statement in REVOKE:
        op.execute(statement)


def downgrade() -> None:
    """Give clearbuy_tasks its EXECUTE on the lookup function back."""
    for statement in UNDO:
        op.execute(statement)
