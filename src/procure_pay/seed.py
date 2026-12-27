"""Seed the test tenants, counters and first role holders (local, ci, test only).

Run with ``python -m procure_pay.seed``. Safe to rerun: it adds only what
is missing and never changes an existing counter. It refuses to run unless
``APP_ENV`` is in ``LOCAL_ENVIRONMENTS`` (CF-113 item 132).
"""

import os
import secrets
import string

from sqlalchemy import text
from sqlalchemy.orm import Session

from procure_pay import db
from procure_pay.environments import LOCAL_ENVIRONMENTS
from procure_pay.models import PurchaseCounter, RoleAssignment, Tenant
from procure_pay.role_assignments import ADMINISTRATOR

SEED_TENANTS = {"KAB Company": 3105, "Test Co.": 2001}
# Each seeded tenant's first administrator: a made-up, test-only identity (item
# 150). A real tenant's first administrator comes from M6's set-up command.
SEED_ADMINISTRATOR = "a7d3c9e2-5b14-4f6a-8e21-3c9b0d7f4a18"
SEED_ASSIGNED_BY = "seed"
# Test Arun, KAB Company's requester, so he may submit and read his own
# purchases (items 157, 178). Only at KAB: tests give other roles themselves.
SEED_REQUESTER = "6f1c2e9a-3b7d-4e2a-9c5f-0d8b7a1e4c23"
SEED_REQUESTER_TENANT = "KAB Company"
REQUESTER = "requester"
_ID_ALPHABET = string.ascii_lowercase + string.digits


class SeedError(Exception):
    """The seed cannot run safely."""


def new_tenant_id() -> str:
    """Return a new random tenant ID: "t-" and 10 lowercase letters and digits."""
    return "t-" + "".join(secrets.choice(_ID_ALPHABET) for _ in range(10))


def _add_role(session: Session, tenant_id: str, identity_id: str, role: str) -> None:
    # Only if missing, so a rerun adds nothing; under the tenant's badge.
    if session.get(RoleAssignment, (tenant_id, identity_id, role)) is None:
        session.add(
            RoleAssignment(
                tenant_id=tenant_id,
                identity_id=identity_id,
                role=role,
                assigned_by=SEED_ASSIGNED_BY,
            )
        )


def seed(session: Session) -> dict[str, str]:
    """Add each seed tenant and its counter if missing; return name to tenant ID."""
    seeded: dict[str, str] = {}
    for name, first_number in SEED_TENANTS.items():
        # Under FORCE the owner sees no rows without a tenant (item 76), so the
        # rerun check asks the narrow lookup function, which returns IDs only.
        matches = session.scalars(
            text("SELECT * FROM tasks.tenant_id_for_name(:name)"),
            {"name": name},
        ).all()
        if len(matches) > 1:
            raise SeedError(f"More than one tenant is named {name!r}")
        tenant_id: str = matches[0] if matches else new_tenant_id()
        # Badge on for this tenant before touching its rows.
        db.set_tenant(session, tenant_id)
        if not matches:
            session.add(Tenant(tenant_id=tenant_id, name=name))
            session.flush()
        if session.get(PurchaseCounter, tenant_id) is None:
            session.add(PurchaseCounter(tenant_id=tenant_id, next_number=first_number))
        _add_role(session, tenant_id, SEED_ADMINISTRATOR, ADMINISTRATOR)
        if name == SEED_REQUESTER_TENANT:
            _add_role(session, tenant_id, SEED_REQUESTER, REQUESTER)
        # Write this tenant's rows now, before the badge changes to the next one.
        session.flush()
        seeded[name] = tenant_id
    session.commit()
    return seeded


def main() -> None:
    """Run the seed against the configured database, only in an allowed APP_ENV."""
    app_env = os.environ.get("APP_ENV")
    if app_env not in LOCAL_ENVIRONMENTS:
        allowed = ", ".join(sorted(LOCAL_ENVIRONMENTS))
        raise SeedError(f"The seed runs only when APP_ENV is one of: {allowed}")
    engine = db.create_app_engine(db.load_settings())
    try:
        with db.create_session_factory(engine)() as session:
            for name, tenant_id in seed(session).items():
                print(f"{name}: {tenant_id}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
