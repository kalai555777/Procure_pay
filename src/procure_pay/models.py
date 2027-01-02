"""Clearbuy's tables, described as classes (the blueprint)."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

TENANT_FK = "settings.tenants.tenant_id"


class Base(DeclarativeBase):
    """The parent of every table class; holds the list of tables."""


class Tenant(Base):
    """A buying company that uses Clearbuy."""

    __tablename__ = "tenants"
    __table_args__ = {"schema": "settings"}

    tenant_id: Mapped[str] = mapped_column(String(12), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PurchaseCounter(Base):
    """A tenant's next purchase number."""

    __tablename__ = "purchase_counters"
    __table_args__ = {"schema": "tasks"}

    tenant_id: Mapped[str] = mapped_column(
        String(12), ForeignKey(TENANT_FK, ondelete="RESTRICT"), primary_key=True
    )
    next_number: Mapped[int] = mapped_column(Integer)


class Purchase(Base):
    """One purchase request, such as CB-3105."""

    __tablename__ = "purchases"
    __table_args__ = {"schema": "tasks"}

    tenant_id: Mapped[str] = mapped_column(
        String(12), ForeignKey(TENANT_FK, ondelete="RESTRICT"), primary_key=True
    )
    purchase_number: Mapped[str] = mapped_column(String(20), primary_key=True)
    requester: Mapped[str] = mapped_column(String(64))
    request_details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    stage: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Task(Base):
    """One task, such as CB-3105-T01."""

    __tablename__ = "tasks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "purchase_number"],
            ["tasks.purchases.tenant_id", "tasks.purchases.purchase_number"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "tenant_id",
            "requester",
            "idempotency_key",
            name="uq_tasks_tenant_requester_key",
        ),
        {"schema": "tasks"},
    )

    tenant_id: Mapped[str] = mapped_column(
        String(12), ForeignKey(TENANT_FK, ondelete="RESTRICT"), primary_key=True
    )
    task_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    purchase_number: Mapped[str | None] = mapped_column(String(20))
    requester: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    trace_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __mapper_args__ = {"version_id_col": version}


class Claim(Base):
    """A worker's time-limited hold on one task, such as CB-3105-T01."""

    __tablename__ = "claims"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["tasks.tasks.tenant_id", "tasks.tasks.task_id"],
            ondelete="RESTRICT",
        ),
        {"schema": "tasks"},
    )

    tenant_id: Mapped[str] = mapped_column(
        String(12), ForeignKey(TENANT_FK, ondelete="RESTRICT"), primary_key=True
    )
    task_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(128))
    claimed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Event(Base):
    """One record (P3), such as "purchase submitted" for CB-3105-T01.

    Only the parent table is described here. Job 8 (the records schema and
    table) makes its monthly partitions, their locks, and records.write_event,
    the only way in. No foreign key to settings.tenants, on purpose: records
    outlive what they describe.
    """

    __tablename__ = "events"
    __table_args__ = {
        "schema": "records",
        "postgresql_partition_by": "RANGE (recorded_at)",
    }

    record_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=func.gen_random_uuid()
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, server_default=func.now()
    )
    tenant_id: Mapped[str] = mapped_column(String(12))
    trace_id: Mapped[str] = mapped_column(String(32))
    # Built by PostgreSQL from trace_id, so the two can never disagree.
    request_id: Mapped[str | None] = mapped_column(
        String(20), Computed("'req-' || left(trace_id, 16)", persisted=True)
    )
    task_id: Mapped[str | None] = mapped_column(String(24))
    step_id: Mapped[str] = mapped_column(String(16))
    parent_step_id: Mapped[str | None] = mapped_column(String(16))
    identity_id: Mapped[str | None] = mapped_column(String(64))
    part: Mapped[str] = mapped_column(String(8))
    operation: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))


class RoleAssignment(Base):
    """One person's Clearbuy role at one tenant (L2, items 148 and 158)."""

    __tablename__ = "role_assignments"
    __table_args__ = {"schema": "settings"}

    tenant_id: Mapped[str] = mapped_column(
        String(12), ForeignKey(TENANT_FK, ondelete="RESTRICT"), primary_key=True
    )
    identity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # A role ID from roles.toml; no database check, so the file stays the list.
    role: Mapped[str] = mapped_column(String(32), primary_key=True)
    assigned_by: Mapped[str] = mapped_column(String(64))
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ReplyChunk(Base):
    """One numbered chunk of a task's reply, such as CB-3105-T01's first.

    Written only through replies.py (L4), after P1's check point; read by the
    stream in streams.py (L1). Numbered per task from 1, never restarting
    (items 188, 192).
    """

    __tablename__ = "reply_chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["tasks.tasks.tenant_id", "tasks.tasks.task_id"],
            ondelete="RESTRICT",
        ),
        {"schema": "tasks"},
    )

    tenant_id: Mapped[str] = mapped_column(
        String(12), ForeignKey(TENANT_FK, ondelete="RESTRICT"), primary_key=True
    )
    task_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    is_last: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
