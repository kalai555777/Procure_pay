"""The laptop's signer: signs the identity context with the local P-256 key (L2).

A stand-in for the KMS key; M1-22 swaps this file. Only the token maker and
the tests use it: the api service never holds the private key (item 118).
"""

import os
from pathlib import Path
from typing import Any

import jwt

from procure_pay.identity.check import ALGORITHM

PRIVATE_KEY_VARIABLE = "IDENTITY_PRIVATE_KEY_FILE"


def load_private_key() -> str:
    """Read the private key from the file IDENTITY_PRIVATE_KEY_FILE names."""
    return Path(os.environ[PRIVATE_KEY_VARIABLE]).read_text(encoding="utf-8")


def sign(claims: dict[str, Any], private_key: str) -> str:
    """Sign the claims as an ES256 JWT and return the token."""
    return jwt.encode(claims, private_key, algorithm=ALGORITHM)
