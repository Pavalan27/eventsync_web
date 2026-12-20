"""Deterministic synthetic seed data script for EventSync."""

from __future__ import annotations

import argparse
import os
import secrets
from datetime import timedelta

from app import create_app
from extensions import db
from migrations.migrate import run_migrations
from models import (
    AuditEntry,
    Capacity,
    Checkin,
    Event,
    ParticipantCode,
    Session,
    User,
    utc_now,
)
from services.audit import record_audit
from services.auth import hash_password


def _resolve_password(env_key: str, cli_override: str | None) -> tuple[str, bool]:
    """Resolve password from CLI override, environment variable, or ephemeral random token."""
    if cli_override:
        return cli_override, False
    val = os.environ.get(env_key, "").strip()
    if val and not val.startswith("replace-with"):
        return val, False
    return secrets.token_urlsafe(10), True


def seed_database(demo_pass: str | None = None, reset_passwords: bool = False) -> dict[str, str]:
    """Run migrations and populate synthetic workshop records idempotently."""
    run_migrations()
    app = create_app("development")

    credentials_out: dict[str, str] = {}

    with app.app_context():
        db.create_all()

        if User.query.first() is not None:
            if not reset_passwords:
                print("Database already contains users; pass --reset to update demo account passwords.")
                return credentials_out
            org_pw, _ = _resolve_password("DEMO_ORGANIZER_PASS", demo_pass)
            vol_pw, _ = _resolve_password("DEMO_VOLUNTEER_PASS", demo_pass)
            part_pw, _ = _resolve_password("DEMO_PARTICIPANT_PASS", demo_pass)
            pw_by_role = {
                "organizer": org_pw,
                "volunteer": vol_pw,
                "participant": part_pw,
            }
            for u in User.query.all():
                new_pw = pw_by_role.get(u.role, org_pw)
                u.password_hash = hash_password(new_pw)
                credentials_out[f"{u.username} ({u.role})"] = new_pw
            db.session.commit()
            return credentials_out

        org_pw, _ = _resolve_password("DEMO_ORGANIZER_PASS", demo_pass)
        vol_pw, _ = _resolve_password("DEMO_VOLUNTEER_PASS", demo_pass)
        part_pw, _ = _resolve_password("DEMO_PARTICIPANT_PASS", demo_pass)

        organizer = User(
            username="organizer",
            password_hash=hash_password(org_pw),
            role="organizer",
            display_name="Lead Workshop Organizer",
            department="CSE",
            batch="Staff",
        )
        kiosk_a = User(
            username="kiosk_a",
            password_hash=hash_password(vol_pw),
            role="volunteer",
            display_name="Volunteer Checker A",
            department="CSE",
            batch="2026",
        )
        kiosk_b = User(
            username="kiosk_b",
            password_hash=hash_password(vol_pw),
            role="volunteer",
            display_name="Volunteer Checker B",
            department="IT",
            batch="2026",
        )
        student_01 = User(
            username="student_01",
            password_hash=hash_password(part_pw),
            role="participant",
            display_name="ID 202600001",
            synthetic_student_id="202600001",
            department="CSE",
            batch="2026",
        )
        student_02 = User(
            username="student_02",
            password_hash=hash_password(part_pw),
            role="participant",
            display_name="ID 202600002",
            synthetic_student_id="202600002",
            department="ECE",
            batch="2026",
        )

        db.session.add_all([organizer, kiosk_a, kiosk_b, student_01, student_02])
        db.session.flush()

        credentials_out = {
            "organizer (organizer)": org_pw,
            "kiosk_a (volunteer)": vol_pw,
            "kiosk_b (volunteer)": vol_pw,
            "student_01 (participant)": part_pw,
            "student_02 (participant)": part_pw,
        }

        now = utc_now()
        ev1 = Event(
            code="EVT-2026-A",
            title="Applied Flask & Real-Time Systems Workshop",
            track="Web Engineering",
            venue="Innovation Block",
            status="active",
            created_by_id=organizer.id,
        )
        ev2 = Event(
            code="EVT-2026-B",
            title="Secure Database & API Engineering",
            track="Backend Systems",
            venue="Auditorium B",
            status="active",
            created_by_id=organizer.id,
        )
        db.session.add_all([ev1, ev2])
        db.session.flush()

        sessions_spec = [
            (ev1.id, "SES-101", "Flask Concurrency & Atomic Check-Ins", "Lab 101", "open", 5),
            (ev1.id, "SES-102", "Server-Sent Events & Stale Recovery", "Lab 102", "open", 25),
            (ev1.id, "SES-103", "RBAC & Input Hardening", "Seminar Hall", "scheduled", 30),
            (ev2.id, "SES-201", "SQLite WAL & Migration Patterns", "Lab 201", "open", 20),
        ]
        created_sessions: dict[str, Session] = {}
        for event_id, code, title, room, status, max_seats in sessions_spec:
            s = Session(
                event_id=event_id,
                code=code,
                title=title,
                room=room,
                starts_at=now - timedelta(minutes=15),
                ends_at=now + timedelta(hours=2),
                status=status,
            )
            db.session.add(s)
            db.session.flush()
            db.session.add(Capacity(session_id=s.id, max_seats=max_seats, checked_in_count=0))
            created_sessions[code] = s

        # Sample active, expired (20s ago), and revoked synthetic codes
        c_live1 = ParticipantCode(
            code="CHK-LIVE01",
            event_id=ev1.id,
            student_ref="202600001",
            display_alias="ID 202600001",
            department="CSE",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=2),
            expires_at=now + timedelta(minutes=30),
            issued_by_id=organizer.id,
        )
        c_live2 = ParticipantCode(
            code="CHK-LIVE02",
            event_id=ev1.id,
            student_ref="202600002",
            display_alias="ID 202600002",
            department="ECE",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=30),
            issued_by_id=organizer.id,
        )
        c_seed3 = ParticipantCode(
            code="CHK-SEED03",
            event_id=ev1.id,
            student_ref="202600003",
            display_alias="ID 202600003",
            department="IT",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(minutes=20),
            issued_by_id=organizer.id,
        )
        c_exp20 = ParticipantCode(
            code="CHK-EXP020",
            event_id=ev1.id,
            student_ref="202600004",
            display_alias="ID 202600004",
            department="CSE",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=5),
            expires_at=now - timedelta(seconds=20),
            issued_by_id=organizer.id,
        )
        c_revoked = ParticipantCode(
            code="CHK-REV001",
            event_id=ev1.id,
            student_ref="202600005",
            display_alias="ID 202600005",
            department="MECH",
            batch="2026",
            status="revoked",
            issued_at=now - timedelta(minutes=4),
            expires_at=now + timedelta(minutes=15),
            issued_by_id=organizer.id,
        )
        db.session.add_all([c_live1, c_live2, c_seed3, c_exp20, c_revoked])
        db.session.flush()

        # Record 1 initial accepted check-in into SES-101 so capacity starts at 1/5
        ses101 = created_sessions["SES-101"]
        ses101.capacity.checked_in_count = 1
        ci_seed = Checkin(
            checkin_ref="CI-SEED001",
            session_id=ses101.id,
            participant_code_id=c_seed3.id,
            student_ref=c_seed3.student_ref,
            checked_in_by_id=kiosk_a.id,
            kiosk_label="KIOSK_A-DESK",
            idempotency_key="seed-initial-checkin-001",
            checked_in_at=now - timedelta(minutes=3),
        )
        db.session.add(ci_seed)

        # Seed baseline audit trail
        record_audit(
            action="create_event",
            actor=organizer,
            entity_type="event",
            entity_id=ev1.code,
            old_state=None,
            new_state={"title": ev1.title, "status": "active"},
            result="accepted",
            reason="Initial seeded workshop event",
        )
        record_audit(
            action="checkin_accepted",
            actor=kiosk_a,
            entity_type="checkin",
            entity_id="CI-SEED001",
            old_state={"session_code": "SES-101", "checked_in_count": 0},
            new_state={"session_code": "SES-101", "checked_in_count": 1, "student_ref": "202600003"},
            result="accepted",
            reason="Baseline seeded check-in",
        )
        record_audit(
            action="revoke_participant_code",
            actor=organizer,
            entity_type="participant_code",
            entity_id="CHK-REV001",
            old_state={"status": "active"},
            new_state={"status": "revoked"},
            result="accepted",
            reason="Sample revoked code for verification",
        )
        db.session.commit()

    return credentials_out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed synthetic EventSync workshop data.")
    parser.add_argument("--demo-pass", help="Optional password to assign to local demo accounts.")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Update passwords for existing demo accounts if database is already seeded.",
    )
    args = parser.parse_args()

    creds = seed_database(demo_pass=args.demo_pass, reset_passwords=args.reset)
    if creds:
        print("\nSeeded synthetic EventSync database successfully.")
        print("Local demo credentials (generated/resolved at runtime, not committed):")
        for account, pw in creds.items():
            print(f"  - {account}: {pw}")
