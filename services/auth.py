"""Authentication and server-side RBAC enforcement helpers."""

from __future__ import annotations

from functools import wraps
from typing import Callable

from flask import abort, g, jsonify, redirect, request, session, url_for

from extensions import bcrypt, db
from models import User


def hash_password(raw_password: str) -> str:
    """Hash a plaintext password using bcrypt."""
    return bcrypt.generate_password_hash(raw_password).decode("utf-8")


def verify_password(password_hash: str, candidate: str) -> bool:
    """Verify a candidate password against its bcrypt hash."""
    if not password_hash or not candidate:
        return False
    return bcrypt.check_password_hash(password_hash, candidate)


def current_user() -> User | None:
    """Return the authenticated User for the current request, cached on flask.g."""
    if hasattr(g, "_current_user"):
        return g._current_user
    user_id = session.get("user_id")
    if not user_id:
        g._current_user = None
        return None
    user = db.session.get(User, user_id)
    if user is None or not user.is_active:
        session.clear()
        g._current_user = None
        return None
    g._current_user = user
    return user


def login_user(user: User) -> None:
    """Establish an authenticated server-side session."""
    session.clear()
    session["user_id"] = user.id
    session["role"] = user.role
    session["username"] = user.username
    session.permanent = True
    g._current_user = user


def logout_user() -> None:
    """Destroy the current user session."""
    session.clear()
    g._current_user = None


def _is_api_request() -> bool:
    return request.path.startswith("/api/") or (
        request.accept_mimetypes.best == "application/json"
        and not request.accept_mimetypes.accept_html
    )


def login_required(fn: Callable) -> Callable:
    """Ensure request comes from an authenticated user; never allow unauthenticated bypass."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            if _is_api_request():
                return jsonify({"error": "Authentication required", "code": "unauthorized"}), 401
            return redirect(url_for("auth.login", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def role_required(*allowed_roles: str) -> Callable:
    """Enforce server-side role authorization on views and API endpoints."""

    def decorator(fn: Callable) -> Callable:
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                if _is_api_request():
                    return jsonify({"error": "Authentication required", "code": "unauthorized"}), 401
                return redirect(url_for("auth.login", next=request.path))
            if user.role not in allowed_roles:
                if _is_api_request():
                    return (
                        jsonify(
                            {
                                "error": "Permission denied for role " + user.role,
                                "code": "forbidden",
                                "required_roles": list(allowed_roles),
                            }
                        ),
                        403,
                    )
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return decorator
