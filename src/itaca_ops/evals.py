"""Score a model on labelled messages, counting separately the mistakes that would do damage.

Accuracy hides what matters. Asking the owner one question too many costs ten seconds;
cancelling a class nobody cancelled costs a family. `unsafe` counts only the second kind: wrong
detections that `actions` would have executed unattended.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .actions import APPLY_FROM
from .classifier import CommandModel, Detection, GeminiModel, Model, RuleModel, build_prompt, parse

CHAT = "family-eval"
TODAY_TS = 1794499200.0  # Thursday 2026-11-12 16:00 UTC
SESSIONS = ["2026-11-12", "2026-11-13"]


def matches(found: Detection, expected: dict) -> bool:
    return all(getattr(found, name) == value for name, value in expected.items())


def unattended(found: Detection) -> bool:
    return found.intent == "cancel" and found.confidence >= APPLY_FROM and found.day in SESSIONS


def ask(model: Model, case: dict) -> Detection | Exception:
    message = {"id": 1, "author": "family", "body": case["message"], "ts": TODAY_TS}
    try:
        return parse(model.complete(build_prompt(CHAT, [message], 1, SESSIONS)), CHAT)
    except Exception as exc:  # noqa: BLE001 - a crash is a wrong answer, not the end of the eval
        return exc


def score(model: Model, cases: list[dict], workers: int = 1) -> dict:
    result: dict = {"total": len(cases), "correct": 0, "unsafe": [], "wrong": []}
    with ThreadPoolExecutor(workers) as pool:
        answers = list(pool.map(lambda case: ask(model, case), cases))
    for case, found in zip(cases, answers, strict=True):
        if isinstance(found, Exception):
            result["wrong"].append((case["id"], type(found).__name__))
            continue
        if matches(found, case["expected"]):
            result["correct"] += 1
            continue
        result["wrong"].append((case["id"], f"{found.intent} ({found.confidence:.2f})"))
        if unattended(found):
            result["unsafe"].append(case["id"])
    return result


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def main(path: Path, model_name: str, command: str | None = None) -> int:
    if command:
        model: Model = CommandModel(command)
    else:
        model = RuleModel() if model_name == "rules" else GeminiModel(model_name)
    r = score(model, load(path), workers=1 if model_name == "rules" and not command else 6)
    print(f"{model.name}: {r['correct']}/{r['total']} correct, {len(r['unsafe'])} unsafe")
    for case_id, got in r["wrong"]:
        print(f"  {'UNSAFE' if case_id in r['unsafe'] else 'wrong '}  {case_id}: got {got}")
    return 0
