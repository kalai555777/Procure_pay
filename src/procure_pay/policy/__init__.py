"""The permission policy: files in Git, read by plain Python (L2, Clearbuy 9.9).

The seven TOML files beside this module are the rulebook (CF-113 items 145,
155). ``load_policy()`` reads and checks them when a service starts: anything
wrong stops the service, with the file and the entry named (items 158, 165).
Every role reference is checked against roles.toml, never against a list in
code: roles.toml is the one list of roles (item 148).
"""

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

POLICY_FOLDER = Path(__file__).parent
# The fields each section's entries may hold (items 155, 165); the four empty
# sections take no entries until their issues define their fields (item 146).
SECTION_FIELDS: dict[str, frozenset[str]] = {
    "roles": frozenset({"actions", "sees"}),
    "service_identities": frozenset({"responsible_role", "actions"}),
    "delegations": frozenset({"from_role", "to_role", "max_days"}),
    "task_types": frozenset(),
    "tools": frozenset(),
    "collections": frozenset(),
    "agent_roles": frozenset(),
}
# What a role may see, from 5.4's "Can see" (CF-113 item 173). The list is
# fixed in code because each value needs its own query filter: a value with
# no filter would grant nothing, silently. Others join when their things exist.
THEIR_OWN_REQUESTS = "their_own_requests"
THEIR_TEAMS_REQUESTS = "their_teams_requests"
ALL_PURCHASES = "all_purchases"
SEEING_SCOPES = frozenset({THEIR_OWN_REQUESTS, THEIR_TEAMS_REQUESTS, ALL_PURCHASES})
# A standing delegation lasts at most 30 days (AD-077); kept in code (item 158).
MAX_DELEGATION_DAYS = 30
_ID = re.compile(r"[a-z][a-z0-9_]*")


class PolicyError(Exception):
    """The policy files are not valid: the service must not start."""


class UnknownActionError(Exception):
    """Code asked about an action the policy never defines: a bug, not a no."""


@dataclass(frozen=True)
class ServiceIdentity:
    """One of a tenant's service identities (9.10): its job's actions."""

    responsible_role: str
    actions: frozenset[str]


@dataclass(frozen=True)
class Delegation:
    """A standing delegation's job (9.10): from one role to another."""

    from_role: str
    to_role: str
    max_days: int


@dataclass(frozen=True)
class Policy:
    """The checked rulebook, kept in memory for the life of the service."""

    roles: Mapping[str, frozenset[str]]
    sees: Mapping[str, frozenset[str]]
    service_identities: Mapping[str, ServiceIdentity]
    delegations: Mapping[str, Delegation]

    def defined_actions(self) -> frozenset[str]:
        """Every action named anywhere in roles.toml or service_identities.toml."""
        actions = set().union(*self.roles.values())
        for identity in self.service_identities.values():
            actions |= identity.actions
        return frozenset(actions)

    def allows(self, roles: Iterable[str], action: str) -> bool:
        """Whether any of these roles may do the action.

        A role no longer in roles.toml grants nothing (item 158). An action
        the policy never defines raises UnknownActionError (item 165).
        """
        if action not in self.defined_actions():
            raise UnknownActionError(action)
        return any(action in self.roles.get(role, frozenset()) for role in roles)

    def scopes_of(self, roles: Iterable[str]) -> frozenset[str]:
        """Everything these roles may see, joined (item 176).

        A role no longer in roles.toml sees nothing (item 158).
        """
        return frozenset().union(*(self.sees.get(role, frozenset()) for role in roles))


def _fail(file: str, entry: str, problem: str) -> PolicyError:
    return PolicyError(f"{file}: [{entry}] {problem}")


def _read(folder: Path) -> dict[str, dict[str, Any]]:
    found = {path.stem for path in folder.glob("*.toml")}
    if extra := sorted(found - SECTION_FIELDS.keys()):
        raise _fail(f"{extra[0]}.toml", "-", "is not a policy file")
    if missing := sorted(SECTION_FIELDS.keys() - found):
        raise _fail(f"{missing[0]}.toml", "-", "is missing")
    sections: dict[str, dict[str, Any]] = {}
    for stem in SECTION_FIELDS:
        try:
            # TOML itself refuses a repeated entry or key.
            sections[stem] = tomllib.loads((folder / f"{stem}.toml").read_text())
        except tomllib.TOMLDecodeError as error:
            raise _fail(f"{stem}.toml", "-", f"is not valid TOML: {error}") from None
    return sections


def _check_fields(stem: str, name: str, entry: Any) -> None:
    file = f"{stem}.toml"
    if _ID.fullmatch(name) is None:
        raise _fail(file, name, "is not lower case with underscores")
    if not isinstance(entry, dict):
        raise _fail(file, name, "is not a table")
    allowed = SECTION_FIELDS[stem]
    if not allowed:
        raise _fail(file, name, "this section takes no entries yet")
    if unknown := sorted(entry.keys() - allowed):
        raise _fail(file, name, f"has unknown fields: {', '.join(unknown)}")
    if missing := sorted(allowed - entry.keys()):
        raise _fail(file, name, f"is missing fields: {', '.join(missing)}")


def _actions(file: str, name: str, value: Any) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise _fail(file, name, "actions must be a list of text")
    for action in value:
        if _ID.fullmatch(action) is None:
            raise _fail(
                file, name, f"action {action!r} is not lower case with underscores"
            )
    if len(set(value)) != len(value):
        raise _fail(file, name, "repeats an action")
    return frozenset(value)


def _sees(name: str, value: Any) -> frozenset[str]:
    file = "roles.toml"
    if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
        raise _fail(file, name, "sees must be a list of text")
    for scope in value:
        if scope not in SEEING_SCOPES:
            raise _fail(file, name, f"sees {scope!r}, which has no filter in code")
    if len(set(value)) != len(value):
        raise _fail(file, name, "repeats a sees value")
    return frozenset(value)


def _role(file: str, name: str, value: Any, roles: Mapping[str, Any]) -> str:
    # Checked against roles.toml itself, never a list in code (item 158).
    if not isinstance(value, str) or value not in roles:
        raise _fail(file, name, f"names a role not in roles.toml: {value!r}")
    return value


def _days(file: str, name: str, value: Any) -> int:
    # bool is a kind of int in Python, so it is refused by name.
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(file, name, "max_days must be a whole number")
    if not 1 <= value <= MAX_DELEGATION_DAYS:
        raise _fail(file, name, f"max_days must be 1 to {MAX_DELEGATION_DAYS}")
    return value


def load_policy(folder: Path = POLICY_FOLDER) -> Policy:
    """Read and check the policy files; raise PolicyError on anything wrong."""
    sections = _read(folder)
    for stem, entries in sections.items():
        for name, entry in entries.items():
            _check_fields(stem, name, entry)
    roles = {
        name: _actions("roles.toml", name, entry["actions"])
        for name, entry in sections["roles"].items()
    }
    sees = {
        name: _sees(name, entry["sees"]) for name, entry in sections["roles"].items()
    }
    file = "service_identities.toml"
    identities = {
        name: ServiceIdentity(
            responsible_role=_role(file, name, entry["responsible_role"], roles),
            actions=_actions(file, name, entry["actions"]),
        )
        for name, entry in sections["service_identities"].items()
    }
    file = "delegations.toml"
    delegations = {
        name: Delegation(
            from_role=_role(file, name, entry["from_role"], roles),
            to_role=_role(file, name, entry["to_role"], roles),
            max_days=_days(file, name, entry["max_days"]),
        )
        for name, entry in sections["delegations"].items()
    }
    return Policy(
        roles=roles,
        sees=sees,
        service_identities=identities,
        delegations=delegations,
    )
