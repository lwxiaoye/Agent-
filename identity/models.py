"""Identity value objects."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    email: str
    roles: frozenset[str]

    def has_role(self, role: str) -> bool:
        return role in self.roles
