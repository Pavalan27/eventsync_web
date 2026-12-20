"""Authentication, self-signup, and password reset routes for EventSync."""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta
from urllib.parse import urlparse

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from extensions import db
from models import PasswordResetToken, User, utc_now
from services.audit import record_audit
from services.auth import (
    current_user,
    hash_password,
    login_required,
    login_user,
    logout_user,
    verify_password,
)

auth_bp = Blueprint("auth", __name__)

_USERNAME_RE = re.compile(r"^[a-z0-9_-]{3,40}$")
_STUDENT_ID_RE = re.compile(r"^\d{9}$")


def _safe_next_url(target: str | None) -> str:
    if not target:
        return url_for("main.dashboard")
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/"):
        return url_for("main.dashboard")
    return target


def _hash_reset_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_password_reset_token(user: User, ttl_minutes: int = 10) -> str:
    """Create a single-use, short-lived password reset token for the given user."""
    now = utc_now()
    # Invalidate prior unused tokens for this user
    prior_tokens = PasswordResetToken.query.filter_by(user_id=user.id, used_at=None).all()
    for pt in prior_tokens:
        pt.used_at = now

    raw_token = secrets.token_urlsafe(32)
    prt = PasswordResetToken(
        user_id=user.id,
        token_hash=_hash_reset_token(raw_token),
        expires_at=now + timedelta(minutes=ttl_minutes),
        created_at=now,
    )
    db.session.add(prt)
    return raw_token


@auth_bp.route("/")
def index():
    if current_user() is not None:
        return redirect(url_for("main.dashboard"))
    return redirect(url_for("auth.login"))


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user() is not None:
        return redirect(url_for("main.dashboard"))

    next_url = _safe_next_url(request.args.get("next") or request.form.get("next"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""

        user = User.query.filter_by(username=username).first()
        if user is None or not user.is_active or not verify_password(user.password_hash, password):
            record_audit(
                action="user_login",
                actor=None,
                actor_override=(username or "unknown", "unknown"),
                entity_type="auth",
                entity_id=username or "unknown",
                old_state=None,
                new_state=None,
                result="rejected",
                reason="Invalid credentials or inactive account",
            )
            db.session.commit()
            flash("Invalid username or password.", "danger")
            return render_template("login.html", next_url=next_url), 401

        login_user(user)
        record_audit(
            action="user_login",
            actor=user,
            entity_type="auth",
            entity_id=user.username,
            old_state=None,
            new_state={"role": user.role},
            result="accepted",
            reason="Authenticated session started",
        )
        db.session.commit()
        flash(f"Signed in as {user.display_name} ({user.role}).", "success")

        if request.args.get("next") or request.form.get("next"):
            return redirect(next_url)
        if user.role == "volunteer":
            return redirect(url_for("main.kiosk"))
        if user.role == "participant":
            return redirect(url_for("main.participant_portal"))
        return redirect(url_for("main.dashboard"))

    return render_template("login.html", next_url=next_url)


@auth_bp.route("/signup", methods=["GET", "POST"])
def signup():
    if current_user() is not None:
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        # Guard against privilege escalation via form tampering
        requested_role = (request.form.get("role") or "participant").strip().lower()
        username = (request.form.get("username") or "").strip().lower()
        student_id = (request.form.get("synthetic_student_id") or "").strip()
        department = (request.form.get("department") or "CSE").strip().upper()
        batch = (request.form.get("batch") or "2026").strip()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        form_data = {
            "username": username,
            "synthetic_student_id": student_id,
            "department": department,
            "batch": batch,
        }

        if requested_role != "participant":
            record_audit(
                action="user_signup",
                actor=None,
                actor_override=(username or "anonymous", "anonymous"),
                entity_type="auth",
                entity_id=username or "unknown",
                old_state=None,
                new_state={"attempted_role": requested_role},
                result="rejected",
                reason="Public self-signup is restricted to participant role",
            )
            db.session.commit()
            flash("Self-signup is restricted to Participant accounts only.", "danger")
            return render_template("signup.html", form_data=form_data), 403

        if not _USERNAME_RE.match(username):
            flash("Username must be 3-40 characters (lowercase letters, digits, _ or -).", "danger")
            return render_template("signup.html", form_data=form_data), 400

        if not _STUDENT_ID_RE.match(student_id):
            flash("Student ID must be exactly 9 numeric digits (e.g. 202600105).", "danger")
            return render_template("signup.html", form_data=form_data), 400

        if len(password) < 8:
            flash("Password must be at least 8 characters long.", "danger")
            return render_template("signup.html", form_data=form_data), 400

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return render_template("signup.html", form_data=form_data), 400

        if User.query.filter_by(username=username).first() is not None:
            record_audit(
                action="user_signup",
                actor=None,
                actor_override=(username, "anonymous"),
                entity_type="auth",
                entity_id=username,
                old_state=None,
                new_state=None,
                result="rejected",
                reason="Username already registered",
            )
            db.session.commit()
            flash("That username is already taken.", "danger")
            return render_template("signup.html", form_data=form_data), 409

        if User.query.filter_by(synthetic_student_id=student_id).first() is not None:
            record_audit(
                action="user_signup",
                actor=None,
                actor_override=(username, "anonymous"),
                entity_type="auth",
                entity_id=student_id,
                old_state=None,
                new_state=None,
                result="rejected",
                reason="Student ID already registered",
            )
            db.session.commit()
            flash("That 9-digit Student ID is already registered.", "danger")
            return render_template("signup.html", form_data=form_data), 409

        user = User(
            username=username,
            password_hash=hash_password(password),
            role="participant",
            display_name=f"ID {student_id}",
            synthetic_student_id=student_id,
            department=department[:40] or "CSE",
            batch=batch[:20] or "2026",
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()

        record_audit(
            action="user_signup",
            actor=user,
            entity_type="user",
            entity_id=user.username,
            old_state=None,
            new_state={
                "username": user.username,
                "role": user.role,
                "synthetic_student_id": user.synthetic_student_id,
            },
            result="accepted",
            reason="Self-registered participant account",
        )
        db.session.commit()

        login_user(user)
        flash("Account created! You can now generate your short-lived check-in pass.", "success")
        return redirect(url_for("main.participant_portal"))

    return render_template("signup.html", form_data={})


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if current_user() is not None:
        return redirect(url_for("main.dashboard"))

    dev_reset_url = None
    submitted = False

    if request.method == "POST":
        submitted = True
        username = (request.form.get("username") or "").strip().lower()
        user = User.query.filter_by(username=username).first()

        if user is not None and user.is_active:
            if user.role == "participant":
                raw_token = create_password_reset_token(user, ttl_minutes=10)
                record_audit(
                    action="password_reset_requested",
                    actor=user,
                    entity_type="auth",
                    entity_id=user.username,
                    old_state=None,
                    new_state={"ttl_minutes": 10},
                    result="accepted",
                    reason="Issued single-use 10-minute password reset token",
                )
                db.session.commit()
                if current_app.config.get("DEBUG"):
                    dev_reset_url = url_for("auth.reset_password", token=raw_token)
            else:
                # Never expose self-service reset links for privileged organizer/volunteer roles
                record_audit(
                    action="password_reset_requested",
                    actor=None,
                    actor_override=(user.username, user.role),
                    entity_type="auth",
                    entity_id=user.username,
                    old_state=None,
                    new_state=None,
                    result="rejected",
                    reason="Public reset blocked for privileged role; use organizer desk or CLI",
                )
                db.session.commit()
        else:
            record_audit(
                action="password_reset_requested",
                actor=None,
                actor_override=(username or "unknown", "unknown"),
                entity_type="auth",
                entity_id=username or "unknown",
                old_state=None,
                new_state=None,
                result="rejected",
                reason="Password reset requested for unknown or inactive username",
            )
            db.session.commit()

        flash(
            "If that active account exists, a 10-minute single-use password reset link has been created. "
            "In production, contact your workshop organizer desk for your reset link.",
            "info",
        )

    return render_template(
        "forgot_password.html",
        submitted=submitted,
        dev_reset_url=dev_reset_url,
    )


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token: str):
    if current_user() is not None:
        return redirect(url_for("main.dashboard"))

    token_hash = _hash_reset_token(token)
    prt = PasswordResetToken.query.filter_by(token_hash=token_hash).first()
    now = utc_now()

    if prt is None or prt.used_at is not None or now >= prt.expires_at:
        return (
            render_template(
                "reset_password.html",
                token_valid=False,
                error_message="This password reset link is invalid, expired, or has already been used.",
            ),
            400,
        )

    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if len(password) < 8:
            flash("New password must be at least 8 characters long.", "danger")
            return render_template("reset_password.html", token_valid=True, token=token), 400

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return render_template("reset_password.html", token_valid=True, token=token), 400

        user = prt.user
        user.password_hash = hash_password(password)
        prt.used_at = now

        record_audit(
            action="password_reset_completed",
            actor=user,
            entity_type="auth",
            entity_id=user.username,
            old_state={"password_updated": False},
            new_state={"password_updated": True},
            result="accepted",
            reason="Password updated using valid single-use reset token",
        )
        db.session.commit()

        flash("Your password has been updated. Please sign in with your new password.", "success")
        return redirect(url_for("auth.login"))

    return render_template("reset_password.html", token_valid=True, token=token)


@auth_bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    user = current_user()
    if request.method == "POST":
        current_pw = request.form.get("current_password") or ""
        new_pw = request.form.get("new_password") or ""
        confirm_pw = request.form.get("confirm_password") or ""

        if not verify_password(user.password_hash, current_pw):
            record_audit(
                action="password_changed",
                actor=user,
                entity_type="auth",
                entity_id=user.username,
                old_state=None,
                new_state=None,
                result="rejected",
                reason="Incorrect current password provided",
            )
            db.session.commit()
            flash("Current password is incorrect.", "danger")
            return render_template("change_password.html"), 401

        if len(new_pw) < 8:
            flash("New password must be at least 8 characters long.", "danger")
            return render_template("change_password.html"), 400

        if new_pw != confirm_pw:
            flash("New passwords do not match.", "danger")
            return render_template("change_password.html"), 400

        user.password_hash = hash_password(new_pw)
        record_audit(
            action="password_changed",
            actor=user,
            entity_type="auth",
            entity_id=user.username,
            old_state={"password_updated": False},
            new_state={"password_updated": True},
            result="accepted",
            reason="Authenticated user updated their own password",
        )
        db.session.commit()
        flash("Password updated successfully.", "success")
        return redirect(url_for("main.dashboard"))

    return render_template("change_password.html")


@auth_bp.route("/logout", methods=["POST"])
def logout():
    user = current_user()
    if user is not None:
        record_audit(
            action="user_logout",
            actor=user,
            entity_type="auth",
            entity_id=user.username,
            old_state={"role": user.role},
            new_state=None,
            result="accepted",
            reason="User signed out",
        )
        db.session.commit()
    logout_user()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))
