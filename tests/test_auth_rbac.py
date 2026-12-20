"""Tests for authentication, CSRF enforcement, and server-side RBAC bypass prevention."""

from __future__ import annotations

from datetime import timedelta

from extensions import db
from models import PasswordResetToken, User, utc_now
from tests.conftest import TEST_PASSWORD, extract_csrf, login_as


def test_unauthenticated_access_blocked(app):
    client = app.test_client()

    # HTML pages redirect to /login
    for path in ("/dashboard", "/kiosk", "/organizer", "/participant", "/audit"):
        resp = client.get(path)
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    # JSON APIs return 401
    for api_path in ("/api/summary", "/api/sessions", "/api/codes", "/api/checkins", "/api/audit"):
        resp = client.get(api_path)
        assert resp.status_code == 401


def test_participant_rbac_cannot_bypass_urls_or_apis(app):
    client = app.test_client()
    csrf = login_as(client, "student_01")

    # Allowed pages
    assert client.get("/dashboard").status_code == 200
    assert client.get("/participant").status_code == 200

    # Forbidden pages
    for path in ("/kiosk", "/organizer", "/audit", "/organizer/export.csv"):
        assert client.get(path).status_code == 403

    # Forbidden APIs
    resp = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"X-CSRFToken": csrf, "Idempotency-Key": "part-bypass-attempt-1"},
    )
    assert resp.status_code == 403

    resp = client.post(
        "/api/events",
        json={"code": "EVT-HACK", "title": "Unauthorized Event"},
        headers={"X-CSRFToken": csrf},
    )
    assert resp.status_code == 403

    assert client.get("/api/audit").status_code == 403

    # Participant cannot issue code for another student_ref
    resp = client.post(
        "/api/codes",
        json={"event_id": 1, "student_ref": "202600999"},
        headers={"X-CSRFToken": csrf},
    )
    assert resp.status_code == 403


def test_volunteer_rbac_cannot_access_organizer_or_audit(app):
    client = app.test_client()
    csrf = login_as(client, "kiosk_a")

    assert client.get("/dashboard").status_code == 200
    assert client.get("/kiosk").status_code == 200

    for path in ("/organizer", "/audit", "/organizer/export.csv"):
        assert client.get(path).status_code == 403

    # Volunteer cannot create events, sessions, issue codes, revoke codes, or read audit
    assert (
        client.post(
            "/api/events",
            json={"code": "EVT-NOPE", "title": "Blocked"},
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/codes",
            json={"event_id": 1, "student_ref": "202600010"},
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/codes/CHK-ACT001/revoke",
            json={"reason": "Nope"},
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 403
    )
    assert client.get("/api/audit").status_code == 403


def test_csrf_required_on_state_changing_requests(app):
    client = app.test_client()
    login_as(client, "kiosk_a")

    resp = client.post(
        "/api/checkins",
        json={"session_code": "SES-OPEN", "participant_code": "CHK-ACT001"},
        headers={"Idempotency-Key": "no-csrf-token-test"},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "csrf_failed"


def test_participant_signup_enforces_role_and_uniqueness(app):
    client = app.test_client()
    csrf = extract_csrf(client.get("/signup").get_data(as_text=True))

    # Privilege escalation attempt via tampered role is blocked
    bad_role_resp = client.post(
        "/signup",
        data={
            "csrf_token": csrf,
            "role": "organizer",
            "username": "sneaky_user",
            "synthetic_student_id": "202600901",
            "department": "CSE",
            "batch": "2026",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
        },
    )
    assert bad_role_resp.status_code == 403

    # Non-9-digit or non-numeric student IDs are rejected (400)
    for bad_id in ("STU-2026", "12345678", "1234567890", "2026000AB"):
        bad_id_resp = client.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": "bad_id_user",
                "synthetic_student_id": bad_id,
                "department": "CSE",
                "batch": "2026",
                "password": "StrongPassword!123",
                "confirm_password": "StrongPassword!123",
            },
        )
        assert bad_id_resp.status_code == 400

    # Valid participant signup succeeds (no alias needed) and lands on /participant
    ok_resp = client.post(
        "/signup",
        data={
            "csrf_token": csrf,
            "username": "student_new",
            "synthetic_student_id": "202600105",
            "department": "IT",
            "batch": "2026",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
        },
        follow_redirects=True,
    )
    assert ok_resp.status_code == 200
    assert "Participant Workshop Pass" in ok_resp.get_data(as_text=True)

    with app.app_context():
        u = User.query.filter_by(username="student_new").first()
        assert u is not None
        assert u.role == "participant"
        assert u.synthetic_student_id == "202600105"

    # Duplicate username is rejected on fresh anonymous client
    c2 = app.test_client()
    csrf2 = extract_csrf(c2.get("/signup").get_data(as_text=True))
    dup_resp = c2.post(
        "/signup",
        data={
            "csrf_token": csrf2,
            "username": "student_new",
            "synthetic_student_id": "202600106",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
        },
    )
    assert dup_resp.status_code == 409


def test_forgot_and_reset_password_single_use_and_rbac(app):
    # Non-organizer cannot issue reset tokens via organizer API
    part = app.test_client()
    csrf_p = login_as(part, "student_01")
    assert (
        part.post(
            "/api/users/student_02/reset-token",
            headers={"X-CSRFToken": csrf_p},
        ).status_code
        == 403
    )

    # Organizer issues a 10-min single-use reset link for student_01
    org = app.test_client()
    csrf_o = login_as(org, "organizer")
    issue_resp = org.post(
        "/api/users/student_01/reset-token",
        headers={"X-CSRFToken": csrf_o},
    )
    assert issue_resp.status_code == 201
    reset_path = issue_resp.get_json()["reset_path"]

    # Student uses reset link to set a new password
    anon = app.test_client()
    get_reset = anon.get(reset_path)
    assert get_reset.status_code == 200
    csrf_r = extract_csrf(get_reset.get_data(as_text=True))

    new_pw = "BrandNewPass!2026"
    post_reset = anon.post(
        reset_path,
        data={"csrf_token": csrf_r, "password": new_pw, "confirm_password": new_pw},
        follow_redirects=True,
    )
    assert post_reset.status_code == 200
    assert "Your password has been updated" in post_reset.get_data(as_text=True)

    # Token is single-use: second visit must be rejected (400)
    assert anon.get(reset_path).status_code == 400

    # Old password fails (401); new password succeeds (200)
    csrf_login = extract_csrf(anon.get("/login").get_data(as_text=True))
    assert (
        anon.post(
            "/login",
            data={"csrf_token": csrf_login, "username": "student_01", "password": TEST_PASSWORD},
        ).status_code
        == 401
    )
    assert (
        anon.post(
            "/login",
            data={"csrf_token": csrf_login, "username": "student_01", "password": new_pw},
            follow_redirects=True,
        ).status_code
        == 200
    )

    # Expired token via /forgot-password is also rejected
    anon2 = app.test_client()
    csrf_fp = extract_csrf(anon2.get("/forgot-password").get_data(as_text=True))
    app.config["DEBUG"] = True
    fp_resp = anon2.post(
        "/forgot-password",
        data={"csrf_token": csrf_fp, "username": "student_02"},
    )
    assert fp_resp.status_code == 200
    with app.app_context():
        prt = PasswordResetToken.query.order_by(PasswordResetToken.id.desc()).first()
        prt.expires_at = utc_now() - timedelta(seconds=5)
        db.session.commit()
    # Extract link from response HTML and confirm 400 when expired
    html = fp_resp.get_data(as_text=True)
    assert "/reset-password/" in html
    start = html.index("/reset-password/")
    end = html.index('"', start)
    expired_path = html[start:end]
    assert anon2.get(expired_path).status_code == 400


def test_public_forgot_password_never_exposes_privileged_reset_links(app):
    app.config["DEBUG"] = True
    anon = app.test_client()
    csrf = extract_csrf(anon.get("/forgot-password").get_data(as_text=True))

    for privileged_user in ("organizer", "kiosk_a"):
        resp = anon.post(
            "/forgot-password",
            data={"csrf_token": csrf, "username": privileged_user},
        )
        assert resp.status_code == 200
        assert "/reset-password/" not in resp.get_data(as_text=True)


def test_authenticated_change_password_for_organizer_and_volunteer(app):
    # Unauthenticated access redirects to /login
    assert app.test_client().get("/change-password").status_code == 302

    for uname in ("organizer", "kiosk_a"):
        client = app.test_client()
        csrf = login_as(client, uname)

        # Wrong current password rejected (401)
        bad = client.post(
            "/change-password",
            data={
                "csrf_token": csrf,
                "current_password": "WrongPassword!",
                "new_password": "NewSecurePass!2026",
                "confirm_password": "NewSecurePass!2026",
            },
        )
        assert bad.status_code == 401

        # Correct current password updates password
        new_pw = f"UpdatedPass_{uname}!2026"
        ok = client.post(
            "/change-password",
            data={
                "csrf_token": csrf,
                "current_password": TEST_PASSWORD,
                "new_password": new_pw,
                "confirm_password": new_pw,
            },
            follow_redirects=True,
        )
        assert ok.status_code == 200
        assert "Password updated successfully" in ok.get_data(as_text=True)

        # Fresh login succeeds only with new password
        c_new = app.test_client()
        csrf_l = extract_csrf(c_new.get("/login").get_data(as_text=True))
        assert (
            c_new.post(
                "/login",
                data={"csrf_token": csrf_l, "username": uname, "password": TEST_PASSWORD},
            ).status_code
            == 401
        )
        assert (
            c_new.post(
                "/login",
                data={"csrf_token": csrf_l, "username": uname, "password": new_pw},
                follow_redirects=True,
            ).status_code
            == 200
        )
