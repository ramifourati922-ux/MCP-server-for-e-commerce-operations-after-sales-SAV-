"""Role-based tool visibility, and uniform error payloads.

A viewer never sees write tools in tools/list, and calling one anyway is refused before it runs.
The same check runs for stdio (role from SAV_STDIO_ROLE) and HTTP (role from the token scopes).

Argument validation happens in the SDK before our code runs, and its message is pydantic text.
It is rewritten into the same JSON error payload as every other tool failure.
"""

import re
from typing import Any

from mcp.server import MethodHandler, MethodMiddleware
from mcp.server.context import ServerRequestContext
from mcp_types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    Result,
    TextContent,
)

from sav_mcp.actor import current_actor
from sav_mcp.errors import InvalidArgument, PermissionDenied

_PREFIX = re.compile(r"^Error executing tool [\w-]+: ")
_DOCS_LINK = re.compile(r"\s*For further information visit \S+")


def _normalize_error(result: CallToolResult) -> CallToolResult:
    if not result.is_error or len(result.content) != 1:
        return result
    block = result.content[0]
    if not isinstance(block, TextContent) or block.text.startswith("{"):
        return result
    message = _DOCS_LINK.sub("", _PREFIX.sub("", block.text)).strip()
    error = InvalidArgument(
        message, hint="Fix the arguments to match the tool's input schema, then call it again."
    )
    return CallToolResult(content=[TextContent(type="text", text=error.to_json())], is_error=True)


class ScopeMiddleware(MethodMiddleware):
    def __init__(self, tool_scopes: dict[str, str]) -> None:
        self.tool_scopes = tool_scopes

    def allowed(self, name: str) -> bool:
        # Unknown tools default to "admin" so a tool registered without a scope stays hidden.
        return current_actor().can(self.tool_scopes.get(name, "admin"))

    async def on_list_tools(
        self,
        ctx: ServerRequestContext[Any],
        params: PaginatedRequestParams,
        call_next: MethodHandler[PaginatedRequestParams, ListToolsResult],
    ) -> ListToolsResult:
        result = await call_next(ctx, params)
        result.tools = [t for t in result.tools if self.allowed(t.name)]
        return result

    async def on_call_tool(
        self,
        ctx: ServerRequestContext[Any],
        params: CallToolRequestParams,
        call_next: MethodHandler[CallToolRequestParams, Result],
    ) -> Result:
        if params.name in self.tool_scopes and not self.allowed(params.name):
            scope = self.tool_scopes[params.name]
            error = PermissionDenied(
                f"The tool '{params.name}' needs the '{scope}' scope, which your token lacks.",
                hint="Do not retry. Tell the user that a person with write access must do it.",
            )
            return CallToolResult(
                content=[TextContent(type="text", text=error.to_json())], is_error=True
            )
        result = await call_next(ctx, params)
        return _normalize_error(result) if isinstance(result, CallToolResult) else result
