"""User identity and opaque authentication-session persistence."""

from .models import AuthenticatedUser
from .repository import IdentityError, SQLiteIdentityRepository
from .service import AuthenticationError, AuthenticationRateLimitError, IdentityService

__all__ = [
    "AuthenticatedUser",
    "AuthenticationError",
    "AuthenticationRateLimitError",
    "IdentityError",
    "IdentityService",
    "SQLiteIdentityRepository",
]
