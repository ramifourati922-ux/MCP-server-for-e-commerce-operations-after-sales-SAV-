"""The pipeline every write tool goes through.

1. The caller needs the `write` scope.
2. Applied writes are idempotent per (actor, tool, key): the same key with the same arguments
   returns the original result ("replayed"); with different arguments it is a conflict.
3. The planner checks the business rules inside the transaction, with the rows it reads locked,
   and describes the change. A dry run stops there and changes nothing.
4. The change, its idempotency record and an audit entry are committed together. Refusals and
   dry runs are audited too, in their own transaction.
"""

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sav_mcp.actor import Actor
from sav_mcp.db.models import AuditLog, IdempotencyRecord
from sav_mcp.db.session import session_scope
from sav_mcp.errors import Conflict, SavError
from sav_mcp.schemas import WriteResult

logger = logging.getLogger(__name__)

# Arguments that change how a call runs, not what it does.
CONTROL_ARGS = {"dry_run", "confirm", "idempotency_key"}


@dataclass
class Plan:
    summary: str
    changes: dict[str, Any]
    checks: list[str] = field(default_factory=list)
    # Writes the change and returns facts only known afterwards (new ids, numbers).
    apply: Callable[[AsyncSession], Awaitable[dict[str, Any]]] | None = None


Planner = Callable[[AsyncSession], Awaitable[Plan]]


def jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def request_hash(args: dict[str, Any]) -> str:
    material = {k: v for k, v in args.items() if k not in CONTROL_ARGS}
    encoded = json.dumps(material, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


async def _audit(
    actor: Actor,
    tool: str,
    args: dict[str, Any],
    *,
    dry_run: bool,
    outcome: str,
    key: str,
    detail: str | None = None,
    session: AsyncSession | None = None,
) -> None:
    entry = AuditLog(
        actor=actor.subject,
        role=actor.role,
        tool=tool,
        arguments=jsonable(args),
        dry_run=dry_run,
        outcome=outcome,
        detail=detail,
        idempotency_key=key,
    )
    if session is not None:
        session.add(entry)
        return
    async with session_scope() as s:
        s.add(entry)


async def _stored(
    session: AsyncSession, actor: Actor, tool: str, key: str
) -> IdempotencyRecord | None:
    return await session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.actor == actor.subject,
            IdempotencyRecord.tool == tool,
            IdempotencyRecord.key == key,
        )
    )


def _replay(record: IdempotencyRecord, digest: str, key: str) -> WriteResult:
    if record.request_hash != digest:
        raise Conflict(
            f"The idempotency key '{key}' was already used for a different request.",
            hint="Use a new idempotency_key for a new action; reuse a key only to retry the "
            "exact same call.",
        )
    return WriteResult.model_validate({**record.response, "status": "replayed"})


async def execute(
    tool: str,
    actor: Actor,
    args: dict[str, Any],
    planner: Planner,
    *,
    dry_run: bool,
    key: str,
) -> WriteResult:
    actor.require("write")
    digest = request_hash(args)
    try:
        async with session_scope() as s:
            if not dry_run:
                # Calls with the same key queue here, so the second one sees the first's record
                # instead of racing it through the business rules.
                await s.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                    {"k": f"{actor.subject}|{tool}|{key}"},
                )
                record = await _stored(s, actor, tool, key)
                if record is not None:
                    result = _replay(record, digest, key)
                    await _audit(
                        actor, tool, args, dry_run=False, outcome="replayed", key=key, session=s
                    )
                    return result
            plan = await planner(s)
            changes = dict(plan.changes)
            if dry_run:
                status = "previewed"
            else:
                assert plan.apply is not None, f"{tool} has no apply step"
                changes |= await plan.apply(s)
                status = "applied"
            result = WriteResult(
                tool=tool,
                status=status,
                dry_run=dry_run,
                summary=plan.summary,
                changes=jsonable(changes),
                checks=plan.checks,
                idempotency_key=key,
            )
            if not dry_run:
                s.add(
                    IdempotencyRecord(
                        actor=actor.subject,
                        tool=tool,
                        key=key,
                        request_hash=digest,
                        response=result.model_dump(mode="json"),
                    )
                )
                await s.flush()
            await _audit(
                actor,
                tool,
                args,
                dry_run=dry_run,
                outcome=status,
                key=key,
                detail=plan.summary,
                session=s,
            )
        return result
    except SavError as exc:
        await _audit(
            actor,
            tool,
            args,
            dry_run=dry_run,
            outcome="refused",
            key=key,
            detail=f"{exc.code}: {exc.message}",
        )
        raise
    except IntegrityError:
        # Safety net behind the advisory lock: the other call committed first.
        async with session_scope() as s:
            record = await _stored(s, actor, tool, key)
        if record is None:
            raise
        result = _replay(record, digest, key)
        await _audit(actor, tool, args, dry_run=False, outcome="replayed", key=key)
        return result
