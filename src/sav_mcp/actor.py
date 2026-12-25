"""Who is calling, and what they may do.

HTTP: from the verified bearer token. stdio: the process owner chose a role with SAV_STDIO_ROLE.
"""

from dataclasses import dataclass
from decimal import Decimal

from mcp.server.auth.middleware.auth_context import get_access_token

from sav_mcp.config import Role, get_settings
from sav_mcp.errors import PermissionDenied

SCOPES_BY_ROLE: dict[Role, frozenset[str]] = {
    "viewer": frozenset({"read"}),
    "agent": frozenset({"read", "write"}),
    "admin": frozenset({"read", "write", "admin"}),
}


def role_for_scopes(scopes: frozenset[str]) -> Role:
    if "admin" in scopes:
        return "admin"
    if "write" in scopes:
        return "agent"
    return "viewer"


@dataclass(frozen=True)
class Actor:
    subject: str
    scopes: frozenset[str]

    @property
    def role(self) -> Role:
        return role_for_scopes(self.scopes)

    def can(self, scope: str) -> bool:
        return scope in self.scopes

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise PermissionDenied(
                f"This action needs the '{scope}' scope; your role is '{self.role}'.",
                hint="Do not retry. Tell the user that a person with more rights must do it.",
            )

    @property
    def refund_limit(self) -> Decimal:
        settings = get_settings()
        if self.can("admin"):
            return settings.refund_limit_admin
        return settings.refund_limit_agent if self.can("write") else Decimal(0)


_token_required = False


def require_token(required: bool = True) -> None:
    """Called by the HTTP app: from then on, no token means no access (never the stdio role).

    Process-wide on purpose: a process serves one transport. Tests switch it back.
    """
    global _token_required
    _token_required = required


def current_actor() -> Actor:
    token = get_access_token()
    if token is not None:
        return Actor(subject=token.subject or token.client_id, scopes=frozenset(token.scopes))
    if _token_required:
        return Actor(subject="anonymous", scopes=frozenset())
    settings = get_settings()
    return Actor(subject=settings.stdio_subject, scopes=SCOPES_BY_ROLE[settings.stdio_role])
