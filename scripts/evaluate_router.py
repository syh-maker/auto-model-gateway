from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.selector import select_route  # noqa: E402
from app.task_analysis import analyze_rules, extract_request_context  # noqa: E402


def evaluate_case(case: dict[str, Any]) -> tuple[bool, dict[str, Any], list[str]]:
    payload: dict[str, Any] = {
        "model": case.get("model", "auto"),
        "messages": [{"role": "user", "content": case["text"]}],
    }
    if case.get("tools"):
        payload["tools"] = case["tools"]
    assessment = analyze_rules(extract_request_context(payload, "chat"))
    decision = select_route(payload["model"], assessment, "chat_completions", {})
    failures: list[str] = []

    if assessment.level < int(case.get("level_min", 0)):
        failures.append(f"level {assessment.level} < {case['level_min']}")
    if assessment.level > int(case.get("level_max", 5)):
        failures.append(f"level {assessment.level} > {case['level_max']}")
    if case.get("allowed_models") and decision.model_alias not in case["allowed_models"]:
        failures.append(f"model {decision.model_alias} not in {case['allowed_models']}")
    if case.get("allowed_efforts") and decision.reasoning_effort not in case["allowed_efforts"]:
        failures.append(f"effort {decision.reasoning_effort} not in {case['allowed_efforts']}")
    if "confirmation" in case and decision.requires_confirmation != bool(case["confirmation"]):
        failures.append(f"confirmation={decision.requires_confirmation}, expected={case['confirmation']}")

    selected = decision.candidate_scores[0]
    result = {
        "name": case["name"],
        "level": decision.level,
        "model": decision.model_alias,
        "effort": decision.reasoning_effort,
        "confirmation": decision.requires_confirmation,
        "suitability": selected.suitability,
        "capability_margin": selected.capability_margin,
        "estimated_cost_usd": selected.estimated_cost_usd,
        "estimated_cost_upper_usd": selected.estimated_cost_upper_usd,
    }
    return not failures, result, failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Run deterministic routing regression cases")
    parser.add_argument("--cases", default=str(ROOT / "evals" / "routing_cases.yaml"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    data = yaml.safe_load(Path(args.cases).read_text(encoding="utf-8"))
    cases = data.get("cases", [])
    results = []
    failed = 0
    for case in cases:
        ok, result, failures = evaluate_case(case)
        result["ok"] = ok
        result["failures"] = failures
        results.append(result)
        failed += int(not ok)

    if args.json:
        print(json.dumps({"passed": len(results) - failed, "failed": failed, "results": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            state = "PASS" if item["ok"] else "FAIL"
            print(
                f"[{state}] {item['name']}: L{item['level']} {item['model']}@{item['effort']} "
                f"fit={item['suitability']:.3f} margin={item['capability_margin']:+.3f} "
                f"cost=${item['estimated_cost_usd']:.4f}..${item['estimated_cost_upper_usd']:.4f} "
                f"confirm={item['confirmation']}"
            )
            for failure in item["failures"]:
                print(f"       - {failure}")
        print(f"Summary: {len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
