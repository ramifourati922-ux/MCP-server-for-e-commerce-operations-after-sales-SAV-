"""Errors a model can act on.

Every tool failure reaches the client as `isError: true` with a JSON payload:
`{"error": {"code", "message", "hint", "retryable", "details"}}`. The hint says what to do next
(fix an argument, call another tool, ask the human). Stack traces stay in the server log.
"""

import json
from decimal import Decimal
from typing import Any


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


class SavError(Exception):
    code = "error"
    retryable = False

    def __init__(self, message: str, *, hint: str | None = None, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details = details

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.hint:
            error["hint"] = self.hint
        if self.details:
            error["details"] = self.details
        return {"error": error}

    def to_json(self) -> str:
        return json.dumps(self.payload(), ensure_ascii=False, default=_json_default)


class NotFound(SavError):
    code = "not_found"


class InvalidArgument(SavError):
    code = "invalid_argument"


class BusinessRuleViolation(SavError):
    """The request is well formed but the policy forbids it. Retrying will not help."""

    code = "business_rule_violation"


class PermissionDenied(SavError):
    code = "permission_denied"


class Conflict(SavError):
    code = "conflict"


class ConfirmationRequired(SavError):
    code = "confirmation_required"


class Unavailable(SavError):
    code = "unavailable"
    retryable = True


class InternalError(SavError):
    code = "internal_error"
    retryable = True
