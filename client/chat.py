"""Terminal chat with the SAV agent.

    python -m client.chat                          # launches the server over stdio
    python -m client.chat --http http://127.0.0.1:8100/mcp --token-file my.token

Commands: /tools, /prompt <name> [arg=value ...], /usage, /reset, /quit.
When the server asks for approval (e.g. a refund), you answer here: that is MCP elicitation.
"""

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from client.agent import AgentConfig, SavAgent
from client.llm import LLM, LLMSettings, Usage
from client.mcp_bridge import connect
from client.throttle import QuotaError


async def ask_human(message: str, schema: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    print(f"\n[server asks] {message}")
    answer = await asyncio.to_thread(input, "Approve? [y/N] ")
    if answer.strip().lower() in ("y", "yes", "o", "oui", "نعم"):
        return "accept", {"approve": True}
    return "decline", None


def parse_prompt_args(parts: list[str]) -> dict[str, str]:
    args = {}
    for part in parts:
        key, _, value = part.partition("=")
        args[key] = value
    return args


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--http", help="Streamable HTTP endpoint; default is stdio")
    parser.add_argument("--token-file", type=Path, help="File holding the bearer token")
    parser.add_argument("--model", help="LiteLLM model (default: LLM_MODEL or gemma-4-31b-it)")
    parser.add_argument("--tool-mode", choices=["native", "json"], help="Tool-calling mode")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, stream=sys.stderr)

    settings = LLMSettings()
    if args.model:
        settings.model = args.model
    config = AgentConfig()
    if args.tool_mode:
        config.tool_mode = args.tool_mode
    llm = LLM(settings)
    total = Usage()
    history: list[dict[str, Any]] = []

    async with connect(args.http, args.token_file, approver=ask_human) as bridge:
        agent = await SavAgent.create(llm, bridge, config)
        print(
            f"SAV agent ready: {settings.model}, {len(agent.tools)} tools, "
            f"tool mode {config.tool_mode}. /quit to leave."
        )
        while True:
            try:
                line = (await asyncio.to_thread(input, "\nyou> ")).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line == "/quit":
                break
            if line == "/tools":
                print("\n".join(t["function"]["name"] for t in agent.tools))
                continue
            if line == "/usage":
                print(json.dumps(total.__dict__, indent=1))
                continue
            if line == "/reset":
                history = []
                continue
            try:
                if line.startswith("/prompt "):
                    name, *rest = line.split()[1:]
                    line = await bridge.prompt(name, parse_prompt_args(rest))
                    print(f"[prompt {name}: {len(line)} chars sent to the model]")
                state = await agent.run(line, history)
            except QuotaError as exc:
                print(f"[quota] {exc}. Try again later.")
                continue
            except Exception as exc:  # keep the chat alive on one bad turn
                print(f"[error] {type(exc).__name__}: {exc}")
                continue
            total += state["usage"]
            for call in state["tool_log"]:
                status = f"error {call.error_code}" if call.is_error else "ok"
                print(
                    f"  · {call.name}({json.dumps(call.arguments, ensure_ascii=False)}) -> {status}"
                )
            print(f"\nagent> {state['answer']}")
            print(f"  [{state['usage'].requests} requests, {state['usage'].total_tokens} tokens]")
            # Keep the user turn and the final answer, not the tool traffic, to save tokens.
            history += [
                {"role": "user", "content": line},
                {"role": "assistant", "content": state["answer"]},
            ]


if __name__ == "__main__":
    asyncio.run(main())
