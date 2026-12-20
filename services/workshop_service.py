"""Transactional management services for Events and Sessions."""

from __future__ import annotations

from datetime import datetime

from extensions import db
from models import Capacity, Event, Session, User
from realtime import live_broker
from services.audit import record_audit
from services.checkin_service import _SQLITE_WRITE_LOCK, _begin_immediate_if_sqlite


def _parse_iso_datetime(value: str) -> datetime | None:
    """Parse ISO-8601 or HTML datetime-local string into naive UTC datetime."""
    if not value:
        return None
    raw = value.strip().rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=None)
    except ValueError:
        return None


def create_event(
    *,
    actor: User,
    code: str,
    title: str,
    track: str,
    venue: str,
) -> tuple[int, dict]:
    """Create a new workshop Event with audit trail."""
    code_clean = (code or "").strip().upper()
    title_clean = (title or "").strip()
    track_clean = (track or "General").strip()
    venue_clean = (venue or "Main Auditorium").strip()

    if not code_clean or len(code_clean) < 3 or len(code_clean) > 24:
        return 400, {"error": "Event code must be 3-24 characters."}
    if not title_clean or len(title_clean) < 3 or len(title_clean) > 120:
        return 400, {"error": "Event title must be 3-120 characters."}

    with _SQLITE_WRITE_LOCK:
        _begin_immediate_if_sqlite()
        try:
            if Event.query.filter_by(code=code_clean).first():
                return 409, {"error": f"Event code '{code_clean}' already exists."}

            ev = Event(
                code=code_clean,
                title=title_clean,
                track=track_clean[:60],
                venue=venue_clean[:80],
                status="active",
                created_by_id=actor.id,
            )
            db.session.add(ev)
            db.session.flush()
            record_audit(
                action="create_event",
                actor=actor,
                entity_type="event",
                entity_id=ev.code,
                old_state=None,
                new_state=ev.to_dict(),
                result="accepted",
                reason="Created workshop event",
            )
            db.session.commit()
            ev_dict = ev.to_dict()
        except Exception:
            db.session.rollback()
            raise

    live_broker.publish("event_created", {"event": ev_dict})
    return 201, {"event": ev_dict}


def create_session(
    *,
    actor: User,
    event_id: int,
    code: str,
    title: str,
    room: str,
    starts_at_str: str,
    ends_at_str: str,
    max_seats: int,
    status: str = "open",
) -> tuple[int, dict]:
    """Create a Session with normalized 1:1 Capacity record."""
    code_clean = (code or "").strip().upper()
    title_clean = (title or "").strip()
    room_clean = (room or "Lab 101").strip()
    status_clean = (status or "open").strip().lower()

    if not code_clean or len(code_clean) < 3 or len(code_clean) > 24:
        return 400, {"error": "Session code must be 3-24 characters."}
    if not title_clean or len(title_clean) < 3 or len(title_clean) > 120:
        return 400, {"error": "Session title must be 3-120 characters."}
    if status_clean not in ("scheduled", "open", "closed"):
        return 400, {"error": "Session status must be scheduled, open, or closed."}
    if max_seats < 1 or max_seats > 5000:
        return 400, {"error": "Max seats must be between 1 and 5000."}

    starts_at = _parse_iso_datetime(starts_at_str)
    ends_at = _parse_iso_datetime(ends_at_str)
    if starts_at is None or ends_at is None or ends_at <= starts_at:
        return 400, {"error": "Valid start and end timestamps required (end > start)."}

    with _SQLITE_WRITE_LOCK:
        _begin_immediate_if_sqlite()
        try:
            event_obj = db.session.get(Event, event_id)
            if event_obj is None:
                return 404, {"error": "Parent event not found."}
            if Session.query.filter_by(code=code_clean).first():
                return 409, {"error": f"Session code '{code_clean}' already exists."}

            ses = Session(
                event_id=event_obj.id,
                code=code_clean,
                title=title_clean,
                room=room_clean[:60],
                starts_at=starts_at,
                ends_at=ends_at,
                status=status_clean,
            )
            db.session.add(ses)
            db.session.flush()

            cap = Capacity(session_id=ses.id, max_seats=max_seats, checked_in_count=0)
            db.session.add(cap)
            db.session.flush()

            ses_dict = ses.to_dict()
            record_audit(
                action="create_session",
                actor=actor,
                entity_type="session",
                entity_id=ses.code,
                old_state=None,
                new_state=ses_dict,
                result="accepted",
                reason="Created workshop session with seat capacity",
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    live_broker.publish("session_updated", {"session": ses_dict})
    return 201, {"session": ses_dict}


def update_session(
    *,
    actor: User,
    session_id: int,
    status: str | None = None,
    max_seats: int | None = None,
    title: str | None = None,
    room: str | None = None,
) -> tuple[int, dict]:
    """Update a Session's status, seat capacity, title, or room with integrity checks."""
    with _SQLITE_WRITE_LOCK:
        _begin_immediate_if_sqlite()
        try:
            ses = db.session.get(Session, session_id)
            if ses is None:
                return 404, {"error": "Session not found."}

            old_state = ses.to_dict()

            if status is not None:
                status_clean = status.strip().lower()
                if status_clean not in ("scheduled", "open", "closed"):
                    return 400, {"error": "Status must be scheduled, open, or closed."}
                ses.status = status_clean

            if title is not None and title.strip():
                ses.title = title.strip()[:120]

            if room is not None and room.strip():
                ses.room = room.strip()[:60]

            if max_seats is not None:
                if max_seats < ses.capacity.checked_in_count:
                    record_audit(
                        action="update_session",
                        actor=actor,
                        entity_type="session",
                        entity_id=ses.code,
                        old_state=old_state,
                        new_state={"requested_max_seats": max_seats},
                        result="rejected",
                        reason=(
                            f"Cannot reduce max_seats ({max_seats}) below current "
                            f"checked_in_count ({ses.capacity.checked_in_count})"
                        ),
                    )
                    db.session.commit()
                    return 409, {
                        "error": (
                            f"Cannot lower seat capacity to {max_seats}; "
                            f"{ses.capacity.checked_in_count} participants are already checked in."
                        )
                    }
                if max_seats < 1 or max_seats > 5000:
                    return 400, {"error": "Max seats must be between 1 and 5000."}
                ses.capacity.max_seats = max_seats

            db.session.flush()
            new_state = ses.to_dict()
            record_audit(
                action="update_session",
                actor=actor,
                entity_type="session",
                entity_id=ses.code,
                old_state=old_state,
                new_state=new_state,
                result="accepted",
                reason="Updated session settings",
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    live_broker.publish("session_updated", {"session": new_state})
    return 200, {"session": new_state}
