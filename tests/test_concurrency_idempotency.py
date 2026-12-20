"""Concurrency and idempotency tests for simultaneous two-kiosk check-ins."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from models import Checkin, Session
from tests.conftest import login_as


def test_idempotent_retry_replays_without_double_count(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")
    idem_key = "idem-retry-safe-key-001"

    r1 = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": idem_key},
    )
    assert r1.status_code == 201
    assert r1.get_json()["idempotent_replay"] is False

    # Retry exact same request with same Idempotency-Key
    r2 = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": idem_key},
    )
    assert r2.status_code == 201
    d2 = r2.get_json()
    assert d2["idempotent_replay"] is True
    assert d2["checkin"]["checkin_ref"] == r1.get_json()["checkin"]["checkin_ref"]

    # Reusing the same Idempotency-Key with a DIFFERENT participant code is rejected
    r_conflict = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT002"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": idem_key},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.get_json()["reason_code"] == "idempotency_conflict"

    with app.app_context():
        ses = Session.query.filter_by(code="SES-OPEN").first()
        assert ses.capacity.checked_in_count == 1
        assert Checkin.query.filter_by(session_id=ses.id).count() == 1


def test_two_concurrent_kiosks_same_checkin_only_one_accepted(app):
    """Simulate two independent volunteer kiosks submitting the same participant simultaneously."""
    c1 = app.test_client()
    c2 = app.test_client()
    csrf1 = login_as(c1, "kiosk_a")
    csrf2 = login_as(c2, "kiosk_b")

    def submit_from_kiosk(client, csrf_token, kiosk_name, idem_key):
        return client.post(
            "/api/checkins",
            json={
                "session_code": "SES-OPEN",
                "participant_code": "CHK-ACT001",
                "kiosk_label": kiosk_name,
            },
            headers={"X-CSRFToken": csrf_token, "Idempotency-Key": idem_key},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(submit_from_kiosk, c1, csrf1, "KIOSK-A", "race-same-kiosk-a")
        f2 = pool.submit(submit_from_kiosk, c2, csrf2, "KIOSK-B", "race-same-kiosk-b")
        res1 = f1.result()
        res2 = f2.result()

    statuses = sorted([res1.status_code, res2.status_code])
    assert statuses == [201, 409]

    with app.app_context():
        ses = Session.query.filter_by(code="SES-OPEN").first()
        assert ses.capacity.checked_in_count == 1
        assert Checkin.query.filter_by(session_id=ses.id).count() == 1


def test_two_concurrent_kiosks_race_for_last_seat(app):
    """Simulate two kiosks racing for the final seat (max_seats=1) with two distinct participants."""
    c1 = app.test_client()
    c2 = app.test_client()
    csrf1 = login_as(c1, "kiosk_a")
    csrf2 = login_as(c2, "kiosk_b")

    def submit_seat_race(client, csrf_token, pcode, kiosk_name, idem_key):
        return client.post(
            "/api/checkins",
            json={
                "session_code": "SES-ONE",
                "participant_code": pcode,
                "kiosk_label": kiosk_name,
            },
            headers={"X-CSRFToken": csrf_token, "Idempotency-Key": idem_key},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(submit_seat_race, c1, csrf1, "CHK-ACT001", "KIOSK-A", "seat-race-1")
        f2 = pool.submit(submit_seat_race, c2, csrf2, "CHK-ACT002", "KIOSK-B", "seat-race-2")
        res1 = f1.result()
        res2 = f2.result()

    statuses = sorted([res1.status_code, res2.status_code])
    assert statuses == [201, 409]
    loser = res1 if res1.status_code == 409 else res2
    assert loser.get_json()["reason_code"] == "capacity_full"

    with app.app_context():
        ses = Session.query.filter_by(code="SES-ONE").first()
        assert ses.capacity.checked_in_count == 1
        assert Checkin.query.filter_by(session_id=ses.id).count() == 1
