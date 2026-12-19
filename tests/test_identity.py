"""Tests for the identity context on every /v1 request (M2-02, L2 and L1)."""

import base64
import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from procure_pay.identity import make_token as token_maker
from procure_pay.identity.check import PUBLIC_KEY_VARIABLE, read_identity
from procure_pay.identity.make_token import TokenMakerError
from procure_pay.identity.signer import load_private_key, sign
from procure_pay.models import Task
from procure_pay.setup_database import SETTINGS_ROLE, TASKS_ROLE

type Badge = Callable[[Session, str], None]
type IssueToken = Callable[..., str]
type ConnectAs = Callable[[str, str], psycopg.Connection[Any]]
type Login = Callable[[str], None]

URL = "/v1/purchases"
BODY = {"summary": "Renew the Solid design licence for 12 seats"}
# Item 54: clearbuy_tasks holds no right at all on the tenants table.
NO_RIGHTS = (
    "SELECT has_schema_privilege('clearbuy_tasks', 'settings', 'USAGE'),"
    " has_table_privilege('clearbuy_tasks', 'settings.tenants',"
    " 'SELECT, INSERT, UPDATE, DELETE, REFERENCES, TRIGGER')"
)
LOOKUP = "SELECT * FROM tasks.tenant_id_for_name('KAB Company')"


def _refused(client: TestClient, authorization: str | None, code: str) -> None:
    # Item 129: 401, the shared error format, and how to sign in.
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    if authorization is not None:
        headers["Authorization"] = authorization
    reply = client.post(URL, json=BODY, headers=headers)
    assert reply.status_code == 401
    assert reply.headers["WWW-Authenticate"] == "Bearer"
    assert reply.json()["error"]["code"] == code


def _task(tenant_id: str, task_id: str, requester: str) -> Task:
    return Task(
        tenant_id=tenant_id,
        task_id=task_id,
        purchase_number=None,
        requester=requester,
        status="queued",
        trace_id="0" * 32,
    )


def _claims(token: str) -> dict[str, Any]:
    # A real token's claims, read without checking, to make a changed copy.
    claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return claims


@pytest.mark.parametrize(
    "authorization",
    [
        pytest.param(None, id="no header"),
        pytest.param("Basic dGVzdA==", id="not bearer"),
        pytest.param("Bearer", id="no token"),
    ],
)
def test_a_request_without_a_bearer_token_gets_401(
    client: TestClient, authorization: str | None
) -> None:
    _refused(client, authorization, "identity_missing")


def test_a_token_that_is_not_a_jwt_gets_401(client: TestClient) -> None:
    _refused(client, "Bearer not-a-token", "identity_invalid")


def test_an_expired_token_gets_401(
    client: TestClient, seeded: dict[str, str], issue_token: IssueToken
) -> None:
    # Issued 700 seconds ago: expired 100 seconds ago, past the 5 seconds' leeway.
    token = issue_token(seeded["KAB Company"], now=int(time.time()) - 700)
    _refused(client, f"Bearer {token}", "identity_invalid")


@pytest.mark.parametrize(
    ("claim", "value"), [("iss", "someone-else"), ("aud", "another-api")]
)
def test_a_wrong_issuer_or_audience_gets_401(
    client: TestClient,
    seeded: dict[str, str],
    issue_token: IssueToken,
    claim: str,
    value: str,
) -> None:
    claims = _claims(issue_token(seeded["KAB Company"]))
    claims[claim] = value
    forged = sign(claims, load_private_key())
    _refused(client, f"Bearer {forged}", "identity_invalid")


def test_a_token_not_signed_by_the_laptops_key_gets_401(
    client: TestClient, seeded: dict[str, str], issue_token: IssueToken
) -> None:
    other_key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    forged = sign(_claims(issue_token(seeded["KAB Company"])), other_key.decode())
    _refused(client, f"Bearer {forged}", "identity_invalid")


def test_a_token_changed_from_kab_to_test_co_gets_401(
    client: TestClient, seeded: dict[str, str], issue_token: IssueToken
) -> None:
    # The payload is readable, but the signature covers it (Q-d).
    token = issue_token(seeded["KAB Company"])
    header, _, signature = token.split(".")
    claims = _claims(token)
    claims["tenant_id"] = seeded["Test Co."]
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    changed = ".".join([header, body.decode(), signature])
    _refused(client, f"Bearer {changed}", "identity_invalid")


def test_clearbuy_tasks_can_no_longer_run_the_lookup(
    migrated_database: str, connect_as: ConnectAs
) -> None:
    # Job 9 (the lookup function's EXECUTE taken from clearbuy_tasks).
    with connect_as(TASKS_ROLE, migrated_database) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(LOOKUP)


def test_foreign_keys_work_with_no_rights_on_tenants(
    migrated_database: str,
    superuser: tuple[Any, str],
    connect_as: ConnectAs,
    session: Session,
    badge: Badge,
    seeded: dict[str, str],
    arun: str,
) -> None:
    # Item 54: PostgreSQL checks the key itself, so clearbuy_tasks needs no rights.
    settings, _ = superuser
    with connect_as(settings.user, migrated_database) as connection:
        assert connection.execute(NO_RIGHTS).fetchone() == (False, False)
    kab = seeded["KAB Company"]
    badge(session, kab)
    session.add(_task(kab, "TK-0001", arun))
    session.commit()
    # Wearing a missing tenant's badge, the rule lets the row through, so the
    # foreign key is what refuses it.
    badge(session, "t-zzzzzzzzzz")
    session.add(_task("t-zzzzzzzzzz", "TK-0002", arun))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


@pytest.mark.parametrize(
    "app_env", [pytest.param(None, id="missing"), pytest.param("live", id="live")]
)
def test_the_token_maker_refuses_outside_local_environments(
    app_env: str | None,
    monkeypatch: pytest.MonkeyPatch,
    seeded: dict[str, str],
    issue_token: IssueToken,
) -> None:
    if app_env is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", app_env)
    with pytest.raises(TokenMakerError, match="ci, local, test"):
        issue_token(seeded["KAB Company"])


def test_the_token_maker_refuses_a_tenant_id_with_no_row(
    issue_token: IssueToken,
) -> None:
    # Item 131: the tenant's row must exist under its own badge.
    with pytest.raises(TokenMakerError, match="t-nosuchten0"):
        issue_token("t-nosuchten0")


def test_the_command_prints_a_token_for_the_tenant(
    seeded: dict[str, str],
    login: Login,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arun: str,
) -> None:
    # As the token service runs it: L2's own login (item 124), two inputs.
    login(SETTINGS_ROLE)
    monkeypatch.setattr(sys, "argv", ["make_token", seeded["KAB Company"], arun])
    token_maker.main()
    token = capsys.readouterr().out.strip()
    public_key = Path(os.environ[PUBLIC_KEY_VARIABLE]).read_text(encoding="utf-8")
    identity = read_identity(token, public_key)
    assert (identity.tenant_id, identity.identity_id) == (seeded["KAB Company"], arun)
