"""Authentication policy over the SQLite identity repository."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from werkzeug.security import check_password_hash, generate_password_hash

from .models import AuthenticatedUser
from .repository import IdentityError, SQLiteIdentityRepository, generate_session_token


class AuthenticationError(ValueError):
    """Raised when credentials cannot be authenticated."""


class IdentityService:
    def __init__(self, repository: SQLiteIdentityRepository, *, session_hours: int) -> None:
        self.repository = repository
        self.session_hours = session_hours

    def login(self, email: str, password: str) -> tuple[AuthenticatedUser, str, str]:
        record = None
        if isinstance(email, str) and isinstance(password, str):
            try:
                record = self.repository.get_user_by_email(email)
            except IdentityError:
                pass
        if record is None or not check_password_hash(record["password_hash"], password):
            raise AuthenticationError("invalid email or password")

        session_token = generate_session_token()
        csrf_token = secrets.token_urlsafe(32)
        self.repository.create_session(
            record["user_id"],
            session_token,
            ttl_hours=self.session_hours,
            csrf_token=csrf_token,
        )
        user = self.repository.resolve_session(session_token)
        if user is None:  # Defensive: the session was just created.
            raise AuthenticationError("invalid email or password")
        return user, session_token, csrf_token

    def authenticate(self, session_token: str) -> AuthenticatedUser | None:
        try:
            return self.repository.resolve_session(session_token)
        except IdentityError:
            return None

    def logout(self, session_token: str) -> None:
        try:
            self.repository.revoke_session(session_token)
        except IdentityError:
            pass

    def verify_csrf(self, session_token: str, csrf_token: str) -> bool:
        try:
            expected_hash = self.repository.get_session_csrf_hash(session_token)
        except IdentityError:
            return False
        supplied_hash = hashlib.sha256(csrf_token.encode("utf-8")).hexdigest()
        return bool(expected_hash) and hmac.compare_digest(expected_hash, supplied_hash)

    def bootstrap_admin(
        self, email: str, password: str
    ) -> AuthenticatedUser | None:
        if not email or not password:
            return None
        try:
            existing = self.repository.get_user_by_email(email)
        except IdentityError:
            existing = None
        if existing is not None:
            return self.repository.ensure_user_role(existing["user_id"], "admin")
        try:
            return self.repository.create_user(
                email, generate_password_hash(password), {"admin"}
            )
        except IdentityError:
            existing = self.repository.get_user_by_email(email)
            if existing is None:
                raise
            return self.repository.ensure_user_role(existing["user_id"], "admin")
