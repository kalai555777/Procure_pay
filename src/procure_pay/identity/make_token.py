"""The laptop's sign-in: issue an identity context for a tenant ID (L2, laptop only).

A stand-in for Cognito's sign-in; M1-21 swaps this file. Run it as
``python -m procure_pay.identity.make_token TENANT_ID IDENTITY``: it prints
one token. It runs only when APP_ENV is in LOCAL_ENVIRONMENTS (item 132) and
logs in as clearbuy_settings, L2's own login (items 124 and 131).
"""

import argparse
import os
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from procure_pay import db
from procure_pay.environments import LOCAL_ENVIRONMENTS
from procure_pay.identity.check import AUDIENCE, ISSUER
from procure_pay.identity.signer import load_private_key, sign
from procure_pay.models import Tenant

LIFETIME_SECONDS = 600
# Test Arun's sign-in details (item 128); the identity and tenant are given.
KIND = "person"
CLIENT = "clearbuy-test"
CONFIRMED_BY = ["pwd"]
TEAMS: list[str] = []


class TokenMakerError(Exception):
    """The token maker cannot issue a token."""


def _require_local() -> None:
    if os.environ.get("APP_ENV") not in LOCAL_ENVIRONMENTS:
        allowed = ", ".join(sorted(LOCAL_ENVIRONMENTS))
        raise TokenMakerError(f"The token maker runs only when APP_ENV is: {allowed}")


def make_token(
    session: Session,
    tenant_id: str,
    identity_id: str,
    private_key: str,
    now: int | None = None,
) -> str:
    """Issue a signed identity context for a tenant that exists, lasting 10 minutes."""
    _require_local()
    # Badge on for this tenant: under FORCE, only its own row is visible (item 131).
    db.set_tenant(session, tenant_id)
    found = session.scalars(
        select(Tenant.tenant_id).where(Tenant.tenant_id == tenant_id)
    ).one_or_none()
    if found is None:
        raise TokenMakerError(f"No tenant has the ID {tenant_id!r}")
    issued_at = int(time.time()) if now is None else now
    claims = {
        "sub": identity_id,
        "tenant_id": tenant_id,
        "kind": KIND,
        "client": CLIENT,
        "teams": TEAMS,
        "amr": CONFIRMED_BY,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": issued_at,
        "exp": issued_at + LIFETIME_SECONDS,
    }
    return sign(claims, private_key)


def main() -> None:
    """Print one token for the given tenant ID and identity."""
    _require_local()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant_id")
    parser.add_argument("identity_id")
    args = parser.parse_args()
    engine = db.create_app_engine(db.load_settings())
    try:
        with db.create_session_factory(engine)() as session:
            key = load_private_key()
            print(make_token(session, args.tenant_id, args.identity_id, key))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
