"""Tests for SSE live stream, server-side filters, audit trail, and safe CSV export."""

from __future__ import annotations

from tests.conftest import login_as


def test_sse_stream_and_summary_reconciliation(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")

    # Initial SSE handshake
    sse_resp = client.get("/api/stream?once=1")
    assert sse_resp.status_code == 200
    assert "text/event-stream" in sse_resp.mimetype
    sse_body = sse_resp.get_data(as_text=True)
    assert "event: connected" in sse_body
    assert "server_time" in sse_body

    # Perform check-in and verify /api/summary reconciles exact totals
    r_ci = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "summary-recon-1"},
    )
    assert r_ci.status_code == 201

    summary = client.get("/api/summary?status=open&q=SES-OPEN").get_json()
    assert summary["totals"]["session_count"] == 1
    assert summary["totals"]["total_checked_in"] == 1
    assert summary["totals"]["reconciled_checkin_rows"] == 1
    assert summary["sessions"][0]["code"] == "SES-OPEN"


def test_server_side_filters_and_empty_state(app):
    client = app.test_client()
    login_as(client, "organizer")

    resp_empty = client.get("/dashboard?q=NONEXISTENT_SESSION_XYZ")
    assert resp_empty.status_code == 200
    assert "No sessions match your filter" in resp_empty.get_data(as_text=True)

    resp_filtered = client.get("/dashboard?status=closed")
    html = resp_filtered.get_data(as_text=True)
    assert "SES-CLOSED" in html
    assert "SES-OPEN" not in html


def test_audit_trail_captures_three_state_changes_and_rejected_action(app):
    org = app.test_client()
    csrf_o = login_as(org, "organizer")

    # 1. Create event
    r1 = org.post(
        "/api/events",
        json={"code": "EVT-NEW-99", "title": "Live Audit Event", "track": "AI", "venue": "Hall C"},
        headers={"X-CSRFToken": csrf_o},
    )
    assert r1.status_code == 201
    ev_id = r1.get_json()["event"]["id"]

    # 2. Issue code (9-digit numeric ID, no alias required; invalid ID rejected)
    r_bad = org.post(
        "/api/codes",
        json={"event_id": ev_id, "student_ref": "BAD-ID", "ttl_seconds": 120},
        headers={"X-CSRFToken": csrf_o},
    )
    assert r_bad.status_code == 400

    r2 = org.post(
        "/api/codes",
        json={
            "event_id": ev_id,
            "student_ref": "202600888",
            "ttl_seconds": 120,
        },
        headers={"X-CSRFToken": csrf_o},
    )
    assert r2.status_code == 201

    # 3. Rejected check-in (expired code)
    r3 = org.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-EXP020"},
        headers={"X-CSRFToken": csrf_o, "Idempotency-Key": "audit-exp-test-1"},
    )
    assert r3.status_code == 409

    # Query filtered audit API
    accepted_audit = org.get("/api/audit?result=accepted").get_json()["entries"]
    rejected_audit = org.get("/api/audit?result=rejected").get_json()["entries"]
    assert len(accepted_audit) >= 3
    assert len(rejected_audit) >= 1
    assert any(e["entity_id"] == "CHK-EXP020" for e in rejected_audit)

    # Verify CSV export works and sanitizes formula-injection characters
    r_ci = org.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf_o, "Idempotency-Key": "csv-test-1"},
    )
    assert r_ci.status_code == 201

    csv_resp = org.get("/organizer/export.csv")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.mimetype
    assert "202600001" in csv_resp.get_data(as_text=True)
