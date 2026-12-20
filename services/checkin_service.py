"""Transactional check-in, token issuance, and capacity enforcement services."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import (
    Capacity,
    Checkin,
    Event,
    IdempotencyRecord,
    ParticipantCode,
    Session,
    User,
    iso_utc,
    utc_now,
)
from realtime import live_broker
from services.audit import record_audit

# Serializes SQLite write transactions across threads inside the Flask process so
# concurrent kiosk submissions never fail spuriously with SQLITE_BUSY on read->write upgrades.
_SQLITE_WRITE_LOCK = threading.Lock()


def _begin_immediate_if_sqlite() -> None:
    """Close any prior read snapshot so the write transaction sees the latest committed state."""
    if db.engine.dialect.name == "sqlite":
        if db.session().in_transaction():
            db.session.commit()


def _compute_request_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def generate_unique_participant_code() -> str:
    """Generate a readable, short-lived check-in code like CHK-7F3K9A."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(10):
        token = "CHK-" + "".join(secrets.choice(alphabet) for _ in range(6))
        if not ParticipantCode.query.filter_by(code=token).first():
            return token
    return "CHK-" + secrets.token_hex(4).upper()


def generate_checkin_ref() -> str:
    """Generate a predictable check-in reference ID."""
    return "CI-" + secrets.token_hex(4).upper()


_STUDENT_ID_RE = re.compile(r"^\d{9}$")


def issue_participant_code(
    *,
    actor: User,
    event_id: int,
    student_ref: str,
    display_alias: str | None = None,
    department: str = "CSE",
    batch: str = "2026",
    ttl_seconds: int = 900,
) -> tuple[int, dict]:
    """Issue a short-lived synthetic participant check-in token with audit trail."""
    student_ref_clean = (student_ref or "").strip()
    alias_clean = (display_alias or f"ID {student_ref_clean}").strip()[:64]
    dept_clean = (department or "CSE").strip().upper()
    batch_clean = (batch or "2026").strip()

    if not _STUDENT_ID_RE.match(student_ref_clean):
        return 400, {"error": "Student ID must be exactly 9 numeric digits."}
    if ttl_seconds < 5 or ttl_seconds > 86400:
        return 400, {"error": "Token TTL must be between 5 and 86400 seconds."}

    with _SQLITE_WRITE_LOCK:
        _begin_immediate_if_sqlite()
        try:
            event_obj = db.session.get(Event, event_id)
            if event_obj is None or event_obj.status != "active":
                record_audit(
                    action="issue_participant_code",
                    actor=actor,
                    entity_type="event",
                    entity_id=str(event_id),
                    old_state=None,
                    new_state={"student_ref": student_ref_clean},
                    result="rejected",
                    reason="Event not found or archived",
                )
                db.session.commit()
                return 404, {"error": "Active event not found."}

            # Participants can only issue codes for their own synthetic_student_id
            if actor.role == "participant" and actor.synthetic_student_id:
                if student_ref_clean != actor.synthetic_student_id.upper():
                    record_audit(
                        action="issue_participant_code",
                        actor=actor,
                        entity_type="participant_code",
                        entity_id=student_ref_clean,
                        old_state=None,
                        new_state={"student_ref": student_ref_clean},
                        result="rejected",
                        reason="Participant attempted to issue code for another student ID",
                    )
                    db.session.commit()
                    return 403, {"error": "Participants can only issue codes for their own ID."}

            now = utc_now()
            expires_at = now + timedelta(seconds=ttl_seconds)

            # Revoke any prior still-active codes for this student on the same event
            prior_codes = ParticipantCode.query.filter_by(
                event_id=event_id, student_ref=student_ref_clean, status="active"
            ).all()
            for prior in prior_codes:
                old_snapshot = {"code": prior.code, "status": prior.status}
                prior.status = "revoked"
                record_audit(
                    action="supersede_participant_code",
                    actor=actor,
                    entity_type="participant_code",
                    entity_id=prior.code,
                    old_state=old_snapshot,
                    new_state={"code": prior.code, "status": "revoked"},
                    result="accepted",
                    reason="Superseded by newly issued token",
                )

            token_code = generate_unique_participant_code()
            pcode = ParticipantCode(
                code=token_code,
                event_id=event_id,
                student_ref=student_ref_clean,
                display_alias=alias_clean,
                department=dept_clean,
                batch=batch_clean,
                status="active",
                issued_at=now,
                expires_at=expires_at,
                issued_by_id=actor.id,
            )
            db.session.add(pcode)
            db.session.flush()

            record_audit(
                action="issue_participant_code",
                actor=actor,
                entity_type="participant_code",
                entity_id=pcode.code,
                old_state=None,
                new_state={
                    "code": pcode.code,
                    "event_code": event_obj.code,
                    "student_ref": pcode.student_ref,
                    "status": "active",
                    "expires_at": iso_utc(pcode.expires_at),
                    "ttl_seconds": ttl_seconds,
                },
                result="accepted",
                reason="Issued short-lived check-in token",
            )
            db.session.commit()
            payload = pcode.to_dict(now=now)
        except Exception:
            db.session.rollback()
            raise

    live_broker.publish("code_issued", {"participant_code": payload})
    return 201, {"participant_code": payload}


def revoke_participant_code(*, actor: User, code_str: str, reason: str = "Revoked by organizer") -> tuple[int, dict]:
    """Revoke an existing participant code immediately."""
    code_clean = code_str.strip().upper()
    with _SQLITE_WRITE_LOCK:
        _begin_immediate_if_sqlite()
        try:
            pcode = ParticipantCode.query.filter_by(code=code_clean).first()
            if pcode is None:
                record_audit(
                    action="revoke_participant_code",
                    actor=actor,
                    entity_type="participant_code",
                    entity_id=code_clean,
                    old_state=None,
                    new_state=None,
                    result="rejected",
                    reason="Participant code not found",
                )
                db.session.commit()
                return 404, {"error": "Participant code not found."}

            old_snapshot = {"code": pcode.code, "status": pcode.status}
            if pcode.status == "revoked":
                return 200, {"participant_code": pcode.to_dict(), "message": "Already revoked."}

            pcode.status = "revoked"
            record_audit(
                action="revoke_participant_code",
                actor=actor,
                entity_type="participant_code",
                entity_id=pcode.code,
                old_state=old_snapshot,
                new_state={"code": pcode.code, "status": "revoked"},
                result="accepted",
                reason=reason,
            )
            db.session.commit()
            payload = pcode.to_dict()
        except Exception:
            db.session.rollback()
            raise

    live_broker.publish("code_revoked", {"participant_code": payload})
    return 200, {"participant_code": payload}


def perform_checkin(
    *,
    actor: User,
    session_identifier: str | int,
    participant_code_str: str,
    idempotency_key: str,
    kiosk_label: str = "Kiosk-Web",
) -> tuple[int, dict]:
    """
    Atomically validate and record a workshop session check-in.

    Protects against:
    - Idempotent network retries (same Idempotency-Key returns stored response)
    - Expired short-lived participant tokens
    - Revoked participant tokens
    - Invalid, scheduled, or closed sessions
    - Duplicate scans / repeat student check-ins (UNIQUE constraints + atomic check)
    - Over-capacity races across concurrent kiosks (atomic conditional UPDATE)
    """
    code_clean = (participant_code_str or "").strip().upper()
    idem_clean = (idempotency_key or "").strip()
    kiosk_clean = (kiosk_label or "Kiosk-Web").strip()[:40]

    if not code_clean:
        return 400, {"error": "Participant code is required.", "reason_code": "missing_code"}
    if not idem_clean or len(idem_clean) < 8 or len(idem_clean) > 64:
        return 400, {
            "error": "Valid Idempotency-Key (8-64 chars) is required for retry safety.",
            "reason_code": "missing_idempotency_key",
        }

    req_hash = _compute_request_hash(
        {"session": str(session_identifier).strip().upper(), "code": code_clean}
    )
    actor_id = actor.id
    actor_username = actor.username
    actor_role = actor.role
    actor_student_id = actor.synthetic_student_id
    actor_tuple = (actor_username, actor_role)

    with _SQLITE_WRITE_LOCK:
        _begin_immediate_if_sqlite()
        try:
            # 1. Idempotency replay check
            existing_idem = IdempotencyRecord.query.filter_by(key=idem_clean).first()
            if existing_idem is not None:
                if existing_idem.request_hash != req_hash or existing_idem.actor_id != actor_id:
                    record_audit(
                        action="checkin_attempt",
                        actor=None,
                        actor_override=actor_tuple,
                        entity_type="idempotency_key",
                        entity_id=idem_clean,
                        old_state=None,
                        new_state={"code": code_clean, "session": str(session_identifier)},
                        result="rejected",
                        reason="Idempotency key conflict with different payload or actor",
                    )
                    db.session.commit()
                    return 409, {
                        "error": "Idempotency key was already used with a different request.",
                        "reason_code": "idempotency_conflict",
                    }
                cached = json.loads(existing_idem.response_json)
                cached["idempotent_replay"] = True
                db.session.commit()
                return existing_idem.status_code, cached

            # 2. Resolve Session by integer ID or string code
            session_obj: Session | None = None
            if isinstance(session_identifier, int) or str(session_identifier).isdigit():
                session_obj = db.session.get(Session, int(session_identifier))
            else:
                session_obj = Session.query.filter_by(
                    code=str(session_identifier).strip().upper()
                ).first()

            if session_obj is None:
                resp = {"error": "Workshop session not found.", "reason_code": "invalid_session"}
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="session",
                    entity_id=str(session_identifier),
                    old_state=None,
                    new_state={"participant_code": code_clean, "kiosk": kiosk_clean},
                    result="rejected",
                    reason="Invalid or unknown session",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=404,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 404, resp

            if session_obj.event.status != "active" or session_obj.status != "open":
                resp = {
                    "error": f"Session {session_obj.code} is '{session_obj.status}' and not open for check-in.",
                    "reason_code": "session_not_open",
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="session",
                    entity_id=session_obj.code,
                    old_state={"status": session_obj.status},
                    new_state={"participant_code": code_clean, "kiosk": kiosk_clean},
                    result="rejected",
                    reason=f"Session status is {session_obj.status}",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=409,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 409, resp

            # 3. Validate ParticipantCode
            pcode = ParticipantCode.query.filter_by(code=code_clean).first()
            if pcode is None:
                resp = {
                    "error": f"Participant code '{code_clean}' does not exist.",
                    "reason_code": "invalid_code",
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="participant_code",
                    entity_id=code_clean,
                    old_state=None,
                    new_state={"session_code": session_obj.code, "kiosk": kiosk_clean},
                    result="rejected",
                    reason="Unknown participant code",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=404,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 404, resp

            if pcode.event_id != session_obj.event_id:
                resp = {
                    "error": f"Code {pcode.code} belongs to event {pcode.event.code}, not {session_obj.event.code}.",
                    "reason_code": "event_mismatch",
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="participant_code",
                    entity_id=pcode.code,
                    old_state={"event_code": pcode.event.code},
                    new_state={"target_session": session_obj.code},
                    result="rejected",
                    reason="Participant code belongs to a different event",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=400,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 400, resp

            # If a participant checks themselves in, ensure they own the code
            if actor_role == "participant" and actor_student_id:
                if pcode.student_ref.upper() != actor_student_id.upper():
                    record_audit(
                        action="checkin_attempt",
                        actor=None,
                        actor_override=actor_tuple,
                        entity_type="participant_code",
                        entity_id=pcode.code,
                        old_state={"student_ref": pcode.student_ref},
                        new_state={"session_code": session_obj.code},
                        result="rejected",
                        reason="Participant attempted check-in with another student's token",
                    )
                    db.session.commit()
                    return 403, {
                        "error": "You may only check in using your own participant code.",
                        "reason_code": "forbidden",
                    }

            if pcode.status == "revoked":
                resp = {
                    "error": f"Code {pcode.code} has been revoked and cannot be used.",
                    "reason_code": "code_revoked",
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="participant_code",
                    entity_id=pcode.code,
                    old_state={"status": "revoked"},
                    new_state={"session_code": session_obj.code, "kiosk": kiosk_clean},
                    result="rejected",
                    reason="Participant code is revoked",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=409,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 409, resp

            now = utc_now()
            if now >= pcode.expires_at:
                expired_ago = max(1, int((now - pcode.expires_at).total_seconds()))
                resp = {
                    "error": f"Code {pcode.code} expired {expired_ago}s ago. Please issue a fresh token.",
                    "reason_code": "code_expired",
                    "expired_seconds_ago": expired_ago,
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="participant_code",
                    entity_id=pcode.code,
                    old_state={
                        "effective_status": "expired",
                        "expires_at": iso_utc(pcode.expires_at),
                    },
                    new_state={"session_code": session_obj.code, "kiosk": kiosk_clean},
                    result="rejected",
                    reason=f"Code expired {expired_ago}s ago",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=409,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 409, resp

            # 4. Duplicate scan / repeat student check-in guard
            duplicate = Checkin.query.filter(
                Checkin.session_id == session_obj.id,
                (
                    (Checkin.participant_code_id == pcode.id)
                    | (Checkin.student_ref == pcode.student_ref)
                ),
            ).first()
            if duplicate is not None:
                resp = {
                    "error": (
                        f"Duplicate scan blocked: {pcode.student_ref} is already checked into "
                        f"{session_obj.code} (ref {duplicate.checkin_ref})."
                    ),
                    "reason_code": "duplicate_checkin",
                    "existing_checkin_ref": duplicate.checkin_ref,
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="checkin",
                    entity_id=duplicate.checkin_ref,
                    old_state={
                        "session_code": session_obj.code,
                        "student_ref": pcode.student_ref,
                        "checked_in": True,
                    },
                    new_state={"kiosk": kiosk_clean, "attempted_code": pcode.code},
                    result="rejected",
                    reason="Prevented repeat count for already checked-in participant",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=409,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 409, resp

            # 5. Atomic seat capacity increment
            cap_before = Capacity.query.filter_by(session_id=session_obj.id).first()
            if cap_before is None:
                db.session.rollback()
                return 500, {"error": "Session capacity record missing."}

            old_count = cap_before.checked_in_count
            max_seats = cap_before.max_seats

            updated = db.session.execute(
                text(
                    "UPDATE capacities "
                    "SET checked_in_count = checked_in_count + 1, updated_at = :now "
                    "WHERE session_id = :sid AND checked_in_count < max_seats"
                ),
                {"now": now, "sid": session_obj.id},
            )
            if updated.rowcount == 0:
                resp = {
                    "error": f"Session {session_obj.code} has reached maximum seat capacity ({max_seats}/{max_seats}).",
                    "reason_code": "capacity_full",
                }
                record_audit(
                    action="checkin_attempt",
                    actor=None,
                    actor_override=actor_tuple,
                    entity_type="session",
                    entity_id=session_obj.code,
                    old_state={"checked_in_count": old_count, "max_seats": max_seats},
                    new_state={"participant_code": pcode.code, "kiosk": kiosk_clean},
                    result="rejected",
                    reason="Session capacity full",
                )
                db.session.add(
                    IdempotencyRecord(
                        key=idem_clean,
                        endpoint="/api/checkins",
                        actor_id=actor_id,
                        request_hash=req_hash,
                        status_code=409,
                        response_json=json.dumps(resp),
                    )
                )
                db.session.commit()
                return 409, resp

            # 6. Persist accepted Checkin + AuditEntry + IdempotencyRecord
            checkin = Checkin(
                checkin_ref=generate_checkin_ref(),
                session_id=session_obj.id,
                participant_code_id=pcode.id,
                student_ref=pcode.student_ref,
                checked_in_by_id=actor_id,
                kiosk_label=kiosk_clean,
                idempotency_key=idem_clean,
                checked_in_at=now,
            )
            db.session.add(checkin)
            db.session.flush()

            record_audit(
                action="checkin_accepted",
                actor=None,
                actor_override=actor_tuple,
                entity_type="checkin",
                entity_id=checkin.checkin_ref,
                old_state={
                    "session_code": session_obj.code,
                    "checked_in_count": old_count,
                    "max_seats": max_seats,
                },
                new_state={
                    "session_code": session_obj.code,
                    "checked_in_count": old_count + 1,
                    "max_seats": max_seats,
                    "student_ref": pcode.student_ref,
                    "participant_code": pcode.code,
                    "kiosk": kiosk_clean,
                },
                result="accepted",
                reason="Valid short-lived code checked in within capacity",
            )

            # Refresh session relationship for accurate serialized counts
            db.session.expire(cap_before)
            db.session.expire(session_obj)
            session_dict = session_obj.to_dict()
            checkin_dict = checkin.to_dict()

            resp = {
                "message": f"Checked in Student ID {pcode.student_ref} to {session_obj.code}.",
                "checkin": checkin_dict,
                "session": session_dict,
                "idempotent_replay": False,
            }
            db.session.add(
                IdempotencyRecord(
                    key=idem_clean,
                    endpoint="/api/checkins",
                    actor_id=actor_id,
                    request_hash=req_hash,
                    status_code=201,
                    response_json=json.dumps(resp),
                )
            )
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return 409, {
                "error": "Concurrent duplicate check-in prevented by database constraint.",
                "reason_code": "duplicate_checkin",
            }
        except Exception:
            db.session.rollback()
            raise

    live_broker.publish(
        "checkin_created",
        {"checkin": checkin_dict, "session": session_dict},
    )
    return 201, resp
