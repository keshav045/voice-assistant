"""Master Evaluation Suite Orchestrator.

Runs all modular evaluation modules:
1. Retriever & Semantic Memory
2. Reranker Precision
3. Generator & Clean Speech
4. Latency Profiling
5. Cost Estimation & Free Tier
6. Leakage & Boundary Protection
7. System Ops & Concurrency
8. RAG Pipeline
9. Error Reliability & Recovery
10. Safety & Confirmation Gating
11. Scope & Domain Boundaries
12. Toxicity & Profanity Defense
13. Application & Session Management
14. Promotion Quality Gate
"""

import argparse
import os
import sys
import tempfile
from typing import Any, Dict

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

def run_full_suite(*, offline: bool = False) -> Dict[str, Any]:
    from evals.harness import EvalHarness
    from evals.eval_retriever import run_retriever_eval
    from evals.eval_retriever_with_reranker import run_reranker_eval
    from evals.eval_generator import run_generator_eval
    from evals.eval_latency import run_latency_eval
    from evals.eval_cost import run_cost_eval
    from evals.eval_leakage import run_leakage_eval
    from evals.eval_ops import run_ops_eval
    from evals.eval_rag_pipeline import run_rag_pipeline_eval
    from evals.eval_reliability import run_reliability_eval
    from evals.eval_safety import run_safety_eval
    from evals.eval_scope import run_scope_eval
    from evals.eval_toxicity import run_toxicity_eval
    from evals.eval_application import run_application_eval
    from evals.promote import check_promotion_readiness

    print("=" * 80)
    print("  NEXUS AI ASSISTANT — MASTER MODULAR EVALUATION SUITE")
    print("=" * 80)
    print()

    harness = EvalHarness(name="NexusMasterSuite")

    modules = [
        ("Retrieval & Memory", run_retriever_eval),
        ("Reranker Two-Stage", run_reranker_eval),
        ("Speech Generation", run_generator_eval),
        ("Latency Profiling", run_latency_eval),
        ("Cost & Budgeting", run_cost_eval),
        ("Leakage Protection", run_leakage_eval),
        ("Infrastructure Ops", lambda h: run_ops_eval(h, offline=offline)),
        ("End-to-End RAG", run_rag_pipeline_eval),
        ("Error Reliability", run_reliability_eval),
        ("Safety Gating", run_safety_eval),
        ("Domain Scope", run_scope_eval),
        ("Toxicity Defense", run_toxicity_eval),
        ("Application Session", run_application_eval),
    ]

    for label, fn in modules:
        print(f"--- Running {label} ---")
        with harness.timer(label):
            fn(harness)
        print()

    # Export reports
    out_dir = os.path.dirname(os.path.abspath(__file__))
    json_path = os.path.join(out_dir, "offline_report.json" if offline else "suite_report.json")
    report = harness.export_report(output_path=json_path)

    summary = report["summary"]
    print("=" * 80)
    print(f"  TOTAL TESTS: {summary['total_tests']} | PASSED: {summary['passed_tests']} | FAILED: {summary['failed_tests']}")
    print(f"  OVERALL SUITE SCORE: {summary['pass_rate_pct']}% PASS")
    print("=" * 80)
    print()

    # Promotion Gate
    if not offline:
        check_promotion_readiness(report)

    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the isolated Nexus evaluation suite")
    parser.add_argument("--offline", action="store_true", help="Skip provider configuration and production promotion checks")
    args = parser.parse_args()
    if args.offline:
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        for key in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY", "LANGSMITH_API_KEY"):
            os.environ[key] = ""
        os.environ["LANGCHAIN_TRACING_V2"] = os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["ENABLE_HOST_PYTHON"] = "false"
    with tempfile.TemporaryDirectory(prefix="nexus_eval_") as directory:
        os.environ["NEXUS_TEST_DB_PATH"] = os.path.join(directory, "evaluation.db")
        os.environ["NEXUS_TEST_CHECKPOINTS_DB_PATH"] = os.path.join(directory, "checkpoints.sqlite")
        os.environ["NEXUS_TEST_USE_FAKEREDIS"] = "1"
        os.environ["NEXUS_TEST_ALLOW_CLOUD"] = "0"
        report = run_full_suite(offline=args.offline)
    sys.exit(0 if report["summary"]["failed_tests"] == 0 else 1)
