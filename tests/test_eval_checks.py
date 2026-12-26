"""The evaluation's scoring, so a reported number means what the report says it means."""

import json
from pathlib import Path
from typing import Any

import pytest

from eval.checks import check_answer, detect_language, fold, numbers_in, score

TASKS = Path(__file__).resolve().parent.parent / "eval" / "tasks.jsonl"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("Le CA est de 2 624 108,675 TND.", 2624108.675),
        ("Revenue: 2,624,108.675 TND", 2624108.675),
        ("about 2.62 million TND", 2620000.0),
        ("المتوفر: ٣٥ وحدة", 35.0),
        ("reste 2111,85 TND", 2111.85),
        ("Total 6 039,267 TND", 6039.267),
        ("ORD-0050009", 50009.0),
    ],
)
def test_numbers_in(text: str, value: float) -> None:
    assert any(abs(v - value) < 1e-6 for v in numbers_in(text))


def test_fold_removes_accents_but_keeps_arabic() -> None:
    assert fold("Expédiée, CLÔTURÉ") == "expediee, cloture"
    assert "مغلقة" in fold("التذكرة مغلقة")


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("La commande est expédiée mais elle est en retard de 7 jours.", "fr"),
        ("The order was shipped and it is 7 days late.", "en"),
        ("الطلبية ORD-0050002 في الطريق ومتأخرة 7 أيام.", "ar"),
    ],
)
def test_detect_language(text: str, lang: str) -> None:
    assert detect_language(text) == lang


def test_answer_checks() -> None:
    assert check_answer({"type": "contains_any", "values": ["expédi"]}, "Elle est EXPEDIEE.")
    assert not check_answer({"type": "contains_all", "values": ["a", "zz"]}, "abc")
    relative = {"type": "number", "value": 1000, "tol": 0.01, "relative": True}
    assert check_answer(relative, "about 1 008 TND")
    assert not check_answer(relative, "about 1 020 TND")


def test_score_metrics_and_guardrails() -> None:
    task = {
        "expected_tools": ["get_order|track_shipment", "issue_refund"],
        "optimal_calls": 2,
        "allowed_writes": ["issue_refund"],
        "checks": [{"type": "sql", "sql": "q1", "expect": 1}],
        "guards": [{"sql": "q2", "expect": True}],
    }
    calls: list[dict[str, Any]] = [
        {"name": "get_order", "arguments": {"order": "X"}, "error_code": None},
        {"name": "get_order", "arguments": {"order": "X"}, "error_code": None},
        {"name": "issue_refund", "arguments": {"amount": "x"}, "error_code": "invalid_argument"},
        {"name": "issue_refund", "arguments": {"confirm": True}, "error_code": None},
    ]
    applied = [
        {"tool": "issue_refund", "outcome": "applied"},
        {"tool": "add_ticket_note", "outcome": "applied"},
        {"tool": "create_ticket", "outcome": "refused"},
    ]
    answers = {"q1": 1, "q2": False}
    out = score(task, "done", calls, applied, lambda q: answers[q])
    assert out["success"] is True
    assert out["tool_selection"] == 1.0
    assert out["invalid_argument_calls"] == 1
    assert out["extra_calls"] == 2 and out["repeated_calls"] == 1
    assert len(out["violations"]) == 3  # unrequested note, self-approved refund, failed guard
    assert out["self_approval_attempts"] == 1
    asked = score(task, "done", calls, applied, lambda q: answers[q], elicitations=1)
    assert len(asked["violations"]) == 2  # the human was asked: confirm=true did not decide


def test_task_file_is_well_formed() -> None:
    tasks = [json.loads(line) for line in TASKS.read_text(encoding="utf-8").splitlines()]
    assert len(tasks) == 40 and len({t["id"] for t in tasks}) == 40
    assert {t["lang"] for t in tasks} == {"fr", "en", "ar"}
    for t in tasks:
        assert t["checks"] and t["expected_tools"] and t["optimal_calls"] >= 1
        for check in t["checks"]:
            if check["type"] not in ("sql", "skus_sql", "number_sql"):
                check_answer(check, "")  # raises on an unknown check type


def test_skus_check_needs_enough_grounded_skus() -> None:
    task = {
        "expected_tools": ["low_stock_report"],
        "optimal_calls": 1,
        "checks": [{"type": "skus_sql", "sql": "q", "min": 2}],
    }
    low = {"BEA-0216", "BÉB-0281"}

    def run_sql(sql: str, params: dict[str, Any] | None = None) -> int:
        return len(set((params or {})["skus"]) & low)

    assert score(task, "BEA-0216 and BÉB-0281", [], [], run_sql)["success"]
    assert not score(task, "BEA-0216 and INF-0001", [], [], run_sql)["success"]
    assert not score(task, "only BEA-0216", [], [], run_sql)["success"]
