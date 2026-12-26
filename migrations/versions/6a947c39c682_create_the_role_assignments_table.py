"""Create the role assignments table: who holds which Clearbuy role, per tenant.

M2-03 (CF-113 items 143, 148, 154): one row per person, tenant and role, the
role named as in src/procure_pay/policy/roles.toml (the one list, item 158).
Locked to the tenant like every table (ENABLE, FORCE, tenant_isolation), so
M1-19's guard passes. clearbuy_settings gets its rights from job 5 (each
role's rights), whose default privileges cover every table clearbuy_owner
makes in settings; clearbuy_tasks gets none (item 115). clearbuy_settings may
also write a record of each change through records.write_event (item 154).

Revision ID: 6a947c39c682
Revises: dff425e0eaf6
Create Date: 2026-12-20 22:40:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "6a947c39c682"
down_revision: str | Sequence[str] | None = "dff425e0eaf6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Removing a role deletes its row; the record keeps the history (item 148).
TABLE = """
CREATE TABLE settings.role_assignments (
    tenant_id varchar(12) NOT NULL
        REFERENCES settings.tenants (tenant_id) ON DELETE RESTRICT,
    identity_id varchar(64) NOT NULL,
    role varchar(32) NOT NULL,
    assigned_by varchar(64) NOT NULL,
    assigned_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, identity_id, role)
)
"""

# As job 7 (row-level security and FORCE): the owner obeys it too.
LOCK = (
    "ALTER TABLE settings.role_assignments"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON settings.role_assignments"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
)

# The door into records (item 154): USAGE as the schema's owner, EXECUTE as
# the function's owner, job 8's way (the records schema and table). A grant
# creates nothing, so no CREATE is lent.
CALLERS = (
    "GRANT USAGE ON SCHEMA records TO clearbuy_settings",
    "SET ROLE clearbuy_records",
    "GRANT EXECUTE ON FUNCTION"
    " records.write_event(text, text, text, text, text, text, text, text)"
    " TO clearbuy_settings",
    "RESET ROLE",
)

UNDO = (
    "SET ROLE clearbuy_records",
    "REVOKE EXECUTE ON FUNCTION"
    " records.write_event(text, text, text, text, text, text, text, text)"
    " FROM clearbuy_settings",
    "RESET ROLE",
    "REVOKE USAGE ON SCHEMA records FROM clearbuy_settings",
    "DROP TABLE settings.role_assignments",
)


def upgrade() -> None:
    """Create the table, lock it to the tenant, and open the records door."""
    op.execute(TABLE)
    for statement in LOCK + CALLERS:
        op.execute(statement)


def downgrade() -> None:
    """Close the records door and drop the table (its policy goes with it)."""
    for statement in UNDO:
        op.execute(statement)
