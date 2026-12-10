"""Check the identity context: the signed token on every /v1 request (L2).

The api service (L1, the front door) checks tokens with the public key only
and never holds the private key (CF-113 item 118). Phase B keeps this file:
M1-22 changes only where the public key comes from.
"""

import functools
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import jwt
from fastapi import Header

from procure_pay.errors import ClearbuyError

ALGORITHM = "ES256"
ISSUER = "clearbuy-l2"
AUDIENCE = "clearbuy-api"
LEEWAY_SECONDS = 5
# The fields of 9.8 (item 120): PyJWT refuses a token missing any of them.
REQUIRED_CLAIMS = [
    "sub",
    "iat",
    "exp",
    "iss",
    "aud",
    "amr",
    "tenant_id",
    "kind",
    "client",
    "teams",
]
_TENANT_ID = re.compile(r"t-[a-z0-9]{10}")
PUBLIC_KEY_VARIABLE = "IDENTITY_PUBLIC_KEY_FILE"
# HTTP's rule for a 401: say which kind of sign-in is wanted (item 129).
_CHALLENGE = {"WWW-Authenticate": "Bearer"}


class IdentityInvalid(Exception):
    """The token is not a valid identity context."""


@dataclass(frozen=True)
class IdentityContext:
    """Who is acting, for which tenant: the checked fields of one token (9.8)."""

    identity_id: str
    tenant_id: str
    kind: str
    client: str
    teams: tuple[str, ...]
    confirmed_by: tuple[str, ...]
    issued_at: int
    expires_at: int


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise IdentityInvalid
    return value


def _texts(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise IdentityInvalid
    return tuple(value)


def read_identity(token: str, public_key: str) -> IdentityContext:
    """Check a token's signature and claims, and return its identity context."""
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            public_key,
            # Fixed here, never taken from the token's own header.
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            leeway=LEEWAY_SECONDS,
            options={"require": REQUIRED_CLAIMS},
        )
    except jwt.InvalidTokenError:
        raise IdentityInvalid from None
    tenant_id = _text(claims["tenant_id"])
    # The tenant ends up in set_config: only Appendix F's shape gets that far.
    if _TENANT_ID.fullmatch(tenant_id) is None:
        raise IdentityInvalid
    return IdentityContext(
        identity_id=_text(claims["sub"]),
        tenant_id=tenant_id,
        kind=_text(claims["kind"]),
        client=_text(claims["client"]),
        teams=_texts(claims["teams"]),
        confirmed_by=_texts(claims["amr"]),
        issued_at=int(claims["iat"]),
        expires_at=int(claims["exp"]),
    )


@functools.cache
def _public_key() -> str:
    return Path(os.environ[PUBLIC_KEY_VARIABLE]).read_text(encoding="utf-8")


def current_identity(
    authorization: Annotated[str | None, Header()] = None,
) -> IdentityContext:
    """Read the Bearer token on a /v1 request and return its identity context."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ClearbuyError(
            "identity_missing",
            "Send an Authorization: Bearer token.",
            401,
            headers=_CHALLENGE,
        )
    try:
        return read_identity(token.strip(), _public_key())
    except IdentityInvalid:
        raise ClearbuyError(
            "identity_invalid",
            "The token is not valid. Sign in again.",
            401,
            headers=_CHALLENGE,
        ) from None
