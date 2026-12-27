"""LiteLLM client for the demo agent, built for free tiers.

- Requests per minute and per day: the RateLimiter vendored from Agentic Rag (SQLite, shared by
  every process, learns the provider's limit from 429 replies).
- Tokens per minute: a sliding window here, because on Gemma's free tier (16K tokens/min) the
  token budget, not the request count, is what runs out first.
- Retries on transient errors, honouring the provider's retry delay; a daily-quota 429 stops
  the run with QuotaError so an evaluation can resume tomorrow.
"""

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import litellm

from client.throttle import QuotaError, RateLimiter, parse_quota_error, pause

logger = logging.getLogger(__name__)
litellm.suppress_debug_info = True
logging.getLogger("LiteLLM").setLevel(logging.ERROR)

MAX_ATTEMPTS = 8  # free-tier Gemma often answers 503 'high demand' for a minute or two
TRANSIENT = (
    litellm.RateLimitError,
    litellm.ServiceUnavailableError,
    litellm.InternalServerError,
    litellm.APIConnectionError,
    litellm.Timeout,
)


# Gemini 3 Flash answers in seconds on the free tier; Gemma 4 (used for the evaluation) was
# mostly busy (503). Override with LLM_MODEL or --model.
DEFAULT_MODEL = "gemini/gemini-3-flash-preview"


@dataclass
class LLMSettings:
    model: str = field(default_factory=lambda: os.environ.get("LLM_MODEL", DEFAULT_MODEL))
    rpm: int = field(default_factory=lambda: int(os.environ.get("LLM_RPM", "30")))
    rpd: int = field(default_factory=lambda: int(os.environ.get("LLM_RPD", "14400")))
    tpm: int = field(default_factory=lambda: int(os.environ.get("LLM_TPM", "16000")))
    max_output_tokens: int = field(
        default_factory=lambda: int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "1024"))
    )
    temperature: float = 0.0
    timeout_s: float = 120.0
    cache_dir: Path = field(default_factory=lambda: Path(os.environ.get("LLM_CACHE_DIR", ".cache")))


@dataclass
class Usage:
    requests: int = 0  # every attempt sent, as the provider's quota counts them
    failed: int = 0  # attempts that ended in a transient error (503, timeout, 429)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    waited_s: float = 0.0

    def __iadd__(self, other: "Usage") -> "Usage":
        self.requests += other.requests
        self.failed += other.failed
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.waited_s += other.waited_s
        return self

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class TokenWindow:
    """Tokens used per model in the last minute, in SQLite so parallel processes share it."""

    def __init__(self, path: Path, per_minute: int) -> None:
        self.path = path
        self.per_minute = per_minute
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS tokens (id INTEGER PRIMARY KEY, model TEXT, "
                "at REAL, n INTEGER)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def reserve(self, model: str, estimate: int) -> tuple[float, int | None]:
        """(seconds to wait, None) or (0, row id of the reservation)."""
        if not self.per_minute:
            return 0.0, None
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("DELETE FROM tokens WHERE at < ?", (now - 120,))
                rows = db.execute(
                    "SELECT at, n FROM tokens WHERE model = ? AND at > ? ORDER BY at",
                    (model, now - 60),
                ).fetchall()
                used = sum(n for _, n in rows)
                if rows and used + estimate > self.per_minute:
                    # Wait until enough old usage leaves the window.
                    excess = used + estimate - self.per_minute
                    freed = 0
                    for at, n in rows:
                        freed += n
                        if freed >= excess:
                            return at + 60 - now + 0.5, None
                    return rows[-1][0] + 60 - now + 0.5, None
                cur = db.execute(
                    "INSERT INTO tokens (model, at, n) VALUES (?, ?, ?)", (model, now, estimate)
                )
                return 0.0, cur.lastrowid
            finally:
                db.execute("COMMIT")

    def settle(self, row: int | None, actual: int) -> None:
        if row is None:
            return
        with closing(self._connect()) as db:
            db.execute("UPDATE tokens SET n = ? WHERE id = ?", (actual, row))


def estimate_tokens(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, max_output: int
) -> int:
    """About 3.5 characters per token for mixed FR/EN/AR JSON, plus the output budget."""
    chars = len(json.dumps(messages, ensure_ascii=False)) + len(json.dumps(tools or []))
    return int(chars / 3.5) + max_output


class LLM:
    def __init__(self, settings: LLMSettings | None = None) -> None:
        self.settings = s = settings or LLMSettings()
        self.requests = RateLimiter(s.cache_dir / "rate_limit.sqlite", s.rpm, s.rpd)
        self.tokens = TokenWindow(s.cache_dir / "token_window.sqlite", s.tpm)

    def _params(self) -> dict[str, Any]:
        s = self.settings
        return {
            "model": s.model,
            "temperature": s.temperature,
            "max_tokens": s.max_output_tokens,
            "timeout": s.timeout_s,
            "num_retries": 0,
        }

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, Any], Usage]:
        """One assistant message (OpenAI format, may contain tool_calls) and its usage."""
        s = self.settings
        usage = Usage()
        estimate = estimate_tokens(messages, tools, s.max_output_tokens)
        kwargs: dict[str, Any] = {"messages": messages, **self._params()}
        if tools:
            kwargs["tools"] = tools
        for attempt in range(1, MAX_ATTEMPTS + 1):
            start = time.monotonic()
            await self.requests.acquire(s.model)
            while True:
                delay, row = self.tokens.reserve(s.model, estimate)
                if not delay:
                    break
                logger.info("Token budget: waiting %.0f s", delay)
                await pause(delay)
            usage.waited_s += time.monotonic() - start
            usage.requests += 1
            try:
                response: Any = await litellm.acompletion(**kwargs)
            except TRANSIENT as exc:
                self.tokens.settle(row, 0)  # a failed request uses no tokens
                usage.failed += 1
                backoff = min(2.0**attempt, 60.0)
                if isinstance(exc, litellm.RateLimitError):
                    quota = parse_quota_error(str(exc))
                    if quota.daily:
                        raise QuotaError(
                            f"{s.model}: daily quota reached ({quota.quota_id})"
                        ) from exc
                    if quota.per_minute_requests:
                        self.requests.learn(s.model, quota.per_minute_requests)
                    backoff = (quota.retry_after_s or backoff) + 1
                if attempt == MAX_ATTEMPTS:
                    raise
                logger.warning("%s: %s, retry in %.0f s", s.model, type(exc).__name__, backoff)
                await pause(backoff)
                usage.waited_s += backoff
                continue
            raw = getattr(response, "usage", None)
            usage.prompt_tokens += getattr(raw, "prompt_tokens", 0) or 0
            usage.completion_tokens += getattr(raw, "completion_tokens", 0) or 0
            self.tokens.settle(row, usage.prompt_tokens + usage.completion_tokens or estimate)
            message = response.choices[0].message
            out: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
            calls = getattr(message, "tool_calls", None) or []
            if calls:
                out["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.function.name, "arguments": c.function.arguments},
                    }
                    for c in calls
                ]
            return out, usage
        raise AssertionError("unreachable")
