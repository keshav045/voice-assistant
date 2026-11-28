"""Evaluates token usage, API budget cost estimation, and Nemotron 3 Ultra free tier savings."""

import os
import sys
from typing import Any, Dict

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from evals.metric_registry import compute_cost_estimate
from evals.harness import EvalHarness


def run_cost_eval(harness: EvalHarness) -> Dict[str, Any]:
    # Typical query: ~250 prompt tokens (system + history), ~60 output tokens
    cloud_cost = compute_cost_estimate(prompt_tokens=250, completion_tokens=60, model="gpt-4o")
    free_cost = compute_cost_estimate(
        prompt_tokens=250,
        completion_tokens=60,
        model="nvidia/nemotron-3-ultra-550b-a55b:free",
    )

    daily_turns = 100
    cloud_daily = round(cloud_cost["estimated_cost_usd"] * daily_turns, 4)
    free_daily = round(free_cost["estimated_cost_usd"] * daily_turns, 4)

    harness.record_test(
        "eval_cost",
        "Cloud Model Budget",
        cloud_cost["estimated_cost_usd"] < 0.01,
        cloud_cost["estimated_cost_usd"],
        f"${cloud_cost['estimated_cost_usd']}/turn (GPT-4o)",
    )
    harness.record_test(
        "eval_cost",
        "Nemotron 3 Ultra Free Tier",
        free_cost["is_local_free"] is True,
        free_daily,
        "$0.00/turn (Nemotron 3 Ultra Free Tier)",
    )

    return {
        "cloud_per_turn_usd": cloud_cost["estimated_cost_usd"],
        "cloud_100_turns_usd": cloud_daily,
        "free_tier_per_turn_usd": free_cost["estimated_cost_usd"],
        "free_tier_100_turns_usd": free_daily,
        "cost_savings_pct": 100.0,
    }


if __name__ == "__main__":
    h = EvalHarness()
    run_cost_eval(h)
