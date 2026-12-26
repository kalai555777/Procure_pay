"""Role assignments: who holds which Clearbuy role (L1 calling L2, Clearbuy 9.9).

POST and DELETE /v1/role-assignments, for the tenant administrator only
(CF-113 items 149, 163, 166 to 171). Every route runs in one order: 401
(token), 422 (shape, checked by FastAPI), 403 (L2's permission check, called
on the route's first line, item 172), then the work. The work goes through
L2's own pool as clearbuy_settings (item 115): the row and its record are
saved in one transaction (item 154).
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from procure_pay import db, tracing
from procure_pay.errors import ClearbuyError
from procure_pay.identity.check import IdentityContext, current_identity
from procure_pay.identity.permissions import ensure_allowed, get_settings_factory
from procure_pay.models import RoleAssignment
from procure_pay.policy import Policy

ACTION = "set_roles"
ADMINISTRATOR = "tenant_administrator"
RECORD_PART = "L2"
RECORD_ASSIGNED = "role_assigned"
RECORD_REMOVED = "role_removed"
RECORD_OUTCOME = "ok"

router = APIRouter(prefix="/v1", dependencies=[Depends(current_identity)])

Identity = Annotated[IdentityContext, Depends(current_identity)]
SettingsFactory = Annotated[sessionmaker[Session], Depends(get_settings_factory)]
# The same limits as the table's columns, for the body and the path (item 170).
IdentityInPath = Annotated[str, Path(min_length=1, max_length=64)]
RoleInPath = Annotated[str, Path(min_length=1, max_length=32)]


class AssignRole(BaseModel):
    """What the administrator sends: whose role, and which one."""

    model_config = ConfigDict(extra="forbid")
    identity_id: str = Field(min_length=1, max_length=64)
    role: str = Field(min_length=1, max_length=32)


class RoleAssignmentReply(BaseModel):
    """One role assignment, as saved."""

    tenant_id: str
    identity_id: str
    role: str
    assigned_by: str
    assigned_at: datetime


def _known_role(policy: Policy, role: str) -> None:
    # After the permission check: it depends on the policy, not the shape (172).
    if role not in policy.roles:
        raise ClearbuyError("unknown_role", "That role is not in the policy.", 422)


def _record(session: Session, operation: str, identity: IdentityContext) -> None:
    # As purchases.py's record: same transaction, records.write_event only,
    # the tenant from the badge (items 154, 169).
    step_id, parent_step_id = tracing.current_step_ids()
    session.execute(
        text(
            "SELECT records.write_event(:part, :operation, :outcome, :trace_id,"
            " :task_id, :step_id, :parent_step_id, :identity_id)"
        ),
        {
            "part": RECORD_PART,
            "operation": operation,
            "outcome": RECORD_OUTCOME,
            "trace_id": tracing.format_trace_id(tracing.current_trace_id()),
            "task_id": None,
            "step_id": step_id,
            "parent_step_id": parent_step_id,
            "identity_id": identity.identity_id,
        },
    )


@router.post("/role-assignments", status_code=201)
def assign_role(
    body: AssignRole,
    request: Request,
    response: Response,
    identity: Identity,
    factory: SettingsFactory,
) -> RoleAssignmentReply:
    """Give a person a role; a role already held changes nothing (item 149)."""
    ensure_allowed(factory, request.app.state.policy, identity, ACTION)
    _known_role(request.app.state.policy, body.role)
    with factory() as session:
        db.set_tenant(session, identity.tenant_id)
        # Two requests at once: one inserts, the other finds it held (item 168).
        added = session.execute(
            insert(RoleAssignment)
            .values(
                tenant_id=identity.tenant_id,
                identity_id=body.identity_id,
                role=body.role,
                assigned_by=identity.identity_id,
            )
            .on_conflict_do_nothing()
            .returning(RoleAssignment.assigned_at)
        ).scalar_one_or_none()
        if added is not None:
            _record(session, RECORD_ASSIGNED, identity)
        else:
            response.status_code = 200
        row = session.scalars(
            select(RoleAssignment).where(
                RoleAssignment.tenant_id == identity.tenant_id,
                RoleAssignment.identity_id == body.identity_id,
                RoleAssignment.role == body.role,
            )
        ).one()
        session.commit()
    return RoleAssignmentReply.model_validate(row, from_attributes=True)


@router.delete("/role-assignments/{identity_id}/{role}", status_code=204)
def remove_role(
    identity_id: IdentityInPath,
    role: RoleInPath,
    request: Request,
    identity: Identity,
    factory: SettingsFactory,
) -> Response:
    """Take a role from a person, keeping at least one administrator (item 171)."""
    ensure_allowed(factory, request.app.state.policy, identity, ACTION)
    _known_role(request.app.state.policy, role)
    with factory() as session:
        db.set_tenant(session, identity.tenant_id)
        if role == ADMINISTRATOR:
            # Locked, so two administrators removing each other at once can't
            # leave none: the second waits, then counts again (item 171).
            administrators = session.scalars(
                select(RoleAssignment.identity_id)
                .where(
                    RoleAssignment.tenant_id == identity.tenant_id,
                    RoleAssignment.role == ADMINISTRATOR,
                )
                .with_for_update()
            ).all()
            if administrators == [identity_id]:
                raise ClearbuyError(
                    "last_administrator",
                    "A tenant must keep at least one tenant administrator.",
                    409,
                )
        removed = session.execute(
            delete(RoleAssignment)
            .where(
                RoleAssignment.tenant_id == identity.tenant_id,
                RoleAssignment.identity_id == identity_id,
                RoleAssignment.role == role,
            )
            .returning(RoleAssignment.role)
        ).scalar_one_or_none()
        if removed is None:
            raise ClearbuyError(
                "role_assignment_not_found", "That person does not hold that role.", 404
            )
        _record(session, RECORD_REMOVED, identity)
        session.commit()
    return Response(status_code=204)
