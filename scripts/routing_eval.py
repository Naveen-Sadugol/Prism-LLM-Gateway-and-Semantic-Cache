#!/usr/bin/env python3
"""Evaluate the offline auto-router against the supplied labeled cases."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from prism_gateway import classify_prompt


def main():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "routing_eval.jsonl")
    cases = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                cases.append(json.loads(line))
    results = []
    for case in cases:
        actual, reason = classify_prompt(case["prompt"])
        results.append({"id": case["id"], "expected": case["expected_tier"], "actual": actual, "correct": actual == case["expected_tier"], "reason": reason})
    correct = sum(row["correct"] for row in results)
    print(json.dumps({"total": len(results), "correct": correct, "accuracy": round(correct / len(results), 4), "cases": results}, indent=2))


if __name__ == "__main__":
    main()
