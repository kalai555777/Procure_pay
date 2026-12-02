"""Turn on row-level security, and add the two narrow cross-tenant functions.

Every table except tasks.checkpoint_migrations gets ENABLE and FORCE ROW LEVEL
SECURITY and one policy: a row counts only when its tenant_id matches the
tenant set for the transaction (Chapter 17.5, AD-216). clearbuy_definer gets
only the reach its two SECURITY DEFINER functions need; clearbuy_tasks may
call them, and loses its direct read of settings.tenants (CF-113 items 67 to
79). Runs as clearbuy_owner, which may SET ROLE to clearbuy_definer.

Revision ID: 9c4e1b7d2a60
Revises: 3136c2acc14e
Create Date: 2026-11-30 18:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9c4e1b7d2a60"
down_revision: str | Sequence[str] | None = "3136c2acc14e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Part A: the tenant rule on every table but tasks.checkpoint_migrations (item 71).
# FORCE: the owner (clearbuy_owner) obeys it too. USING with no WITH CHECK applies
# the same rule to new rows. true = missing_ok; NULLIF: empty means no tenant.
TENANT_RULE = (
    "ALTER TABLE settings.tenants ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON settings.tenants"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.purchase_counters"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.purchase_counters"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.purchases ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.purchases"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.tasks ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.tasks"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.claims ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.claims"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.checkpoints ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.checkpoints"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.checkpoint_blobs"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.checkpoint_blobs"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
    "ALTER TABLE tasks.checkpoint_writes"
    " ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY",
    "CREATE POLICY tenant_isolation ON tasks.checkpoint_writes"
    " USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))",
)

# Part B: rights and rules for clearbuy_definer only; rules add up, so others
# keep only Part A's. It may see and lock queued tasks but never change them.
DEFINER_REACH = (
    "GRANT USAGE ON SCHEMA tasks, settings TO clearbuy_definer",
    "GRANT SELECT, UPDATE ON tasks.tasks TO clearbuy_definer",
    "GRANT INSERT ON tasks.claims TO clearbuy_definer",
    "GRANT SELECT ON settings.tenants TO clearbuy_definer",
    "CREATE POLICY definer_sees_queue ON tasks.tasks FOR SELECT TO clearbuy_definer"
    " USING (status = 'queued')",
    "CREATE POLICY definer_locks_queue ON tasks.tasks FOR UPDATE TO clearbuy_definer"
    " USING (status = 'queued') WITH CHECK (false)",
    "CREATE POLICY definer_claims ON tasks.claims FOR INSERT TO clearbuy_definer"
    " WITH CHECK (true)",
    "CREATE POLICY definer_finds_tenants ON settings.tenants FOR SELECT"
    " TO clearbuy_definer USING (true)",
)

# Part C: SECURITY DEFINER runs as the owner (clearbuy_definer); the fixed
# search_path stops a caller slipping in look-alike tables. 60 seconds is
# AD-090's claim length and must match CLAIM_LENGTH in claims.py.
PICK_NEXT_TASK = """
CREATE FUNCTION tasks.pick_next_task(p_worker_id text)
RETURNS TABLE (tenant_id varchar, task_id varchar)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    WITH next_task AS (
        SELECT t.tenant_id, t.task_id
        FROM tasks.tasks AS t
        WHERE t.status = 'queued'
        ORDER BY t.created_at, t.task_id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    ), claimed AS (
        INSERT INTO tasks.claims (tenant_id, task_id, worker_id, expires_at)
        SELECT n.tenant_id, n.task_id, p_worker_id, now() + interval '60 seconds'
        FROM next_task AS n
    )
    SELECT n.tenant_id, n.task_id FROM next_task AS n
$$
"""

TENANT_ID_FOR_NAME = """
CREATE FUNCTION tasks.tenant_id_for_name(p_name text)
RETURNS SETOF varchar
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT t.tenant_id FROM settings.tenants AS t
    WHERE t.name = p_name
    ORDER BY t.tenant_id
$$
"""

# The hand-over: the new owner needs CREATE on the schema (lent for a moment),
# and clearbuy_owner must be able to SET ROLE to it (item 79).
HAND_OVER = (
    "GRANT CREATE ON SCHEMA tasks TO clearbuy_definer",
    "ALTER FUNCTION tasks.pick_next_task(text) OWNER TO clearbuy_definer",
    "ALTER FUNCTION tasks.tenant_id_for_name(text) OWNER TO clearbuy_definer",
    "REVOKE CREATE ON SCHEMA tasks FROM clearbuy_definer",
)

# Part D: after the hand-over (an owner change would rewrite a grant made to the
# old owner), as clearbuy_definer. New functions are callable by PUBLIC by
# default, so that goes first. Then item 56's exception is replaced (decision D).
CALLERS = (
    "SET ROLE clearbuy_definer",
    "REVOKE EXECUTE ON FUNCTION tasks.pick_next_task(text) FROM PUBLIC",
    "REVOKE EXECUTE ON FUNCTION tasks.tenant_id_for_name(text) FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION tasks.pick_next_task(text) TO clearbuy_tasks",
    "GRANT EXECUTE ON FUNCTION tasks.tenant_id_for_name(text)"
    " TO clearbuy_tasks, clearbuy_owner",
    "RESET ROLE",
    "REVOKE SELECT ON settings.tenants FROM clearbuy_tasks",
    "REVOKE USAGE ON SCHEMA settings FROM clearbuy_tasks",
)

# Part E: the reverse, last first. The functions are dropped by their owner.
UNDO = (
    "GRANT USAGE ON SCHEMA settings TO clearbuy_tasks",
    "GRANT SELECT ON settings.tenants TO clearbuy_tasks",
    "SET ROLE clearbuy_definer",
    "DROP FUNCTION tasks.tenant_id_for_name(text)",
    "DROP FUNCTION tasks.pick_next_task(text)",
    "RESET ROLE",
    "DROP POLICY definer_finds_tenants ON settings.tenants",
    "DROP POLICY definer_claims ON tasks.claims",
    "DROP POLICY definer_locks_queue ON tasks.tasks",
    "DROP POLICY definer_sees_queue ON tasks.tasks",
    "REVOKE SELECT ON settings.tenants FROM clearbuy_definer",
    "REVOKE INSERT ON tasks.claims FROM clearbuy_definer",
    "REVOKE SELECT, UPDATE ON tasks.tasks FROM clearbuy_definer",
    "REVOKE USAGE ON SCHEMA tasks, settings FROM clearbuy_definer",
    "DROP POLICY tenant_isolation ON tasks.checkpoint_writes",
    "ALTER TABLE tasks.checkpoint_writes"
    " NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON tasks.checkpoint_blobs",
    "ALTER TABLE tasks.checkpoint_blobs"
    " NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON tasks.checkpoints",
    "ALTER TABLE tasks.checkpoints"
    " NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON tasks.claims",
    "ALTER TABLE tasks.claims NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON tasks.tasks",
    "ALTER TABLE tasks.tasks NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON tasks.purchases",
    "ALTER TABLE tasks.purchases"
    " NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON tasks.purchase_counters",
    "ALTER TABLE tasks.purchase_counters"
    " NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
    "DROP POLICY tenant_isolation ON settings.tenants",
    "ALTER TABLE settings.tenants"
    " NO FORCE ROW LEVEL SECURITY, DISABLE ROW LEVEL SECURITY",
)


def upgrade() -> None:
    """Turn on the tenant rule, then build and hand over the two functions."""
    for statement in TENANT_RULE + DEFINER_REACH:
        op.execute(statement)
    op.execute(PICK_NEXT_TASK)
    op.execute(TENANT_ID_FOR_NAME)
    for statement in HAND_OVER + CALLERS:
        op.execute(statement)


def downgrade() -> None:
    """Undo everything in reverse: callers, functions, definer, tenant rule."""
    for statement in UNDO:
        op.execute(statement)
