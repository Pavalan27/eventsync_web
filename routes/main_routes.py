"""HTML view routes with strict server-side RBAC enforcement."""

from __future__ import annotations

import csv
import io

from flask import Blueprint, Response, current_app, render_template, request
from sqlalchemy import or_

from extensions import db
from models import AuditEntry, Checkin, Event, ParticipantCode, Session, iso_utc, utc_now
from services.auth import current_user, login_required, role_required

main_bp = Blueprint("main", __name__)


def _sanitize_csv_cell(val: str | int | None) -> str:
    """Neutralize spreadsheet formula injection characters."""
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def build_filtered_summary(
    *,
    event_id: int | None = None,
    status: str | None = None,
    query_str: str | None = None,
) -> dict:
    """Build reconciled live summary from database records using server-side filters."""
    q = Session.query.join(Event)
    if event_id:
        q = q.filter(Session.event_id == event_id)
    if status and status in ("scheduled", "open", "closed"):
        q = q.filter(Session.status == status)
    if query_str:
        like_term = f"%{query_str.strip()}%"
        q = q.filter(
            or_(
                Session.code.ilike(like_term),
                Session.title.ilike(like_term),
                Session.room.ilike(like_term),
                Event.title.ilike(like_term),
                Event.code.ilike(like_term),
            )
        )

    sessions = q.order_by(Session.starts_at.asc(), Session.id.asc()).all()
    session_dicts = [s.to_dict() for s in sessions]
    total_capacity = sum(s["max_seats"] for s in session_dicts)
    total_checked_in = sum(s["checked_in_count"] for s in session_dicts)
    open_sessions = sum(1 for s in session_dicts if s["status"] == "open")

    session_ids = [s.id for s in sessions]
    recent_checkins = []
    if session_ids:
        recent_rows = (
            Checkin.query.filter(Checkin.session_id.in_(session_ids))
            .order_by(Checkin.checked_in_at.desc(), Checkin.id.desc())
            .limit(12)
            .all()
        )
        recent_checkins = [c.to_dict() for c in recent_rows]

    reconciled_rows = (
        Checkin.query.filter(Checkin.session_id.in_(session_ids)).count()
        if session_ids
        else 0
    )

    return {
        "sessions": session_dicts,
        "totals": {
            "session_count": len(session_dicts),
            "open_sessions": open_sessions,
            "total_capacity": total_capacity,
            "total_checked_in": total_checked_in,
            "remaining_seats": max(0, total_capacity - total_checked_in),
            "reconciled_checkin_rows": reconciled_rows,
        },
        "recent_checkins": recent_checkins,
        "server_time": iso_utc(utc_now()),
    }


@main_bp.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    event_id = request.args.get("event_id", type=int)
    status = (request.args.get("status") or "").strip().lower()
    q = (request.args.get("q") or "").strip()

    events = Event.query.order_by(Event.id.asc()).all()
    summary = build_filtered_summary(event_id=event_id, status=status, query_str=q)

    return render_template(
        "dashboard.html",
        user=user,
        events=events,
        summary=summary,
        selected_event_id=event_id,
        selected_status=status,
        search_query=q,
        stale_threshold=current_app.config["STALE_THRESHOLD_SECONDS"],
    )


@main_bp.route("/kiosk")
@role_required("volunteer", "organizer")
def kiosk():
    user = current_user()
    open_sessions = (
        Session.query.join(Event)
        .filter(Event.status == "active")
        .order_by(Session.status.desc(), Session.starts_at.asc())
        .all()
    )
    recent_checkins = (
        Checkin.query.order_by(Checkin.checked_in_at.desc(), Checkin.id.desc())
        .limit(15)
        .all()
    )
    now = utc_now()
    active_codes = (
        ParticipantCode.query.filter_by(status="active")
        .filter(ParticipantCode.expires_at > now)
        .order_by(ParticipantCode.issued_at.desc())
        .limit(10)
        .all()
    )
    return render_template(
        "kiosk.html",
        user=user,
        sessions=open_sessions,
        recent_checkins=[c.to_dict() for c in recent_checkins],
        active_codes=[c.to_dict(now=now) for c in active_codes],
        stale_threshold=current_app.config["STALE_THRESHOLD_SECONDS"],
    )


@main_bp.route("/organizer")
@role_required("organizer")
def organizer_console():
    user = current_user()
    events = Event.query.order_by(Event.id.desc()).all()
    sessions = Session.query.order_by(Session.starts_at.asc(), Session.id.asc()).all()
    now = utc_now()
    codes = (
        ParticipantCode.query.order_by(ParticipantCode.issued_at.desc(), ParticipantCode.id.desc())
        .limit(40)
        .all()
    )
    return render_template(
        "organizer.html",
        user=user,
        events=events,
        sessions=[s.to_dict() for s in sessions],
        codes=[c.to_dict(now=now) for c in codes],
        default_ttl=current_app.config["DEFAULT_CODE_TTL_SECONDS"],
        stale_threshold=current_app.config["STALE_THRESHOLD_SECONDS"],
    )


@main_bp.route("/participant")
@role_required("participant", "organizer")
def participant_portal():
    user = current_user()
    events = Event.query.filter_by(status="active").order_by(Event.id.asc()).all()
    now = utc_now()

    code_query = ParticipantCode.query
    if user.role == "participant" and user.synthetic_student_id:
        code_query = code_query.filter_by(student_ref=user.synthetic_student_id)
    elif user.role == "participant":
        code_query = code_query.filter_by(issued_by_id=user.id)

    my_codes = (
        code_query.order_by(ParticipantCode.issued_at.desc(), ParticipantCode.id.desc())
        .limit(15)
        .all()
    )

    my_checkins = []
    if user.synthetic_student_id:
        my_checkins = (
            Checkin.query.filter_by(student_ref=user.synthetic_student_id)
            .order_by(Checkin.checked_in_at.desc())
            .all()
        )

    return render_template(
        "participant.html",
        user=user,
        events=events,
        my_codes=[c.to_dict(now=now) for c in my_codes],
        my_checkins=[c.to_dict() for c in my_checkins],
        default_ttl=current_app.config["DEFAULT_CODE_TTL_SECONDS"],
        stale_threshold=current_app.config["STALE_THRESHOLD_SECONDS"],
    )


@main_bp.route("/audit")
@role_required("organizer")
def audit_history():
    user = current_user()
    result_filter = (request.args.get("result") or "").strip().lower()
    action_filter = (request.args.get("action") or "").strip()
    actor_filter = (request.args.get("actor") or "").strip()
    q = (request.args.get("q") or "").strip()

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
                AuditEntry.old_state.ilike(like_term),
                AuditEntry.new_state.ilike(like_term),
            )
        )

    entries = query.order_by(AuditEntry.occurred_at.desc(), AuditEntry.id.desc()).limit(100).all()
    distinct_actions = [
        row[0]
        for row in db.session.query(AuditEntry.action).distinct().order_by(AuditEntry.action).all()
    ]

    return render_template(
        "audit.html",
        user=user,
        entries=[e.to_dict() for e in entries],
        distinct_actions=distinct_actions,
        result_filter=result_filter,
        action_filter=action_filter,
        actor_filter=actor_filter,
        search_query=q,
        stale_threshold=current_app.config["STALE_THRESHOLD_SECONDS"],
    )


@main_bp.route("/organizer/export.csv")
@role_required("organizer")
def export_attendance_csv():
    """Authorized synthetic-only attendance export with CSV formula injection protection."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Checkin Ref",
            "Event Code",
            "Session Code",
            "Session Title",
            "Student ID",
            "Kiosk Label",
            "Checked In By",
            "Checked In At (UTC)",
        ]
    )
    rows = (
        Checkin.query.join(Session)
        .join(Event)
        .order_by(Checkin.checked_in_at.asc(), Checkin.id.asc())
        .all()
    )
    for c in rows:
        writer.writerow(
            [
                _sanitize_csv_cell(c.checkin_ref),
                _sanitize_csv_cell(c.session.event.code if c.session and c.session.event else ""),
                _sanitize_csv_cell(c.session.code if c.session else ""),
                _sanitize_csv_cell(c.session.title if c.session else ""),
                _sanitize_csv_cell(c.student_ref),
                _sanitize_csv_cell(c.kiosk_label),
                _sanitize_csv_cell(c.checked_in_by.username if c.checked_in_by else ""),
                _sanitize_csv_cell(iso_utc(c.checked_in_at)),
            ]
        )

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=eventsync_attendance_synthetic.csv",
            "Cache-Control": "no-store",
        },
    )
