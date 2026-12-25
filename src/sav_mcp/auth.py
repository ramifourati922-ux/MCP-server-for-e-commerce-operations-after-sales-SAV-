"""Bearer tokens for HTTP mode.

Tokens are random strings issued with `sav-mcp tokens create`; only their SHA-256 is stored.
Each token has a role that maps to scopes: viewer=read, agent=read+write,
admin=read+write+admin. The SDK turns this verifier into the spec's behaviour: 401 with a
WWW-Authenticate challenge pointing at the protected-resource metadata (RFC 9728), and 403
insufficient_scope.

An OAuth authorization server is deliberately out of scope: tokens are provisioned out of band,
which every MCP client supports through a static Authorization header.
"""

import hashlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mcp.server.auth.provider import AccessToken

from sav_mcp.actor import SCOPES_BY_ROLE
from sav_mcp.config import Role

logger = logging.getLogger(__name__)
TOKEN_PREFIX = "sav_"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class TokenEntry:
    sha256: str
    subject: str
    role: Role


def load_tokens(path: Path) -> list[TokenEntry]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [TokenEntry(t["sha256"], t["subject"], t["role"]) for t in data.get("tokens", [])]


def create_token(path: Path, subject: str, role: Role) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"tokens": []}
    data["tokens"] = [t for t in data["tokens"] if t["subject"] != subject]
    data["tokens"].append(
        {
            "sha256": token_hash(token),
            "subject": subject,
            "role": role,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
    )
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return token


class StaticTokenVerifier:
    """Implements the SDK's TokenVerifier protocol. Re-reads the file when it changes."""

    def __init__(self, path: Path, resource: str) -> None:
        self.path = path
        self.resource = resource
        self._mtime: float | None = None
        self._tokens: list[TokenEntry] = []

    def _entries(self) -> list[TokenEntry]:
        mtime = self.path.stat().st_mtime if self.path.exists() else None
        if mtime != self._mtime:
            self._tokens = load_tokens(self.path)
            self._mtime = mtime
            logger.info("Loaded %d token(s) from %s", len(self._tokens), self.path)
        return self._tokens

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = token_hash(token)
        match = None
        for entry in self._entries():
            # Compare every entry in constant time; do not stop early.
            if hmac.compare_digest(entry.sha256, digest):
                match = entry
        if match is None:
            return None
        return AccessToken(
            token=digest,  # the hash: the raw token is not kept in memory longer than needed
            client_id=match.subject,
            subject=match.subject,
            scopes=sorted(SCOPES_BY_ROLE[match.role]),
            resource=self.resource,
        )
