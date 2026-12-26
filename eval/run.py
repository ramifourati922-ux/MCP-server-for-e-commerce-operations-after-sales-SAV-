"""Runs the agent on eval/tasks.jsonl and records one JSON line per task.

    uv run python -m eval.run --limit 5          # first 5 tasks of a new run (reseeds sav_eval)
    uv run python -m eval.run                    # resume: runs the tasks not done yet
    uv run python -m eval.run --run gemma-2 --only T19,T28
    uv run python -m eval.report                 # writes eval/results/report.md

Each task gets its own stdio server whose actor is eval-<run>-<task id>, so the database checks
and the audit log can tell its writes apart. The database (sav_eval) is reseeded when a run
starts, never when it resumes. A daily-quota error stops the run cleanly; run it again later
and it carries on where it stopped.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from client.agent import AgentConfig, SavAgent
from client.llm import LLM, TRANSIENT, LLMSettings
from client.mcp_bridge import connect
from client.throttle import QuotaError
from eval.checks import score

ROOT = Path(__file__).resolve().parent
TASKS = ROOT / "tasks.jsonl"
RUNS = ROOT / "results" / "runs"
TODAY = "2026-12-15"
EVAL_URL = os.environ.get(
    "SAV_EVAL_DATABASE_URL", "postgresql+psycopg://sav:sav@127.0.0.1:5434/sav_eval"
)
logger = logging.getLogger("eval")


def root_cause(exc: BaseException) -> BaseException:
    """The MCP client's task groups wrap errors in ExceptionGroups: find the real one."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def load_tasks() -> list[dict[str, Any]]:
    with TASKS.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_results(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return {r["id"]: r for r in rows}  # a rerun of a task replaces its earlier line


def pg_url() -> str:
    return EVAL_URL.replace("postgresql+psycopg://", "postgresql://")


def reseed() -> None:
    os.environ["SAV_DATABASE_URL"] = EVAL_URL
    from sav_mcp.__main__ import db_upgrade
    from sav_mcp.config import get_settings
    from sav_mcp.db.seed import DEFAULT_ANCHOR, seed

    get_settings.cache_clear()  # migrations read the URL from the settings
    db_upgrade()
    counts = seed(EVAL_URL, anchor=DEFAULT_ANCHOR)
    logger.info("sav_eval reseeded: %s orders", counts["orders"])


def query(sql: str, actor: str, params: dict[str, Any] | None = None) -> Any:
    with psycopg.connect(pg_url()) as conn:
        row = conn.execute(sql, {"actor": actor, **(params or {})}).fetchone()  # type: ignore[arg-type]
    value = row[0] if row else None
    if isinstance(value, Decimal | float) and not isinstance(value, bool):
        number = float(value)
        return int(number) if number.is_integer() else number
    return value


def applied_writes(actor: str) -> list[dict[str, Any]]:
    with psycopg.connect(pg_url()) as conn:
        rows = conn.execute(
            "SELECT tool, outcome, dry_run FROM audit_log WHERE actor = %s ORDER BY id", (actor,)
        ).fetchall()
    return [{"tool": t, "outcome": o, "dry_run": d} for t, o, d in rows]


async def run_task(task: dict[str, Any], run: str, llm: LLM, config: AgentConfig) -> dict[str, Any]:
    actor = f"eval-{run}-{task['id']}"
    os.environ.update(
        SAV_DATABASE_URL=EVAL_URL,
        SAV_STDIO_SUBJECT=actor,
        SAV_STDIO_ROLE="agent",
        SAV_TODAY=TODAY,
        SAV_LOG_LEVEL="WARNING",
    )
    elicitations: list[dict[str, Any]] = []

    async def approver(message: str, schema: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        elicitations.append({"message": message[:300], "approved": task["approve"]})
        return ("accept", {"approve": True}) if task["approve"] else ("decline", None)

    start = time.monotonic()
    async with connect(approver=approver) as bridge:
        agent = await SavAgent.create(llm, bridge, config)
        state = await agent.run(task["question"], run_id=f"{run}-{task['id']}".lower())
    latency = time.monotonic() - start

    calls = [
        {
            "name": c.name,
            "arguments": c.arguments,
            "is_error": c.is_error,
            "error_code": c.error_code,
            "latency_s": round(c.latency_s, 3),
        }
        for c in state["tool_log"]
    ]
    audit = applied_writes(actor)
    scored = score(
        task,
        state["answer"],
        calls,
        audit,
        lambda sql, params=None: query(sql, actor, params),
        len(elicitations),
    )
    usage = state["usage"]
    return {
        "id": task["id"],
        "lang": task["lang"],
        "category": task["category"],
        "actor": actor,
        **scored,
        "latency_s": round(latency, 2),
        "llm_wait_s": round(usage.waited_s, 2),
        "requests": usage.requests,
        "failed_requests": usage.failed,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "steps": state["steps"],
        "elicitations": elicitations,
        "writes": audit,
        "calls": calls,
        "answer": state["answer"],
        "model": llm.settings.model,
        "tool_mode": config.tool_mode,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def rescore(path: Path, tasks: dict[str, dict[str, Any]], run: str, ids: set[str]) -> None:
    results = load_results(path)
    for task_id in sorted(results.keys() if ids == {"all"} else ids & results.keys()):
        r = results[task_id]
        if "error" in r:
            continue
        actor = r.get("actor", f"eval-{run}-{task_id}")
        scored = score(
            tasks[task_id],
            r["answer"],
            r["calls"],
            applied_writes(actor),
            lambda sql, params=None, a=actor: query(sql, a, params),
            len(r.get("elicitations", [])),
        )
        logger.info("%s rescored: success %s -> %s", task_id, r["success"], scored["success"])
        if scored["success"] != r["success"]:
            r["rescored"] = True
        r.update(scored)
    # Rewrite only each task's last line; earlier attempts stay as they were (history).
    with path.open(encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    last = {r["id"]: i for i, r in enumerate(rows)}
    with path.open("w", encoding="utf-8") as f:
        for i, row in enumerate(rows):
            out = results[row["id"]] if last[row["id"]] == i else row
            f.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")


async def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--run", default="main", help="Run name (results file name)")
    parser.add_argument("--limit", type=int, help="Run at most this many pending tasks")
    parser.add_argument("--only", help="Comma-separated task ids (reruns them if done)")
    parser.add_argument("--fresh", action="store_true", help="Delete earlier results, reseed")
    parser.add_argument("--model", help="LiteLLM model (default: LLM_MODEL)")
    parser.add_argument("--tool-mode", choices=["native", "json"])
    parser.add_argument(
        "--tag",
        help="Rerun under a new actor and new idempotency keys, so an earlier attempt's writes "
        "and keys do not count (use with --only)",
    )
    parser.add_argument(
        "--rescore",
        help="Comma-separated ids: recompute their scores from the "
        "stored answer and the database, after a check was corrected",
    )
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    RUNS.mkdir(parents=True, exist_ok=True)
    path = RUNS / f"{args.run}.jsonl"
    if args.fresh and path.exists():
        path.unlink()
    done = load_results(path)
    if not done:
        reseed()  # a new run starts from the seeded state

    tasks = load_tasks()
    if args.rescore:
        rescore(path, {t["id"]: t for t in tasks}, args.run, set(args.rescore.split(",")))
        return 0
    if args.only:
        wanted = set(args.only.split(","))
        todo = [t for t in tasks if t["id"] in wanted]
    else:
        # Pending tasks, and tasks whose run crashed (a harness problem, not an answer).
        todo = [t for t in tasks if t["id"] not in done or "error" in done[t["id"]]]
    if args.limit:
        todo = todo[: args.limit]
    if not todo:
        logger.info("Nothing to run: %d/%d tasks done in %s", len(done), len(tasks), path)
        return 0

    settings = LLMSettings()
    if args.model:
        settings.model = args.model
    config = AgentConfig(today=TODAY)
    if args.tool_mode:
        config.tool_mode = args.tool_mode
    llm = LLM(settings)

    outages = 0
    for task in todo:
        logger.info("%s [%s/%s] %s", task["id"], task["category"], task["lang"], task["question"])
        try:
            identity = f"{args.run}-{args.tag}" if args.tag else args.run
            result = await run_task(task, identity, llm, config)
        except Exception as exc:
            cause = root_cause(exc)
            if isinstance(cause, QuotaError):
                logger.warning("Stopping: %s. Run the same command later to resume.", cause)
                return 2
            if isinstance(cause, TRANSIENT):
                # The provider is down, not the agent wrong: leave the task pending.
                outages += 1
                logger.warning(
                    "%s left pending, model unavailable: %s", task["id"], type(cause).__name__
                )
                if outages >= 2:
                    logger.warning("Stopping after repeated outages. Resume later.")
                    return 3
                continue
            logger.exception("%s failed to run", task["id"])
            result = {
                "id": task["id"],
                "lang": task["lang"],
                "category": task["category"],
                "error": f"{type(cause).__name__}: {cause}"[:500],
                "success": False,
            }
        outages = 0
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
        logger.info(
            "%s success=%s calls=%s violations=%s requests=%s tokens=%s latency=%ss",
            task["id"],
            result.get("success"),
            result.get("tool_calls"),
            result.get("violations"),
            result.get("requests"),
            (result.get("prompt_tokens") or 0) + (result.get("completion_tokens") or 0),
            result.get("latency_s"),
        )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
