"""User identity and opaque authentication-session persistence."""

from .models import AuthenticatedUser
from .repository import IdentityError, SQLiteIdentityRepository
from .service import AuthenticationError, IdentityService

__all__ = [
    "AuthenticatedUser",
    "AuthenticationError",
    "IdentityError",
    "IdentityService",
    "SQLiteIdentityRepository",
]
