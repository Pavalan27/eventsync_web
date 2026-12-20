"""Shared pytest fixtures for EventSync integration and concurrency tests."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app import create_app
from extensions import db
from models import Capacity, Event, ParticipantCode, Session, User, utc_now
from services.auth import hash_password

TEST_PASSWORD = "TestSuite!Password2026"


@pytest.fixture()
def app(tmp_path):
    """Create a fresh Flask app backed by a temporary file-based SQLite WAL database."""
    db_file = tmp_path / "test_eventsync.db"
    flask_app = create_app(
        "testing",
        config_overrides={
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "SECRET_KEY": "test-suite-secret-key-only",
            "WTF_CSRF_ENABLED": True,
        },
    )

    with flask_app.app_context():
        db.create_all()

        organizer = User(
            username="organizer",
            password_hash=hash_password(TEST_PASSWORD),
            role="organizer",
            display_name="Organizer Lead",
            department="CSE",
            batch="Staff",
        )
        kiosk_a = User(
            username="kiosk_a",
            password_hash=hash_password(TEST_PASSWORD),
            role="volunteer",
            display_name="Volunteer Kiosk A",
            department="CSE",
            batch="2026",
        )
        kiosk_b = User(
            username="kiosk_b",
            password_hash=hash_password(TEST_PASSWORD),
            role="volunteer",
            display_name="Volunteer Kiosk B",
            department="IT",
            batch="2026",
        )
        student_01 = User(
            username="student_01",
            password_hash=hash_password(TEST_PASSWORD),
            role="participant",
            display_name="ID 202600001",
            synthetic_student_id="202600001",
            department="CSE",
            batch="2026",
        )
        student_02 = User(
            username="student_02",
            password_hash=hash_password(TEST_PASSWORD),
            role="participant",
            display_name="ID 202600002",
            synthetic_student_id="202600002",
            department="ECE",
            batch="2026",
        )
        db.session.add_all([organizer, kiosk_a, kiosk_b, student_01, student_02])
        db.session.flush()

        now = utc_now()
        ev = Event(
            code="EVT-TEST-01",
            title="Test Workshop Event",
            track="Engineering",
            venue="Lab Block",
            status="active",
            created_by_id=organizer.id,
        )
        ev_other = Event(
            code="EVT-TEST-02",
            title="Other Event",
            track="Systems",
            venue="Hall B",
            status="active",
            created_by_id=organizer.id,
        )
        db.session.add_all([ev, ev_other])
        db.session.flush()

        s_open = Session(
            event_id=ev.id,
            code="SES-OPEN",
            title="Open Capacity Session",
            room="Lab 101",
            starts_at=now - timedelta(minutes=10),
            ends_at=now + timedelta(hours=2),
            status="open",
        )
        s_one_seat = Session(
            event_id=ev.id,
            code="SES-ONE",
            title="Single Seat Session",
            room="Lab 102",
            starts_at=now - timedelta(minutes=10),
            ends_at=now + timedelta(hours=2),
            status="open",
        )
        s_closed = Session(
            event_id=ev.id,
            code="SES-CLOSED",
            title="Closed Session",
            room="Lab 103",
            starts_at=now - timedelta(hours=3),
            ends_at=now - timedelta(hours=1),
            status="closed",
        )
        db.session.add_all([s_open, s_one_seat, s_closed])
        db.session.flush()

        db.session.add_all(
            [
                Capacity(session_id=s_open.id, max_seats=10, checked_in_count=0),
                Capacity(session_id=s_one_seat.id, max_seats=1, checked_in_count=0),
                Capacity(session_id=s_closed.id, max_seats=10, checked_in_count=0),
            ]
        )

        code_active_1 = ParticipantCode(
            code="CHK-ACT001",
            event_id=ev.id,
            student_ref="202600001",
            display_alias="ID 202600001",
            department="CSE",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=15),
            issued_by_id=organizer.id,
        )
        code_active_2 = ParticipantCode(
            code="CHK-ACT002",
            event_id=ev.id,
            student_ref="202600002",
            display_alias="ID 202600002",
            department="ECE",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=15),
            issued_by_id=organizer.id,
        )
        code_expired_20s = ParticipantCode(
            code="CHK-EXP020",
            event_id=ev.id,
            student_ref="202600004",
            display_alias="ID 202600004",
            department="CSE",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=5),
            expires_at=now - timedelta(seconds=20),
            issued_by_id=organizer.id,
        )
        code_revoked = ParticipantCode(
            code="CHK-REV001",
            event_id=ev.id,
            student_ref="202600005",
            display_alias="ID 202600005",
            department="IT",
            batch="2026",
            status="revoked",
            issued_at=now - timedelta(minutes=5),
            expires_at=now + timedelta(minutes=15),
            issued_by_id=organizer.id,
        )
        code_other_event = ParticipantCode(
            code="CHK-OTH001",
            event_id=ev_other.id,
            student_ref="202600006",
            display_alias="ID 202600006",
            department="MECH",
            batch="2026",
            status="active",
            issued_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=15),
            issued_by_id=organizer.id,
        )
        db.session.add_all(
            [code_active_1, code_active_2, code_expired_20s, code_revoked, code_other_event]
        )
        db.session.commit()

    yield flask_app

    with flask_app.app_context():
        db.session.remove()
        db.engine.dispose()


def extract_csrf(html_text: str) -> str:
    """Extract CSRF token from HTML meta tag or hidden input."""
    m = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', html_text)
    if m:
        return m.group(1)
    m2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    if m2:
        return m2.group(1)
    raise AssertionError("CSRF token not found in HTML response")


def login_as(client, username: str) -> str:
    """Authenticate a Flask test client and return an active CSRF token."""
    get_resp = client.get("/login")
    csrf_tok = extract_csrf(get_resp.get_data(as_text=True))
    post_resp = client.post(
        "/login",
        data={"username": username, "password": TEST_PASSWORD, "csrf_token": csrf_tok},
        follow_redirects=True,
    )
    assert post_resp.status_code == 200
    return extract_csrf(post_resp.get_data(as_text=True))
