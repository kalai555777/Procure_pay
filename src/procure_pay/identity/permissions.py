"""L2's permission check: may this person do this, or see this? (Clearbuy 9.9).

The roles a person holds come from settings.role_assignments, read live
through L2's own pool as clearbuy_settings (CF-113 items 115, 144, 164); what
each role may do comes from the policy files (items 145, 158). Each attempt
has 1 second, with one retry; if neither finishes, the answer is no (AD-079,
items 151, 152).
"""

import functools

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db
from procure_pay.errors import ClearbuyError
from procure_pay.identity.check import IdentityContext
from procure_pay.models import RoleAssignment
from procure_pay.policy import ALL_PURCHASES, THEIR_OWN_REQUESTS, Policy

# One try and one retry, each with 1 second (AD-079, item 152).
ATTEMPTS = 2
# The seeing scopes whose purchase filter exists today. their_teams_requests
# waits for a purchase's team, so someone who is only a manager sees nothing
# and gets 403 (item 174).
FILTERED_SCOPES = frozenset({THEIR_OWN_REQUESTS, ALL_PURCHASES})


@functools.cache
def _settings_session_factory() -> sessionmaker[Session]:
    settings = db.load_settings(db.SETTINGS_LOGIN.user)
    return db.create_session_factory(db.create_settings_engine(settings))


def get_settings_factory() -> sessionmaker[Session]:
    """Lend L2's session factory; a dependency, so tests can point it elsewhere."""
    return _settings_session_factory()


def roles_of(session: Session, tenant_id: str, identity_id: str) -> list[str]:
    """Read the Clearbuy roles a person holds at a tenant, under its badge."""
    db.set_tenant(session, tenant_id)
    return list(
        session.scalars(
            select(RoleAssignment.role).where(
                RoleAssignment.tenant_id == tenant_id,
                RoleAssignment.identity_id == identity_id,
            )
        )
    )


def _read_roles(factory: sessionmaker[Session], identity: IdentityContext) -> list[str]:
    """The person's Clearbuy roles, with one retry; refuse if neither finishes."""
    for _ in range(ATTEMPTS):
        try:
            with factory() as session:
                return roles_of(session, identity.tenant_id, identity.identity_id)
        except OperationalError, PoolTimeoutError:
            # A statement past 1 second (QueryCanceled), a lost connection, or
            # no free connection within 1 second: try once more (item 152).
            continue
    raise ClearbuyError(
        "permission_check_failed",
        "The permission check could not finish. Try again.",
        403,
    )


def _denied() -> ClearbuyError:
    return ClearbuyError(
        "permission_denied", "You do not have permission to do this.", 403
    )


def is_allowed(
    factory: sessionmaker[Session],
    policy: Policy,
    identity: IdentityContext,
    action: str,
) -> bool:
    """Whether the person may do the action; refuse if the check cannot finish."""
    # Bad code fails here, before any database work (item 165).
    policy.allows((), action)
    return policy.allows(_read_roles(factory, identity), action)


def ensure_allowed(
    factory: sessionmaker[Session],
    policy: Policy,
    identity: IdentityContext,
    action: str,
) -> None:
    """Refuse with 403 unless the person may do the action (CF-113 item 172).

    Each route calls this on its first line, after FastAPI has checked the
    body and path: 401 (token), then 422 (shape), then 403, then the work.
    """
    if not is_allowed(factory, policy, identity, action):
        raise _denied()


def ensure_can_see(
    factory: sessionmaker[Session],
    policy: Policy,
    identity: IdentityContext,
) -> frozenset[str]:
    """Return what the person may see; refuse with 403 if nothing (item 176).

    Read routes call this on their first line, in item 172's order, then
    filter their query by the scopes: a purchase outside them is a 404.
    """
    scopes = policy.scopes_of(_read_roles(factory, identity)) & FILTERED_SCOPES
    if not scopes:
        # No purchase-seeing scope at all: a refusal about the person (175).
        raise _denied()
    return scopes
