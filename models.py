"""Normalized database schema for EventSync - Live Workshop Check-In."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Index, UniqueConstraint, event
from sqlalchemy.engine import Engine

from extensions import db


def utc_now() -> datetime:
    """Return naive UTC datetime for consistent SQLite storage and comparisons."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(dt: datetime | None) -> str | None:
    """Format a naive UTC datetime as an ISO-8601 UTC string."""
    if dt is None:
        return None
    return dt.isoformat(timespec="seconds") + "Z"


@event.listens_for(Engine, "connect")
def _configure_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    """Enforce foreign keys and WAL concurrency on SQLite connections."""
    module_name = type(dbapi_connection).__module__
    if "sqlite3" in module_name:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
        except Exception:
            # :memory: databases do not support WAL, which is expected in unit tests.
            pass
        cursor.close()


class User(db.Model):
    """Authenticated user account with strict role-based access control."""

    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(40), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, index=True)
    display_name = db.Column(db.String(80), nullable=False)
    synthetic_student_id = db.Column(db.String(32), unique=True, nullable=True)
    department = db.Column(db.String(40), nullable=True)
    batch = db.Column(db.String(20), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    __table_args__ = (
        CheckConstraint(
            "role IN ('participant', 'volunteer', 'organizer')",
            name="ck_users_role",
        ),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "display_name": self.display_name,
            "synthetic_student_id": self.synthetic_student_id,
            "department": self.department,
            "batch": self.batch,
            "is_active": self.is_active,
        }


class Event(db.Model):
    """Top-level workshop event."""

    __tablename__ = "events"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(24), unique=True, nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False)
    track = db.Column(db.String(60), nullable=False, default="General")
    venue = db.Column(db.String(80), nullable=False, default="Main Auditorium")
    status = db.Column(db.String(20), nullable=False, default="active")
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    sessions = db.relationship(
        "Session", back_populates="event", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived')", name="ck_events_status"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "code": self.code,
            "title": self.title,
            "track": self.track,
            "venue": self.venue,
            "status": self.status,
            "created_at": iso_utc(self.created_at),
        }


class Session(db.Model):
    """Workshop session belonging to an Event."""

    __tablename__ = "sessions"

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(
        db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code = db.Column(db.String(24), unique=True, nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False)
    room = db.Column(db.String(60), nullable=False, default="Lab 101")
    starts_at = db.Column(db.DateTime, nullable=False)
    ends_at = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="open")
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    event = db.relationship("Event", back_populates="sessions")
    capacity = db.relationship(
        "Capacity",
        back_populates="session",
        uselist=False,
        cascade="all, delete-orphan",
        lazy="joined",
    )
    checkins = db.relationship("Checkin", back_populates="session", lazy="select")

    __table_args__ = (
        CheckConstraint("status IN ('scheduled', 'open', 'closed')", name="ck_sessions_status"),
        CheckConstraint("ends_at > starts_at", name="ck_sessions_time_range"),
    )

    def to_dict(self) -> dict:
        max_seats = self.capacity.max_seats if self.capacity else 0
        checked_in_count = self.capacity.checked_in_count if self.capacity else 0
        remaining = max(0, max_seats - checked_in_count)
        occupancy_pct = round((checked_in_count / max_seats) * 100, 1) if max_seats > 0 else 0.0
        return {
            "id": self.id,
            "event_id": self.event_id,
            "event_code": self.event.code if self.event else None,
            "event_title": self.event.title if self.event else None,
            "code": self.code,
            "title": self.title,
            "room": self.room,
            "starts_at": iso_utc(self.starts_at),
            "ends_at": iso_utc(self.ends_at),
            "status": self.status,
            "max_seats": max_seats,
            "checked_in_count": checked_in_count,
            "remaining_seats": remaining,
            "is_full": checked_in_count >= max_seats and max_seats > 0,
            "occupancy_pct": occupancy_pct,
            "updated_at": iso_utc(self.updated_at),
        }


class Capacity(db.Model):
    """Normalized 1:1 seat capacity tracker per session for atomic seat enforcement."""

    __tablename__ = "capacities"

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(
        db.Integer, db.ForeignKey("sessions.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    max_seats = db.Column(db.Integer, nullable=False)
    checked_in_count = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    session = db.relationship("Session", back_populates="capacity")

    __table_args__ = (
        CheckConstraint("max_seats >= 1", name="ck_capacities_max_seats_positive"),
        CheckConstraint("checked_in_count >= 0", name="ck_capacities_count_nonneg"),
        CheckConstraint(
            "checked_in_count <= max_seats", name="ck_capacities_not_exceeding_max"
        ),
    )


class ParticipantCode(db.Model):
    """Short-lived synthetic participant check-in token."""

    __tablename__ = "participant_codes"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), unique=True, nullable=False, index=True)
    event_id = db.Column(
        db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True
    )
    student_ref = db.Column(db.String(32), nullable=False, index=True)
    display_alias = db.Column(db.String(64), nullable=False)
    department = db.Column(db.String(40), nullable=False, default="CSE")
    batch = db.Column(db.String(20), nullable=False, default="2026")
    status = db.Column(db.String(20), nullable=False, default="active")
    issued_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    issued_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    event = db.relationship("Event")

    __table_args__ = (
        CheckConstraint("status IN ('active', 'revoked')", name="ck_participant_codes_status"),
    )

    def effective_status(self, now: datetime | None = None) -> str:
        """Compute live token state including TTL expiry."""
        now = now or utc_now()
        if self.status == "revoked":
            return "revoked"
        if now >= self.expires_at:
            return "expired"
        return "active"

    def to_dict(self, now: datetime | None = None) -> dict:
        now = now or utc_now()
        eff = self.effective_status(now)
        seconds_left = max(0, int((self.expires_at - now).total_seconds()))
        return {
            "id": self.id,
            "code": self.code,
            "event_id": self.event_id,
            "event_code": self.event.code if self.event else None,
            "student_ref": self.student_ref,
            "display_alias": self.display_alias,
            "department": self.department,
            "batch": self.batch,
            "status": self.status,
            "effective_status": eff,
            "issued_at": iso_utc(self.issued_at),
            "expires_at": iso_utc(self.expires_at),
            "seconds_remaining": seconds_left,
        }


class Checkin(db.Model):
    """Accepted check-in record reconciling attendance counts without duplicates."""

    __tablename__ = "checkins"

    id = db.Column(db.Integer, primary_key=True)
    checkin_ref = db.Column(db.String(32), unique=True, nullable=False, index=True)
    session_id = db.Column(
        db.Integer, db.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    participant_code_id = db.Column(
        db.Integer,
        db.ForeignKey("participant_codes.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    student_ref = db.Column(db.String(32), nullable=False, index=True)
    checked_in_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    kiosk_label = db.Column(db.String(40), nullable=False, default="Kiosk-Web")
    idempotency_key = db.Column(db.String(64), unique=True, nullable=False, index=True)
    checked_in_at = db.Column(db.DateTime, nullable=False, default=utc_now, index=True)

    session = db.relationship("Session", back_populates="checkins")
    participant_code = db.relationship("ParticipantCode")
    checked_in_by = db.relationship("User")

    __table_args__ = (
        UniqueConstraint(
            "session_id", "participant_code_id", name="uq_checkin_session_code"
        ),
        UniqueConstraint(
            "session_id", "student_ref", name="uq_checkin_session_student"
        ),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "checkin_ref": self.checkin_ref,
            "session_id": self.session_id,
            "session_code": self.session.code if self.session else None,
            "session_title": self.session.title if self.session else None,
            "participant_code": self.participant_code.code if self.participant_code else None,
            "student_ref": self.student_ref,
            "display_alias": (
                self.participant_code.display_alias if self.participant_code else None
            ),
            "checked_in_by": (
                self.checked_in_by.username if self.checked_in_by else None
            ),
            "kiosk_label": self.kiosk_label,
            "checked_in_at": iso_utc(self.checked_in_at),
        }


class IdempotencyRecord(db.Model):
    """Stores idempotent request outcomes to make retries safe across network drops."""

    __tablename__ = "idempotency_records"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(64), unique=True, nullable=False, index=True)
    endpoint = db.Column(db.String(80), nullable=False)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    request_hash = db.Column(db.String(64), nullable=False)
    status_code = db.Column(db.Integer, nullable=False)
    response_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)


class AuditEntry(db.Model):
    """Immutable audit log capturing accepted and rejected actions with state transitions."""

    __tablename__ = "audit_entries"

    id = db.Column(db.Integer, primary_key=True)
    occurred_at = db.Column(db.DateTime, nullable=False, default=utc_now, index=True)
    action = db.Column(db.String(60), nullable=False, index=True)
    actor_username = db.Column(db.String(40), nullable=False, index=True)
    actor_role = db.Column(db.String(20), nullable=False, index=True)
    entity_type = db.Column(db.String(40), nullable=False, index=True)
    entity_id = db.Column(db.String(64), nullable=False, index=True)
    old_state = db.Column(db.Text, nullable=True)
    new_state = db.Column(db.Text, nullable=True)
    result = db.Column(db.String(20), nullable=False, index=True)
    reason = db.Column(db.String(255), nullable=True)

    __table_args__ = (
        CheckConstraint("result IN ('accepted', 'rejected')", name="ck_audit_result"),
        Index("ix_audit_entity", "entity_type", "entity_id"),
    )

    def to_dict(self) -> dict:
        def _parse_json(raw: str | None):
            if not raw:
                return None
            try:
                return json.loads(raw)
            except Exception:
                return raw

        return {
            "id": self.id,
            "occurred_at": iso_utc(self.occurred_at),
            "action": self.action,
            "actor_username": self.actor_username,
            "actor_role": self.actor_role,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "old_state": _parse_json(self.old_state),
            "new_state": _parse_json(self.new_state),
            "result": self.result,
            "reason": self.reason,
        }


class PasswordResetToken(db.Model):
    """Single-use, short-lived password reset tokens stored as SHA-256 hashes."""

    __tablename__ = "password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    user = db.relationship("User")
