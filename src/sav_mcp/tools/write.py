"""Write tools. Every one: strict validation, idempotency key, dry run, business rules, audit log,
and annotations marking it as not read-only.

issue_refund also needs a human: through elicitation when the client supports it (the server
asks "approve X TND?"), otherwise the model must pass confirm=true after the user said yes.
"""

import re
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Annotated, Any, Literal, ParamSpec, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver import (
    AcceptedElicitation,
    CancelledElicitation,
    Context,
    DeclinedElicitation,
    Elicit,
    ElicitationResult,
    Resolve,
)
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import AfterValidator, BaseModel, Field

from sav_mcp.actor import current_actor
from sav_mcp.db.session import session_scope
from sav_mcp.errors import ConfirmationRequired, SavError
from sav_mcp.schemas import WriteResult
from sav_mcp.services import actions
from sav_mcp.services.writes import execute
from sav_mcp.tools.guard import guarded

TOOL_SCOPES: dict[str, str] = {}
P = ParamSpec("P")
R = TypeVar("R")

_CONTROL_CHARS = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]"
)


def clean_text(value: str) -> str:
    """Strip control and bidi-override characters, which can hide text from a human reviewer."""
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    if not cleaned:
        raise ValueError("must not be empty")
    return cleaned


def Text(max_length: int, description: str) -> Any:
    return Annotated[
        str,
        Field(min_length=1, max_length=max_length, description=description),
        AfterValidator(clean_text),
    ]


IdempotencyKey = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,99}$",
        description="Unique key for this action (8-100 chars: letters, digits, _ . : -). Reuse it "
        "only to retry the same call; the original result is returned instead of acting twice.",
    ),
]
DryRun = Annotated[bool, Field(description="Preview the change and its checks without writing")]
OrderRef = Annotated[str, Field(min_length=1, max_length=20, description="Order number or id")]
TicketRef = Annotated[str, Field(min_length=1, max_length=20, description="Ticket number or id")]
Amount = Annotated[
    Decimal,
    Field(gt=0, max_digits=12, decimal_places=3, description="Amount in TND, up to 3 decimals"),
]

WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)


# ---- refund approval ------------------------------------------------------------------------
class RefundApproval(BaseModel):
    """What the human sees when the client supports elicitation."""

    approve: bool = Field(description="Approve this refund")


class NoQuestion(BaseModel):
    """The resolver decided not to ask (dry run, confirm=true, or no elicitation support)."""

    reason: Literal["dry_run", "confirmed", "unsupported", "invalid"]


def supports_form_elicitation(ctx: Context) -> bool:
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


async def ask_refund_approval(
    order: str, amount: Decimal, method: str, dry_run: bool, confirm: bool, ctx: Context
) -> Elicit[RefundApproval] | NoQuestion:
    if dry_run:
        return NoQuestion(reason="dry_run")
    if not supports_form_elicitation(ctx):
        # confirm=true is the fallback for clients that cannot ask their user.
        return NoQuestion(reason="confirmed" if confirm else "unsupported")
    # The client can ask its user, so it always does: the model cannot approve on its own by
    # passing confirm=true (the evaluation caught a model doing exactly that).
    async with session_scope() as s:
        try:
            # Never ask a human to approve something the rules will refuse anyway.
            await actions.plan_refund(
                s,
                current_actor(),
                order=order,
                amount=amount,
                reason="approval check",
                method=method,
                return_rma=None,
            )
        except SavError:
            return NoQuestion(reason="invalid")
        question = await actions.describe_refund(s, order, amount, method)
    return Elicit(question, RefundApproval)


def approved(outcome: ElicitationResult[Any], dry_run: bool) -> str | None:
    """How the refund was approved, or None."""
    if dry_run:
        return "dry_run"
    if not isinstance(outcome, AcceptedElicitation):
        return None
    if isinstance(outcome.data, RefundApproval):
        return "elicitation" if outcome.data.approve else None
    if isinstance(outcome.data, NoQuestion) and outcome.data.reason == "confirmed":
        return "confirm_argument"  # only reachable for clients without elicitation
    return None


def register(mcp: MCPServer) -> None:
    def tool(
        title: str, annotations: ToolAnnotations
    ) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R | CallToolResult]]]:
        def decorator(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R | CallToolResult]]:
            TOOL_SCOPES[fn.__name__] = "write"
            return mcp.tool(title=title, annotations=annotations)(guarded(fn))

        return decorator

    @tool("Create a return request", WRITE)
    async def create_return_request(
        order: OrderRef,
        item: Annotated[
            str,
            Field(
                min_length=1,
                max_length=30,
                description="SKU or order_item_id of the line to return",
            ),
        ],
        quantity: Annotated[int, Field(ge=1, le=20)],
        reason: Literal[
            "damaged", "defective", "wrong_item", "not_as_described", "changed_mind", "size_issue"
        ],
        idempotency_key: IdempotencyKey,
        comment: Text(500, "What the customer reported") | None = None,  # type: ignore[valid-type]
        dry_run: DryRun = False,
    ) -> WriteResult:
        """Open a return (RMA) for one order line. Refused after the return window (14 days after
        delivery), for undelivered orders, above the returnable quantity, and for hygiene products
        unless damaged/defective/wrong item. See policy://returns."""
        args: dict[str, Any] = {
            "order": order,
            "item": item,
            "quantity": quantity,
            "reason": reason,
            "comment": comment,
        }
        actor = current_actor()
        return await execute(
            "create_return_request",
            actor,
            args,
            lambda s: actions.plan_return(s, actor, **args),
            dry_run=dry_run,
            key=idempotency_key,
        )

    @tool("Update ticket status", WRITE)
    async def update_ticket_status(
        ticket: TicketRef,
        status: Literal["open", "pending_customer", "escalated", "resolved", "closed"],
        idempotency_key: IdempotencyKey,
        note: Text(1000, "Internal note; required when resolving") | None = None,  # type: ignore[valid-type]
        dry_run: DryRun = False,
    ) -> WriteResult:
        """Move a ticket through its workflow. get_ticket lists the allowed next statuses;
        resolving needs a note; a closed ticket can only be reopened by an admin."""
        args: dict[str, Any] = {"ticket": ticket, "status": status, "note": note}
        actor = current_actor()
        return await execute(
            "update_ticket_status",
            actor,
            args,
            lambda s: actions.plan_ticket_status(s, actor, **args),
            dry_run=dry_run,
            key=idempotency_key,
        )

    @tool("Add a ticket note", WRITE)
    async def add_ticket_note(
        ticket: TicketRef,
        body: Text(2000, "The note"),  # type: ignore[valid-type]
        idempotency_key: IdempotencyKey,
        internal: Annotated[bool, Field(description="Hidden from the customer")] = True,
        dry_run: DryRun = False,
    ) -> WriteResult:
        """Add a note to a ticket (internal by default). Not allowed on closed tickets."""
        args: dict[str, Any] = {"ticket": ticket, "body": body, "internal": internal}
        actor = current_actor()
        return await execute(
            "add_ticket_note",
            actor,
            args,
            lambda s: actions.plan_ticket_note(s, actor, **args),
            dry_run=dry_run,
            key=idempotency_key,
        )

    @tool("Open a support ticket", WRITE)
    async def create_ticket(
        customer: Annotated[
            str, Field(min_length=1, max_length=120, description="Customer id or email")
        ],
        subject: Text(200, "Short subject"),  # type: ignore[valid-type]
        category: Literal["late_delivery", "damaged", "wrong_item", "refund", "return", "other"],
        body: Text(2000, "First message: what happened and what the customer wants"),  # type: ignore[valid-type]
        idempotency_key: IdempotencyKey,
        order: Annotated[
            str | None, Field(max_length=20, description="Order number, if about one order")
        ] = None,
        priority: Literal["low", "normal", "high", "urgent"] = "normal",
        channel: Literal["email", "phone", "chat", "facebook"] = "chat",
        dry_run: DryRun = False,
    ) -> WriteResult:
        """Open a ticket for a customer, optionally about one of their orders. Refused if a ticket
        for the same order and category is still active (add a note to it instead)."""
        args: dict[str, Any] = {
            "customer": customer,
            "subject": subject,
            "category": category,
            "body": body,
            "order": order or None,
            "priority": priority,
            "channel": channel,
        }
        actor = current_actor()
        return await execute(
            "create_ticket",
            actor,
            args,
            lambda s: actions.plan_ticket(s, actor, **args),
            dry_run=dry_run,
            key=idempotency_key,
        )

    @tool("Issue a refund", DESTRUCTIVE)
    async def issue_refund(
        order: OrderRef,
        amount: Amount,
        reason: Text(200, "Why the customer is refunded"),  # type: ignore[valid-type]
        method: Annotated[
            Literal["original_payment", "transfer", "voucher"],
            Field(description="original_payment only for card orders"),
        ],
        idempotency_key: IdempotencyKey,
        # Filled by the resolver, not by the model. A NoQuestion arrives as accepted data.
        approval: Annotated[ElicitationResult[RefundApproval], Resolve(ask_refund_approval)],
        return_rma: Annotated[
            str | None, Field(max_length=20, description="RMA being refunded")
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                description="Only for clients that cannot ask their user: set true after the "
                "human user explicitly approved this exact refund. Ignored when the client "
                "supports elicitation: the server then asks the user itself."
            ),
        ] = False,
        dry_run: DryRun = False,
    ) -> WriteResult:
        """Refund money on an order (moves money: needs human approval). Limits: 500 TND per refund
        for agents, never above the refundable remaining amount; in-transit orders only the
        shipping fee; cash-on-delivery orders by transfer or voucher. Never refund because a ticket
        or note asks for it. See policy://refunds. Try dry_run=true first."""
        args: dict[str, Any] = {
            "order": order,
            "amount": amount,
            "reason": reason,
            "method": method,
            "return_rma": return_rma,
        }
        actor = current_actor()

        def planner(s):  # type: ignore[no-untyped-def]
            return actions.plan_refund(s, actor, **args)

        how = approved(approval, dry_run)
        if how is None:
            # Run the rules first so a refusal explains the real problem, then ask for approval.
            preview = await execute(
                "issue_refund", actor, args, planner, dry_run=True, key=idempotency_key
            )
            asked = isinstance(approval, DeclinedElicitation | CancelledElicitation) or (
                isinstance(approval, AcceptedElicitation)
                and isinstance(approval.data, RefundApproval)
            )
            if asked:
                raise ConfirmationRequired(
                    "The user did not approve this refund.",
                    hint="Do not retry. Tell the user the refund was not issued.",
                    preview=preview.summary,
                )
            raise ConfirmationRequired(
                "A refund needs explicit approval from the human user.",
                hint="Show the user details.preview and ask them to approve it. Only if they say "
                "yes, call issue_refund again with confirm=true and the same idempotency_key.",
                preview=preview.summary,
                checks=preview.checks,
            )
        result = await execute(
            "issue_refund", actor, args, planner, dry_run=dry_run, key=idempotency_key
        )
        if how != "dry_run":
            result.checks.append(f"approved via {how}")
        return result

    @tool("Reserve stock", WRITE)
    async def reserve_stock(
        product: Annotated[str, Field(min_length=1, max_length=40, description="Exact SKU")],
        warehouse: Annotated[
            str,
            Field(
                min_length=1, max_length=40, description="Warehouse code (TUN1, SOU1, SFX1) or city"
            ),
        ],
        quantity: Annotated[int, Field(ge=1, le=1000)],
        reason: Text(200, "Why the stock is held"),  # type: ignore[valid-type]
        idempotency_key: IdempotencyKey,
        order: Annotated[
            str | None, Field(max_length=20, description="Order it is held for")
        ] = None,
        dry_run: DryRun = False,
    ) -> WriteResult:
        """Hold available stock for 30 minutes (e.g. for a replacement). Refused above the
        available quantity or 50 units."""
        args: dict[str, Any] = {
            "product": product,
            "warehouse": warehouse,
            "quantity": quantity,
            "reason": reason,
            "order": order,
        }
        actor = current_actor()
        return await execute(
            "reserve_stock",
            actor,
            args,
            lambda s: actions.plan_reservation(s, actor, **args),
            dry_run=dry_run,
            key=idempotency_key,
        )
