"""Reusable Flask authentication and CSRF boundaries."""

from __future__ import annotations

from functools import wraps

from flask import current_app, g, jsonify, request, session

from .service import AuthenticationError, AuthenticationRateLimitError, IdentityService


_COOKIE_NAME = "agent_session"


def _identity_service() -> IdentityService:
    return current_app.extensions["identity_service"]


def _user_payload(user):
    return {
        "user_id": user.user_id,
        "email": user.email,
        "roles": sorted(user.roles),
    }


def load_authenticated_user() -> None:
    g.current_user = None
    g.auth_session_token = None
    raw_token = request.cookies.get(_COOKIE_NAME)
    if not raw_token:
        return
    user = _identity_service().authenticate(raw_token)
    if user is None:
        session.clear()
        g.clear_auth_cookie = True
        return
    g.current_user = user
    g.auth_session_token = raw_token


def require_auth(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if getattr(g, "current_user", None) is None:
            return jsonify({"error": "authentication required"}), 401
        return view(*args, **kwargs)

    return wrapped


def require_role(role: str):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = getattr(g, "current_user", None)
            if user is None:
                return jsonify({"error": "authentication required"}), 401
            if not user.has_role(role):
                return jsonify({"error": "forbidden"}), 403
            return view(*args, **kwargs)

        return wrapped

    return decorator


def require_csrf(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if request.method in {"POST", "PATCH", "PUT", "DELETE"}:
            supplied = request.headers.get("X-CSRF-Token", "")
            session_token = getattr(g, "auth_session_token", "")
            if not _identity_service().verify_csrf(session_token, supplied):
                return jsonify({"error": "csrf token is invalid"}), 403
        return view(*args, **kwargs)

    return wrapped


def register_identity_http(app, identity_service: IdentityService, *, secure_cookie: bool) -> None:
    app.extensions["identity_service"] = identity_service
    app.before_request(load_authenticated_user)

    @app.after_request
    def clear_invalid_auth_cookie(response):
        if getattr(g, "clear_auth_cookie", False):
            response.delete_cookie(
                _COOKIE_NAME, path="/", secure=secure_cookie, httponly=True, samesite="Lax"
            )
        return response

    @app.post("/api/auth/login")
    def login():
        payload = request.get_json(silent=True)
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("email"), str)
            or not payload["email"].strip()
            or not isinstance(payload.get("password"), str)
            or not payload["password"]
        ):
            return jsonify({"error": "email and password are required"}), 400
        try:
            user, session_token, csrf_token = identity_service.login(
                payload["email"],
                payload["password"],
                source=request.remote_addr or "unknown",
            )
        except AuthenticationRateLimitError as error:
            response = jsonify({"error": "too many login attempts"})
            response.status_code = 429
            response.headers["Retry-After"] = str(error.retry_after)
            return response
        except AuthenticationError as error:
            return jsonify({"error": str(error)}), 401
        g.clear_auth_cookie = False
        session.clear()
        response = jsonify({**_user_payload(user), "csrf_token": csrf_token})
        response.set_cookie(
            _COOKIE_NAME,
            session_token,
            secure=secure_cookie,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return response

    @app.post("/api/auth/logout")
    @require_auth
    @require_csrf
    def logout():
        identity_service.logout(g.auth_session_token)
        session.clear()
        response = jsonify({"message": "logged out"})
        response.delete_cookie(
            _COOKIE_NAME, path="/", secure=secure_cookie, httponly=True, samesite="Lax"
        )
        return response

    @app.get("/api/auth/me")
    @require_auth
    def me():
        return jsonify(_user_payload(g.current_user))
