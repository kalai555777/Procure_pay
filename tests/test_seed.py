"""Tests for the seed command and the tables' tenant rules."""

import re
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from procure_pay import seed
from procure_pay.environments import LOCAL_ENVIRONMENTS
from procure_pay.models import Purchase, PurchaseCounter, RoleAssignment, Task, Tenant

type Badge = Callable[[Session, str], None]

TRACE_ID = "0" * 32
# A made-up requester: these tests are about tenants, not about who asked.
OTHER_REQUESTER = "0e5f7a21-6c3b-4d8e-9a1f-2b7c4d6e8f10"


def _task(tenant_id: str, task_id: str, purchase_number: str | None) -> Task:
    return Task(
        tenant_id=tenant_id,
        task_id=task_id,
        purchase_number=purchase_number,
        requester=OTHER_REQUESTER,
        status="queued",
        trace_id=TRACE_ID,
    )


def _ids_named(session: Session, name: str) -> list[str]:
    # The owner sees no tenant rows without a badge, so count through the lookup.
    return list(
        session.scalars(
            text("SELECT * FROM tasks.tenant_id_for_name(:name)"), {"name": name}
        )
    )


def test_seed_adds_both_tenants_and_their_counters(
    owner_session: Session, badge: Badge
) -> None:
    ids = seed.seed(owner_session)
    assert set(ids) == {"KAB Company", "Test Co."}
    assert all(re.fullmatch(r"t-[a-z0-9]{10}", tenant_id) for tenant_id in ids.values())
    counters: dict[str, int] = {}
    for tenant_id in ids.values():
        # Each tenant's counter is visible only under its own badge.
        badge(owner_session, tenant_id)
        counter = owner_session.get(PurchaseCounter, tenant_id)
        assert counter is not None
        counters[tenant_id] = counter.next_number
    assert counters == {ids["KAB Company"]: 3105, ids["Test Co."]: 2001}


def test_seed_twice_adds_nothing_and_keeps_counters(
    owner_session: Session, badge: Badge
) -> None:
    first = seed.seed(owner_session)
    badge(owner_session, first["KAB Company"])
    counter = owner_session.get(PurchaseCounter, first["KAB Company"])
    assert counter is not None
    counter.next_number = 3106
    owner_session.commit()
    assert seed.seed(owner_session) == first
    assert _ids_named(owner_session, "KAB Company") == [first["KAB Company"]]
    assert _ids_named(owner_session, "Test Co.") == [first["Test Co."]]
    owner_session.refresh(counter)
    assert counter.next_number == 3106


def test_seed_gives_test_arun_the_requester_role_at_kab_only(
    owner_session: Session, badge: Badge
) -> None:
    # Item 178: test Arun is KAB Company's requester; Test Co. gets no such row.
    ids = seed.seed(owner_session)
    held: dict[str, list[tuple[str, str, str]]] = {}
    for name, tenant_id in ids.items():
        badge(owner_session, tenant_id)
        rows = owner_session.scalars(
            select(RoleAssignment).order_by(RoleAssignment.role)
        ).all()
        held[name] = [(row.identity_id, row.role, row.assigned_by) for row in rows]
    assert held == {
        "KAB Company": [
            (seed.SEED_REQUESTER, "requester", seed.SEED_ASSIGNED_BY),
            (seed.SEED_ADMINISTRATOR, "tenant_administrator", seed.SEED_ASSIGNED_BY),
        ],
        "Test Co.": [
            (seed.SEED_ADMINISTRATOR, "tenant_administrator", seed.SEED_ASSIGNED_BY)
        ],
    }


def test_seed_refuses_two_tenants_with_the_same_name(
    owner_session: Session, badge: Badge
) -> None:
    for tenant_id in ("t-aaaaaaaaaa", "t-bbbbbbbbbb"):
        badge(owner_session, tenant_id)
        owner_session.add(Tenant(tenant_id=tenant_id, name="KAB Company"))
        owner_session.flush()
    owner_session.commit()
    with pytest.raises(seed.SeedError):
        seed.seed(owner_session)


def test_task_cannot_name_a_missing_tenant(
    owner_session: Session, badge: Badge
) -> None:
    seed.seed(owner_session)
    # Wearing the missing tenant's badge, the rule lets the row through, so the
    # foreign key is what refuses it.
    badge(owner_session, "t-zzzzzzzzzz")
    owner_session.add(_task("t-zzzzzzzzzz", "TK-0001", None))
    with pytest.raises(IntegrityError):
        owner_session.commit()
    owner_session.rollback()


def test_task_cannot_point_at_another_tenants_purchase(
    owner_session: Session, badge: Badge
) -> None:
    ids = seed.seed(owner_session)
    details: dict[str, Any] = {"item": "test"}
    badge(owner_session, ids["Test Co."])
    owner_session.add(
        Purchase(
            tenant_id=ids["Test Co."],
            purchase_number="CB-2001",
            requester=OTHER_REQUESTER,
            request_details=details,
            stage="ST1",
            status="in_progress",
        )
    )
    owner_session.commit()
    # KAB's badge: the rule passes, so the foreign key to the purchase refuses it.
    badge(owner_session, ids["KAB Company"])
    owner_session.add(_task(ids["KAB Company"], "CB-2001-T01", "CB-2001"))
    with pytest.raises(IntegrityError):
        owner_session.commit()
    owner_session.rollback()


@pytest.mark.parametrize("app_env", sorted(LOCAL_ENVIRONMENTS))
def test_main_seeds_in_each_allowed_environment(
    app_env: str,
    migrated_database_as_owner: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("APP_ENV", app_env)
    seed.main()
    printed = capsys.readouterr().out
    assert "KAB Company: t-" in printed
    assert "Test Co.: t-" in printed


@pytest.mark.parametrize(
    "app_env",
    [
        pytest.param(None, id="missing"),
        pytest.param("live", id="live"),
        pytest.param("lvie", id="typo"),
    ],
)
def test_main_refuses_outside_the_allowed_environments(
    app_env: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if app_env is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", app_env)
    with pytest.raises(seed.SeedError, match="ci, local, test"):
        seed.main()
