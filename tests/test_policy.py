"""Tests for the permission policy files and their loader (M2-03, L2)."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from procure_pay.policy import (
    POLICY_FOLDER,
    PolicyError,
    UnknownActionError,
    load_policy,
)

type Edit = Callable[[Path], None]


def _replace(file: str, old: str, new: str) -> Edit:
    def edit(folder: Path) -> None:
        path = folder / file
        text = path.read_text()
        assert old in text, old
        path.write_text(text.replace(old, new, 1))

    return edit


def _append(file: str, extra: str) -> Edit:
    def edit(folder: Path) -> None:
        path = folder / file
        path.write_text(path.read_text() + extra)

    return edit


def _write(file: str, text: str) -> Edit:
    def edit(folder: Path) -> None:
        (folder / file).write_text(text)

    return edit


def _remove(file: str) -> Edit:
    def edit(folder: Path) -> None:
        (folder / file).unlink()

    return edit


def test_the_real_policy_loads() -> None:
    policy = load_policy()
    assert len(policy.roles) == 8
    assert set(policy.service_identities) == {
        "email_intake",
        "chaser",
        "renewal_checker",
    }
    assert "set_roles" in policy.roles["tenant_administrator"]
    assert len(policy.defined_actions()) == 26


# Each broken copy must stop the service, naming the file and the entry
# (CF-113 items 158, 165).
BROKEN = [
    pytest.param(
        _write("client_limits.toml", ""),
        r"client_limits\.toml: \[-\] is not a policy",
        id="unknown file",
    ),
    pytest.param(
        _remove("tools.toml"), r"tools\.toml: \[-\] is missing", id="missing file"
    ),
    pytest.param(
        _replace("delegations.toml", '"backup_approver"', '"backup_aproover"'),
        r"delegations\.toml: \[pass_waiting.*names a role not in roles\.toml",
        id="unknown role",
    ),
    pytest.param(
        _replace("service_identities.toml", '"procurement"', '"buyer"'),
        r"service_identities\.toml: \[email_intake\] names a role not in roles",
        id="unknown responsible role",
    ),
    pytest.param(
        _replace("delegations.toml", "max_days = 30", "max_days = 31"),
        r"max_days must be 1 to 30",
        id="over 30 days",
    ),
    pytest.param(
        _replace("delegations.toml", "max_days = 30", "max_days = true"),
        r"max_days must be a whole number",
        id="days not a number",
    ),
    pytest.param(
        _replace("roles.toml", '    "cancel",\n', '    "cancel",\n    "cancel",\n'),
        r"roles\.toml: \[requester\] repeats an action",
        id="repeated action",
    ),
    pytest.param(
        _append("roles.toml", "\n[requester]\nactions = []\n"),
        r"roles\.toml: \[-\] is not valid TOML",
        id="repeated role",
    ),
    pytest.param(
        _replace("roles.toml", '"set_roles"', '"Set-Roles"'),
        r"action 'Set-Roles' is not lower case",
        id="bad action id",
    ),
    pytest.param(
        _append("roles.toml", "\n[Finance-Lead]\nactions = []\n"),
        r"roles\.toml: \[Finance-Lead\] is not lower case",
        id="bad role id",
    ),
    pytest.param(
        _replace("service_identities.toml", "[chaser]\n", '[chaser]\nowner = "x"\n'),
        r"\[chaser\] has unknown fields: owner",
        id="unknown field",
    ),
    pytest.param(
        _replace("delegations.toml", "max_days = 30\n", ""),
        r"is missing fields: max_days",
        id="missing field",
    ),
    pytest.param(
        _write("agent_roles.toml", '[security_review]\nrole = "security_reviewer"\n'),
        r"agent_roles\.toml: \[security_review\] this section takes no entries",
        id="entry in an empty section",
    ),
    pytest.param(
        _replace("roles.toml", '["all_purchases"]', '["all_invoices"]'),
        r"roles\.toml: \[procurement\] sees 'all_invoices', which has no filter",
        id="sees value with no filter",
    ),
    pytest.param(
        _replace(
            "roles.toml", '["all_purchases"]', '["all_purchases", "all_purchases"]'
        ),
        r"roles\.toml: \[procurement\] repeats a sees value",
        id="repeated sees value",
    ),
    pytest.param(
        _replace("roles.toml", '["all_purchases"]', '"all_purchases"'),
        r"roles\.toml: \[procurement\] sees must be a list of text",
        id="sees not a list",
    ),
    pytest.param(
        _replace("roles.toml", 'sees = ["all_purchases"]\n', ""),
        r"roles\.toml: \[procurement\] is missing fields: sees",
        id="missing sees",
    ),
]


@pytest.mark.parametrize(("edit", "message"), BROKEN)
def test_a_broken_policy_stops_the_service(
    tmp_path: Path, edit: Edit, message: str
) -> None:
    for path in POLICY_FOLDER.glob("*.toml"):
        shutil.copy(path, tmp_path)
    edit(tmp_path)
    with pytest.raises(PolicyError, match=message):
        load_policy(tmp_path)


def test_allows_answers_from_the_roles() -> None:
    policy = load_policy()
    assert policy.allows(["tenant_administrator"], "set_roles")
    assert not policy.allows(["requester"], "set_roles")
    # A role no longer in roles.toml grants nothing (item 158).
    assert not policy.allows(["gone_role"], "set_roles")


def test_scopes_of_joins_what_the_roles_may_see() -> None:
    # 5.4's "Can see", as item 173 writes it; a role no longer in roles.toml
    # sees nothing (item 158).
    policy = load_policy()
    assert policy.scopes_of(["requester"]) == {"their_own_requests"}
    assert policy.scopes_of(["requester", "procurement"]) == {
        "their_own_requests",
        "all_purchases",
    }
    assert policy.scopes_of(["manager"]) == {"their_teams_requests"}
    assert policy.scopes_of(["tenant_administrator", "gone_role"]) == frozenset()


def test_an_undefined_action_is_a_programming_error() -> None:
    # Bad code crashes; it never gets a quiet "no" (item 165).
    with pytest.raises(UnknownActionError):
        load_policy().allows(["tenant_administrator"], "set_rolez")
