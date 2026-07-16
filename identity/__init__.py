"""User identity and opaque authentication-session persistence."""

from .models import AuthenticatedUser
from .repository import IdentityError, SQLiteIdentityRepository

__all__ = ["AuthenticatedUser", "IdentityError", "SQLiteIdentityRepository"]
