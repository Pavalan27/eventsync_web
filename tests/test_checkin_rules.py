"""Tests for check-in business rules: expiry, revocation, duplicates, invalid sessions, capacity."""

from __future__ import annotations

from models import AuditEntry, Checkin, Session
from tests.conftest import login_as


def test_valid_checkin_updates_count_and_audit(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")

    resp = client.post(
        "/api/checkins",
        json={
            "session_code": "SES-OPEN",
            "participant_code": "CHK-ACT001",
            "kiosk_label": "KIOSK-A",
        },
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "valid-checkin-001"},
    )
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["session"]["checked_in_count"] == 1
    assert data["checkin"]["student_ref"] == "202600001"
    assert data["idempotent_replay"] is False

    with app.app_context():
        ses = Session.query.filter_by(code="SES-OPEN").first()
        assert ses.capacity.checked_in_count == 1
        assert Checkin.query.filter_by(session_id=ses.id).count() == 1
        audit = AuditEntry.query.filter_by(action="checkin_accepted").first()
        assert audit is not None
        assert audit.result == "accepted"


def test_expired_code_rejected_and_logged(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")

    resp = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-EXP020"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "expired-code-001"},
    )
    assert resp.status_code == 409
    data = resp.get_json()
    assert data["reason_code"] == "code_expired"
    assert data["expired_seconds_ago"] >= 20

    with app.app_context():
        rejected_audit = AuditEntry.query.filter_by(
            entity_id="CHK-EXP020", result="rejected"
        ).first()
        assert rejected_audit is not None
        assert "expired" in rejected_audit.reason.lower()


def test_revoked_and_unknown_codes_rejected(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")

    r_rev = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-REV001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "revoked-code-001"},
    )
    assert r_rev.status_code == 409
    assert r_rev.get_json()["reason_code"] == "code_revoked"

    r_unk = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-NOEXIST"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "unknown-code-001"},
    )
    assert r_unk.status_code == 404
    assert r_unk.get_json()["reason_code"] == "invalid_code"


def test_invalid_closed_and_mismatched_sessions_rejected(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")

    r_missing = client.post(
        "/api/checkins",
        json={"session_code": "SES-NOPE", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "invalid-ses-001"},
    )
    assert r_missing.status_code == 404
    assert r_missing.get_json()["reason_code"] == "invalid_session"

    r_closed = client.post(
        "/api/checkins",
        json={"session_code": "SES-CLOSED", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "closed-ses-001"},
    )
    assert r_closed.status_code == 409
    assert r_closed.get_json()["reason_code"] == "session_not_open"

    r_mismatch = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-OTH001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "mismatch-evt-001"},
    )
    assert r_mismatch.status_code == 400
    assert r_mismatch.get_json()["reason_code"] == "event_mismatch"


def test_double_scan_and_renewed_token_duplicate_prevented(app):
    kiosk = app.test_client()
    csrf_k = login_as(kiosk, "kiosk_a")

    # First check-in succeeds
    r1 = kiosk.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf_k, "Idempotency-Key": "dup-scan-1"},
    )
    assert r1.status_code == 201

    # Second scan with different idempotency key is blocked
    r2 = kiosk.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf_k, "Idempotency-Key": "dup-scan-2"},
    )
    assert r2.status_code == 409
    assert r2.get_json()["reason_code"] == "duplicate_checkin"

    # Even if student_01 generates a fresh participant code, same student_ref cannot double-count SES-OPEN
    part = app.test_client()
    csrf_p = login_as(part, "student_01")
    new_code_resp = part.post(
        "/api/codes",
        json={"event_id": 1, "ttl_seconds": 300},
        headers={"X-CSRFToken": csrf_p},
    )
    assert new_code_resp.status_code == 201
    new_code = new_code_resp.get_json()["participant_code"]["code"]

    r3 = kiosk.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": new_code},
        headers={"X-CSRFToken": csrf_k, "Idempotency-Key": "dup-scan-3"},
    )
    assert r3.status_code == 409
    assert r3.get_json()["reason_code"] == "duplicate_checkin"

    with app.app_context():
        ses = Session.query.filter_by(code="SES-OPEN").first()
        assert ses.capacity.checked_in_count == 1


def test_maximum_seat_capacity_enforced_and_cannot_shrink_below_checked_in(app):
    kiosk = app.test_client()
    csrf_k = login_as(kiosk, "kiosk_a")

    # SES-ONE has max_seats = 1
    r1 = kiosk.post(
        "/api/checkins",
        json={"session_code": "SES-ONE", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf_k, "Idempotency-Key": "cap-one-1"},
    )
    assert r1.status_code == 201

    r2 = kiosk.post(
        "/api/checkins",
        json={"session_code": "SES-ONE", "participant_code": "CHK-ACT002"},
        headers={"X-CSRFToken": csrf_k, "Idempotency-Key": "cap-one-2"},
    )
    assert r2.status_code == 409
    assert r2.get_json()["reason_code"] == "capacity_full"

    # Organizer cannot set max_seats to 0 or shrink below 1 when 1 is checked in
    org = app.test_client()
    csrf_o = login_as(org, "organizer")
    with app.app_context():
        ses_one = Session.query.filter_by(code="SES-ONE").first()
        ses_id = ses_one.id
        # Bump to 2, then try to shrink back to 0 (invalid)
        assert (
            org.patch(
                f"/api/sessions/{ses_id}",
                json={"max_seats": 2},
                headers={"X-CSRFToken": csrf_o},
            ).status_code
            == 200
        )
        assert (
            org.patch(
                f"/api/sessions/{ses_id}",
                json={"max_seats": 0},
                headers={"X-CSRFToken": csrf_o},
            ).status_code
            == 409
        )
