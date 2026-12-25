"""Turns every failure into a structured, recoverable tool error. Nothing internal leaks out."""

import functools
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar

from mcp_types import CallToolResult, TextContent, ToolAnnotations

from sav_mcp.errors import InternalError, SavError

logger = logging.getLogger("sav_mcp.tools")

P = ParamSpec("P")
R = TypeVar("R")

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
READ_ONLY_EXTERNAL = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)


def error_result(error: SavError) -> CallToolResult:
    """An is_error result whose only content is the JSON payload.

    Returned rather than raised: the SDK prefixes raised ToolError messages with text, and the
    payload should stay parseable.
    """
    return CallToolResult(content=[TextContent(type="text", text=error.to_json())], is_error=True)


def guarded(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R | CallToolResult]]:
    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R | CallToolResult:
        try:
            return await fn(*args, **kwargs)
        except SavError as exc:
            logger.info("%s refused: %s %s", fn.__name__, exc.code, exc.message)
            return error_result(exc)
        except Exception:
            error_id = uuid.uuid4().hex[:12]
            logger.exception("%s failed (error_id=%s)", fn.__name__, error_id)
            err = InternalError(
                "The server hit an unexpected error.",
                hint="Retry once. If it fails again, tell the user and quote the error_id.",
                error_id=error_id,
            )
            return error_result(err)

    return wrapper


def error_payload(text: str) -> dict[str, object] | None:
    """Parse a tool error back into its payload (used by tests and the client)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data.get("error") if isinstance(data, dict) else None
