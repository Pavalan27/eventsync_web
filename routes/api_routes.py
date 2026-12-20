"""JSON REST API and Server-Sent Events (SSE) endpoints."""

from __future__ import annotations

import json
import queue

from flask import Blueprint, Response, current_app, jsonify, request, stream_with_context, url_for
from sqlalchemy import or_

from extensions import db
from models import AuditEntry, Checkin, Event, ParticipantCode, Session, User, iso_utc, utc_now
from realtime import live_broker
from routes.auth_routes import create_password_reset_token
from routes.main_routes import build_filtered_summary
from services.audit import record_audit
from services.auth import current_user, login_required, role_required
from services.checkin_service import (
    issue_participant_code,
    perform_checkin,
    revoke_participant_code,
)
from services.workshop_service import create_event, create_session, update_session

api_bp = Blueprint("api", __name__, url_prefix="/api")


@api_bp.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "ok",
            "server_time": iso_utc(utc_now()),
            "sse_subscribers": live_broker.subscriber_count,
        }
    )


@api_bp.route("/stream", methods=["GET"])
@login_required
def sse_stream():
    """Server-Sent Events stream pushing live check-in, capacity, and session updates."""
    heartbeat_sec = current_app.config.get("SSE_HEARTBEAT_SECONDS", 10)
    once = request.args.get("once") == "1"

    @stream_with_context
    def event_generator():
        q = live_broker.subscribe()
        try:
            hello = {
                "seq": live_broker.sequence,
                "server_time": iso_utc(utc_now()),
                "subscribers": live_broker.subscriber_count,
            }
            yield f"event: connected\ndata: {json.dumps(hello)}\n\n"
            if once:
                return
            while True:
                try:
                    frame = q.get(timeout=heartbeat_sec)
                    yield frame
                except queue.Empty:
                    hb = {
                        "seq": live_broker.sequence,
                        "server_time": iso_utc(utc_now()),
                    }
                    yield f"event: heartbeat\ndata: {json.dumps(hb)}\n\n"
        finally:
            live_broker.unsubscribe(q)

    return Response(
        event_generator(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@api_bp.route("/summary", methods=["GET"])
@login_required
def get_summary():
    event_id = request.args.get("event_id", type=int)
    status = (request.args.get("status") or "").strip().lower()
    q = (request.args.get("q") or "").strip()
    return jsonify(build_filtered_summary(event_id=event_id, status=status, query_str=q))


@api_bp.route("/events", methods=["GET", "POST"])
@login_required
def handle_events():
    if request.method == "GET":
        events = Event.query.order_by(Event.id.asc()).all()
        return jsonify({"events": [e.to_dict() for e in events]})

    user = current_user()
    if user.role != "organizer":
        return jsonify({"error": "Only organizers can create events.", "code": "forbidden"}), 403

    data = request.get_json(silent=True) or request.form
    status_code, body = create_event(
        actor=user,
        code=data.get("code", ""),
        title=data.get("title", ""),
        track=data.get("track", "General"),
        venue=data.get("venue", "Main Auditorium"),
    )
    return jsonify(body), status_code


@api_bp.route("/sessions", methods=["GET", "POST"])
@login_required
def handle_sessions():
    if request.method == "GET":
        event_id = request.args.get("event_id", type=int)
        status = (request.args.get("status") or "").strip().lower()
        q = (request.args.get("q") or "").strip()
        summary = build_filtered_summary(event_id=event_id, status=status, query_str=q)
        return jsonify({"sessions": summary["sessions"], "server_time": summary["server_time"]})

    user = current_user()
    if user.role != "organizer":
        return jsonify({"error": "Only organizers can create sessions.", "code": "forbidden"}), 403

    data = request.get_json(silent=True) or request.form
    try:
        event_id = int(data.get("event_id", 0))
        max_seats = int(data.get("max_seats", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "event_id and max_seats must be valid integers."}), 400

    status_code, body = create_session(
        actor=user,
        event_id=event_id,
        code=data.get("code", ""),
        title=data.get("title", ""),
        room=data.get("room", "Lab 101"),
        starts_at_str=data.get("starts_at", ""),
        ends_at_str=data.get("ends_at", ""),
        max_seats=max_seats,
        status=data.get("status", "open"),
    )
    return jsonify(body), status_code


@api_bp.route("/sessions/<int:session_id>", methods=["PATCH", "POST"])
@role_required("organizer")
def patch_session(session_id: int):
    user = current_user()
    data = request.get_json(silent=True) or request.form
    max_seats_raw = data.get("max_seats")
    max_seats = None
    if max_seats_raw is not None and str(max_seats_raw).strip() != "":
        try:
            max_seats = int(max_seats_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "max_seats must be an integer."}), 400

    status_code, body = update_session(
        actor=user,
        session_id=session_id,
        status=data.get("status"),
        max_seats=max_seats,
        title=data.get("title"),
        room=data.get("room"),
    )
    return jsonify(body), status_code


@api_bp.route("/codes", methods=["GET", "POST"])
@login_required
def handle_codes():
    user = current_user()
    if request.method == "GET":
        now = utc_now()
        q = (request.args.get("q") or "").strip()
        query = ParticipantCode.query
        if user.role == "participant":
            if user.synthetic_student_id:
                query = query.filter_by(student_ref=user.synthetic_student_id)
            else:
                query = query.filter_by(issued_by_id=user.id)
        if q:
            like_term = f"%{q}%"
            query = query.filter(
                or_(
                    ParticipantCode.code.ilike(like_term),
                    ParticipantCode.student_ref.ilike(like_term),
                )
            )
        codes = query.order_by(ParticipantCode.issued_at.desc(), ParticipantCode.id.desc()).limit(50).all()
        return jsonify({"codes": [c.to_dict(now=now) for c in codes], "server_time": iso_utc(now)})

    if user.role not in ("participant", "organizer"):
        return jsonify({"error": "Volunteers cannot issue participant codes.", "code": "forbidden"}), 403

    data = request.get_json(silent=True) or request.form
    try:
        event_id = int(data.get("event_id", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Valid event_id is required."}), 400

    default_ttl = current_app.config["DEFAULT_CODE_TTL_SECONDS"]
    ttl_raw = data.get("ttl_seconds", default_ttl)
    try:
        ttl_seconds = int(ttl_raw)
    except (TypeError, ValueError):
        return jsonify({"error": "ttl_seconds must be an integer."}), 400

    # For participants, default to their own synthetic profile when fields are omitted
    student_ref = data.get("student_ref") or (user.synthetic_student_id or "")
    department = data.get("department") or (user.department or "CSE")
    batch = data.get("batch") or (user.batch or "2026")

    status_code, body = issue_participant_code(
        actor=user,
        event_id=event_id,
        student_ref=student_ref,
        department=department,
        batch=batch,
        ttl_seconds=ttl_seconds,
    )
    return jsonify(body), status_code


@api_bp.route("/codes/<code_str>/revoke", methods=["POST"])
@role_required("organizer")
def revoke_code(code_str: str):
    user = current_user()
    data = request.get_json(silent=True) or request.form
    reason = (data.get("reason") or "Revoked by organizer").strip()
    status_code, body = revoke_participant_code(actor=user, code_str=code_str, reason=reason)
    return jsonify(body), status_code


@api_bp.route("/checkins", methods=["GET", "POST"])
@role_required("volunteer", "organizer")
def handle_checkins():
    user = current_user()
    if request.method == "GET":
        session_id = request.args.get("session_id", type=int)
        query = Checkin.query
        if session_id:
            query = query.filter_by(session_id=session_id)
        rows = query.order_by(Checkin.checked_in_at.desc(), Checkin.id.desc()).limit(50).all()
        return jsonify({"checkins": [c.to_dict() for c in rows], "server_time": iso_utc(utc_now())})

    data = request.get_json(silent=True) or request.form
    session_ident = data.get("session_id") or data.get("session_code") or ""
    participant_code = data.get("participant_code") or ""
    idem_key = request.headers.get("Idempotency-Key") or data.get("idempotency_key") or ""
    kiosk_label = data.get("kiosk_label") or f"{user.username}-desk"

    status_code, body = perform_checkin(
        actor=user,
        session_identifier=session_ident,
        participant_code_str=participant_code,
        idempotency_key=idem_key,
        kiosk_label=kiosk_label,
    )
    return jsonify(body), status_code


@api_bp.route("/audit", methods=["GET"])
@role_required("organizer")
def get_audit():
    result_filter = (request.args.get("result") or "").strip().lower()
    action_filter = (request.args.get("action") or "").strip()
    actor_filter = (request.args.get("actor") or "").strip()
    q = (request.args.get("q") or "").strip()
    limit = min(200, max(1, request.args.get("limit", default=50, type=int)))

    query = AuditEntry.query
    if result_filter in ("accepted", "rejected"):
        query = query.filter(AuditEntry.result == result_filter)
    if action_filter:
        query = query.filter(AuditEntry.action == action_filter)
    if actor_filter:
        query = query.filter(AuditEntry.actor_username.ilike(f"%{actor_filter}%"))
    if q:
        like_term = f"%{q}%"
        query = query.filter(
            or_(
                AuditEntry.entity_id.ilike(like_term),
                AuditEntry.reason.ilike(like_term),
                AuditEntry.action.ilike(like_term),
            )
        )

    entries = query.order_by(AuditEntry.occurred_at.desc(), AuditEntry.id.desc()).limit(limit).all()
    return jsonify({"entries": [e.to_dict() for e in entries], "server_time": iso_utc(utc_now())})


@api_bp.route("/users/<username>/reset-token", methods=["POST"])
@role_required("organizer")
def organizer_issue_reset_token(username: str):
    """Allow an organizer to issue a 10-minute single-use password reset link at the help desk."""
    actor = current_user()
    target = User.query.filter_by(username=username.strip().lower()).first()
    if target is None or not target.is_active:
        return jsonify({"error": "Active user not found."}), 404

    raw_token = create_password_reset_token(target, ttl_minutes=10)
    record_audit(
        action="organizer_issue_reset_token",
        actor=actor,
        entity_type="user",
        entity_id=target.username,
        old_state=None,
        new_state={"ttl_minutes": 10},
        result="accepted",
        reason="Organizer generated single-use password reset link",
    )
    db.session.commit()
    return jsonify(
        {
            "username": target.username,
            "reset_path": url_for("auth.reset_password", token=raw_token),
            "expires_in_minutes": 10,
        }
    ), 201
