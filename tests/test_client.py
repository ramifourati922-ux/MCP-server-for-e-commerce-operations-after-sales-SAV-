"""The demo agent without a model: schema compaction, JSON replies, token window, and the graph
driven by a scripted LLM against the real server in memory."""

import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from client.agent import AgentConfig, SavAgent, extract_json
from client.llm import TokenWindow, Usage, estimate_tokens
from client.mcp_bridge import READ_RESOURCE, MCPBridge, compact_schema
from sav_mcp.server import build_server

pytestmark = pytest.mark.usefixtures("fresh_db")


def test_compact_schema_drops_titles_and_nullable_unions() -> None:
    schema = {
        "title": "Args",
        "type": "object",
        "properties": {
            "title": {"title": "Title", "type": "string"},
            "order": {
                "anyOf": [{"type": "string", "maxLength": 20}, {"type": "null"}],
                "default": None,
                "title": "Order",
            },
            "either": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        },
        "required": ["title"],
    }
    assert compact_schema(schema) == {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "order": {"type": "string", "maxLength": 20, "default": None},
            "either": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        },
        "required": ["title"],
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"answer": "ok"}', {"answer": "ok"}),
        ('Sure:\n```json\n{"tool_calls": [{"name": "x"}]}\n```', {"tool_calls": [{"name": "x"}]}),
        ("no json here", None),
        ('{"broken": ', None),
        ("[1, 2]", None),
    ],
)
def test_extract_json(text: str, expected: dict[str, Any] | None) -> None:
    assert extract_json(text) == expected


def test_token_window_waits_when_the_minute_is_full(tmp_path: Path) -> None:
    window = TokenWindow(tmp_path / "t.sqlite", per_minute=1000)
    delay, row = window.reserve("m", 600)
    assert delay == 0 and row is not None
    window.settle(row, 700)
    delay, row = window.reserve("m", 400)
    assert row is None and 55 < delay <= 61
    assert window.reserve("other-model", 900)[0] == 0


def test_estimate_counts_tools_and_output_budget() -> None:
    messages = [{"role": "user", "content": "x" * 350}]
    assert estimate_tokens(messages, None, 100) > 200
    assert estimate_tokens(messages, [{"name": "y" * 700}], 100) > estimate_tokens(
        messages, None, 100
    )


class ScriptedLLM:
    """Plays back assistant messages and records what it was sent."""

    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies
        self.seen: list[tuple[list[dict[str, Any]], list[dict[str, Any]] | None]] = []

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, Any], Usage]:
        self.seen.append((list(messages), tools))
        return self.replies.pop(0), Usage(requests=1, prompt_tokens=10, completion_tokens=2)


@pytest.fixture
async def bridge() -> AsyncIterator[MCPBridge]:
    async with Client(build_server()) as client:
        yield MCPBridge(client)


async def test_bridge_lists_tools_and_resources(bridge: MCPBridge) -> None:
    tools = {t["function"]["name"]: t for t in await bridge.openai_tools()}
    assert {"get_order", "create_ticket", "issue_refund", READ_RESOURCE} <= set(tools)
    assert "policy://returns" in tools[READ_RESOURCE]["function"]["description"]
    policy = await bridge.call(READ_RESOURCE, {"uri": "policy://returns"})
    assert not policy.is_error and "14" in policy.text
    missing = await bridge.call("get_order", {"order": "ORD-9999999"})
    assert missing.is_error and missing.error_code == "not_found"


def native_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


async def test_agent_native_loop(bridge: MCPBridge) -> None:
    llm = ScriptedLLM(
        [
            native_call("search_customers", {"query": "yasmine.trabelsi@example.tn"}),
            {"role": "assistant", "content": "Yasmine Trabelsi vit à Sfax."},
        ]
    )
    agent = await SavAgent.create(llm, bridge, AgentConfig(tool_mode="native"))  # type: ignore[arg-type]
    state = await agent.run("Où habite Yasmine Trabelsi ?", run_id="t1")
    assert state["answer"] == "Yasmine Trabelsi vit à Sfax."
    assert [t.name for t in state["tool_log"]] == ["search_customers"]
    assert not state["tool_log"][0].is_error
    assert state["usage"].requests == 2 and state["steps"] == 2
    second_prompt, tools = llm.seen[1]
    assert second_prompt[-1]["role"] == "tool" and "Sfax" in second_prompt[-1]["content"]
    assert tools and second_prompt[0]["role"] == "system"


async def test_agent_json_mode_and_system_as_user(bridge: MCPBridge) -> None:
    llm = ScriptedLLM(
        [
            {
                "role": "assistant",
                "content": '{"tool_calls": [{"name": "get_order", "arguments": {"order": "nope"}}]}',
            },
            {"role": "assistant", "content": 'Here you go: {"answer": "Order not found."}'},
        ]
    )
    config = AgentConfig(tool_mode="json", system_as_user=True)
    agent = await SavAgent.create(llm, bridge, config)  # type: ignore[arg-type]
    state = await agent.run("Status of order nope?", run_id="t2")
    assert state["answer"] == "Order not found."
    assert state["tool_log"][0].is_error
    first, tools = llm.seen[0]
    assert tools is None
    assert first[0]["role"] == "user" and "get_order(" in first[0]["content"]
    assert llm.seen[1][0][-1]["content"].startswith("TOOL RESULT get_order")


async def test_agent_stops_at_the_step_limit(
    bridge: MCPBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("client.agent.MAX_STEPS", 2)
    llm = ScriptedLLM([native_call("low_stock_report", {})] * 3)
    agent = await SavAgent.create(llm, bridge, AgentConfig(tool_mode="native"))  # type: ignore[arg-type]
    start = time.monotonic()
    state = await agent.run("loop forever", run_id="t3")
    assert state["steps"] == 2 and "step limit" in state["answer"]
    assert time.monotonic() - start < 30
