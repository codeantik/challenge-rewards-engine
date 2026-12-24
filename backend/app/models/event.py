from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Event(Base):
    """The single row shape every event producer writes through.

    `event_id` is the client-generated idempotency key and doubles as the
    primary key — a unique constraint on it is invariant #4 (place #1) from
    CLAUDE.md, so it's enforced here rather than bolted on in Phase 3.
    """

    __tablename__ = "events"
    # The evaluator's one hot query: this user's events of a type, by time.
    __table_args__ = (
        Index("ix_events_user_type_created", "user_id", "event_type", "created_at"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
