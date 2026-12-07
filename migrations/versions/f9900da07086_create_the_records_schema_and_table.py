"""Create the records schema and its first table, records.events.

records (P3) gets its own schema, owned by clearbuy_owner, and one table split
by month in UTC: December 2026 to June 2027, plus a DEFAULT partition as a
safety net (later months come from M5's monthly job). The parent and every
partition get ENABLE, FORCE and the tenant rule. Only clearbuy_records may
insert, and it does so only through records.write_event, a narrow SECURITY
DEFINER function that clearbuy_tasks may call (CF-113 items 93 to 97 and 99 to
103). Runs as clearbuy_owner, which may SET ROLE to clearbuy_records.

Revision ID: f9900da07086
Revises: 9c4e1b7d2a60
Create Date: 2026-12-04 22:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f9900da07086"
down_revision: str | Sequence[str] | None = "9c4e1b7d2a60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Part A: the schema and its rights. The default privileges come first, so the
# table and every partition created below get INSERT for clearbuy_records.
SCHEMA = (
    "CREATE SCHEMA records",
    "GRANT USAGE ON SCHEMA records TO clearbuy_records, clearbuy_tasks",
    "ALTER DEFAULT PRIVILEGES FOR ROLE clearbuy_owner IN SCHEMA records"
    " GRANT INSERT ON TABLES TO clearbuy_records",
)

# Part B: the table. No foreign key to settings.tenants, on purpose: records
# outlive what they describe (kept up to 7 years), a RESTRICT key would block
# deleting a tenant, and the work rows saved in the same transaction already
# refuse an unknown tenant (E3, December 4). request_id is built by PostgreSQL
# from trace_id, so the two can never disagree (Appendix F, point 4).
EVENTS = """
CREATE TABLE records.events (
    record_id uuid NOT NULL DEFAULT gen_random_uuid(),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    tenant_id varchar(12) NOT NULL
        DEFAULT NULLIF(current_setting('app.tenant_id', true), ''),
    trace_id varchar(32) NOT NULL,
    request_id varchar(20)
        GENERATED ALWAYS AS ('req-' || left(trace_id, 16)) STORED,
    task_id varchar(24),
    step_id varchar(16) NOT NULL,
    parent_step_id varchar(16),
    identity_id varchar(64),
    part varchar(8) NOT NULL CONSTRAINT events_part_known
        CHECK (part ~ '^(L[1-9]|P[1-5])$'),
    operation varchar(64) NOT NULL,
    outcome varchar(16) NOT NULL,
    PRIMARY KEY (record_id, recorded_at)
) PARTITION BY RANGE (recorded_at)
"""

# Part C: the months, in UTC, and the DEFAULT partition. A partition queried
# directly uses only its own policies (item 82), so each gets its own lock.
# USING with no WITH CHECK applies the same rule to new rows; NULLIF: empty
# means no tenant.
PARTITIONS = (
    "ALTER TABLE records.events ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2026_12 PARTITION OF records.events"
    " FOR VALUES FROM ('2026-12-01 00:00:00+00') TO ('2027-01-01 00:00:00+00')",
    "ALTER TABLE records.events_2026_12"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2026_12"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2027_01 PARTITION OF records.events"
    " FOR VALUES FROM ('2027-01-01 00:00:00+00') TO ('2027-02-01 00:00:00+00')",
    "ALTER TABLE records.events_2027_01"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2027_01"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2027_02 PARTITION OF records.events"
    " FOR VALUES FROM ('2027-02-01 00:00:00+00') TO ('2027-03-01 00:00:00+00')",
    "ALTER TABLE records.events_2027_02"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2027_02"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2027_03 PARTITION OF records.events"
    " FOR VALUES FROM ('2027-03-01 00:00:00+00') TO ('2027-04-01 00:00:00+00')",
    "ALTER TABLE records.events_2027_03"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2027_03"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2027_04 PARTITION OF records.events"
    " FOR VALUES FROM ('2027-04-01 00:00:00+00') TO ('2027-05-01 00:00:00+00')",
    "ALTER TABLE records.events_2027_04"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2027_04"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2027_05 PARTITION OF records.events"
    " FOR VALUES FROM ('2027-05-01 00:00:00+00') TO ('2027-06-01 00:00:00+00')",
    "ALTER TABLE records.events_2027_05"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2027_05"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_2027_06 PARTITION OF records.events"
    " FOR VALUES FROM ('2027-06-01 00:00:00+00') TO ('2027-07-01 00:00:00+00')",
    "ALTER TABLE records.events_2027_06"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_2027_06"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "CREATE TABLE records.events_default PARTITION OF records.events DEFAULT",
    "ALTER TABLE records.events_default"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON records.events_default"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
)

# Part D: the one door. SECURITY DEFINER runs as the owner (clearbuy_records);
# the fixed search_path stops a caller slipping in a look-alike table. There is
# no tenant input: tenant_id comes from the caller's badge, which the policy
# also checks; record_id, recorded_at and request_id are filled by PostgreSQL.
WRITE_EVENT = """
CREATE FUNCTION records.write_event(
    p_part text,
    p_operation text,
    p_outcome text,
    p_trace_id text,
    p_task_id text,
    p_step_id text,
    p_parent_step_id text,
    p_identity_id text
)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    INSERT INTO records.events (
        part, operation, outcome, trace_id,
        task_id, step_id, parent_step_id, identity_id
    )
    VALUES (
        p_part, p_operation, p_outcome, p_trace_id,
        p_task_id, p_step_id, p_parent_step_id, p_identity_id
    )
$$
"""

# The hand-over, as in job 7 (row-level security and FORCE): the new owner
# needs CREATE on the schema (lent for a moment), and clearbuy_owner must be
# able to SET ROLE to it (item 79, widened).
HAND_OVER = (
    "GRANT CREATE ON SCHEMA records TO clearbuy_records",
    "ALTER FUNCTION"
    " records.write_event(text, text, text, text, text, text, text, text)"
    " OWNER TO clearbuy_records",
    "REVOKE CREATE ON SCHEMA records FROM clearbuy_records",
)

# Part E: after the hand-over (an owner change would rewrite a grant made to the
# old owner), as clearbuy_records. New functions are callable by PUBLIC by
# default, so that goes first; then only clearbuy_tasks may call it.
CALLERS = (
    "SET ROLE clearbuy_records",
    "REVOKE EXECUTE ON FUNCTION"
    " records.write_event(text, text, text, text, text, text, text, text)"
    " FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION"
    " records.write_event(text, text, text, text, text, text, text, text)"
    " TO clearbuy_tasks",
    "RESET ROLE",
)

# Part F: the reverse, last first. The function is dropped by its owner; dropping
# the table drops its partitions and their policies with it.
UNDO = (
    "SET ROLE clearbuy_records",
    "DROP FUNCTION records.write_event(text, text, text, text, text, text, text, text)",
    "RESET ROLE",
    "DROP TABLE records.events",
    "ALTER DEFAULT PRIVILEGES FOR ROLE clearbuy_owner IN SCHEMA records"
    " REVOKE INSERT ON TABLES FROM clearbuy_records",
    "REVOKE USAGE ON SCHEMA records FROM clearbuy_records, clearbuy_tasks",
    "DROP SCHEMA records",
)


def upgrade() -> None:
    """Create the schema, the table and its months, then the one door."""
    for statement in SCHEMA:
        op.execute(statement)
    op.execute(EVENTS)
    for statement in PARTITIONS:
        op.execute(statement)
    op.execute(WRITE_EVENT)
    for statement in HAND_OVER + CALLERS:
        op.execute(statement)


def downgrade() -> None:
    """Undo everything in reverse: the door, the table, the rights, the schema."""
    for statement in UNDO:
        op.execute(statement)
