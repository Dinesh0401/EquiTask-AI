"""Run the full Stage 4 experiment study.

Runs all baselines across all scenario variations and seeds, performs
independent constraint audits, ablation studies, sensitivity analysis,
fairness-efficiency tradeoff curves, timeout analysis, and failure-case
reporting, and persists every artifact as JSON under simulations/results/.

Run with::

    $env:PYTHONPATH="backend"; python simulations/run_study.py

No superiority is claimed; output is purely descriptive.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

# Make the project root importable when run as a plain script.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from simulations.experiment import ExperimentRunner  # noqa: E402
from simulations.generator import generate_scenario, scenario_to_allocation_problem  # noqa: E402
from simulations.scenarios import SCENARIO_PRESETS, scenario_kwargs  # noqa: E402
from simulations.statistics import (  # noqa: E402
    PairedComparison,
    compare_all_pairs,
    failure_cases,
    paired_comparison,
    paired_bootstrap_ci,
    timeout_analysis,
    tradeoff_curve_points,
    to_dict,
)
from simulations.constraints import verify_constraints, audit_summary  # noqa: E402
from app.schemas import AllocationProblem  # noqa: E402
from app.allocation import allocate  # noqa: E402
from app.allocation.baselines import (  # noqa: E402
    cp_sat_fairness,
    proposed_uncertainty_aware,
)

RESULTS_DIR = os.path.join(ROOT, "simulations", "results")
SEEDS = [7, 42, 123, 2026, 999]
NUM_VOLUNTEERS = 30
NUM_TASKS = 20
NUM_ORGANIZATIONS = 3


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)


def _run_allocate_variant(
    problem: AllocationProblem,
    *,
    mode: str = "FAIRNESS_AWARE",
    enable_questions: bool = True,
    lambdas: dict[str, float] | None = None,
) -> Any:
    """Run the solver on a deep copy of ``problem`` with optional overrides.

    Used for ablation and sensitivity studies. Returns an AllocationResult.
    """
    p = copy.deepcopy(problem)
    if lambdas:
        for key, value in lambdas.items():
            setattr(p.policy.lambdas, key, value)
    return allocate(p, mode=mode, enable_questions=enable_questions)


def _metrics_of(result: Any, scenario_volunteers: Any, scenario_tasks: Any, problem: AllocationProblem) -> dict[str, Any]:
    from simulations.metrics import compute_run_metrics

    # Independent constraint audit (not hardcoded 0).
    audit = verify_constraints(problem, result)
    m = compute_run_metrics(result, scenario_volunteers, scenario_tasks)
    m.constraint_violations = audit.num_violations
    return m.to_dict(), audit


# ---------------------------------------------------------------------------
# Ablation studies
# ---------------------------------------------------------------------------


def run_ablations(runner: ExperimentRunner, seed: int) -> list[dict[str, Any]]:
    """Run proposed_uncertainty_aware with clarification / fairness / stability
    terms toggled off, on one seeded scenario.

    Each variant is run on the same problem so the comparison is paired.
    Returns per-variant result dicts (same shape as experiment runs).
    """
    config = runner._make_config(seed)
    scenario = generate_scenario(config)
    problem_dict = scenario_to_allocation_problem(scenario)
    problem = AllocationProblem(**problem_dict)

    variants: list[dict[str, Any]] = []

    def record(variant: str, result: Any) -> None:
        metrics, audit = _metrics_of(result, scenario.volunteers, scenario.tasks, problem)
        variants.append(
            {
                "baseline": variant,
                "seed": seed,
                "config": {
                    "demand_profile": config.demand_profile,
                    "skill_distribution": config.skill_distribution,
                    "missingness_rate": config.missingness_rate,
                    "missingness_model": config.missingness_model,
                    "ablation": variant,
                },
                "constraint_audit": {
                    "num_violations": audit.num_violations,
                    "checks": audit.checks,
                    "violations": audit.violations,
                },
                "metrics": metrics,
            }
        )

    # Full proposed (clarification ON, fairness ON, stability ON).
    record("proposed_uncertainty_aware", proposed_uncertainty_aware(copy.deepcopy(problem)))
    # Clarification off: no clarification questions generated.
    record(
        "proposed_no_clarification",
        _run_allocate_variant(problem, mode="FAIRNESS_AWARE", enable_questions=False,
                              lambdas={"uncertainty_risk": 3.0, "coordination_overhead": 2.0, "disruption": 5.0}),
    )
    # Fairness term off: workload + opportunity lambdas = 0.
    record(
        "proposed_no_fairness",
        _run_allocate_variant(problem, mode="FAIRNESS_AWARE", enable_questions=True,
                              lambdas={"workload_unfairness": 0.0, "opportunity_unfairness": 0.0,
                                       "uncertainty_risk": 3.0, "coordination_overhead": 2.0, "disruption": 5.0}),
    )
    # Stability (disruption) term off: disruption lambda = 0.
    record(
        "proposed_no_stability",
        _run_allocate_variant(problem, mode="FAIRNESS_AWARE", enable_questions=True,
                              lambdas={"uncertainty_risk": 3.0, "coordination_overhead": 2.0, "disruption": 0.0}),
    )
    return variants


# ---------------------------------------------------------------------------
# Sensitivity analysis
# ---------------------------------------------------------------------------


def run_sensitivity(runner: ExperimentRunner, seed: int) -> list[dict[str, Any]]:
    """Run proposed_uncertainty_aware over a lambda grid.

    Varies workload/opportunity fairness lambdas and uncertainty_risk lambda,
    recording lambda_fairness for tradeoff-curve plotting.
    """
    config = runner._make_config(seed)
    scenario = generate_scenario(config)
    problem_dict = scenario_to_allocation_problem(scenario)
    problem = AllocationProblem(**problem_dict)

    variants: list[dict[str, Any]] = []

    def record(lam_fair: float, lam_risk: float, result: Any) -> None:
        metrics, audit = _metrics_of(result, scenario.volunteers, scenario.tasks, problem)
        cfg = {
            "demand_profile": config.demand_profile,
            "skill_distribution": config.skill_distribution,
            "missingness_rate": config.missingness_rate,
            "lambda_fairness": lam_fair,
            "lambda_uncertainty": lam_risk,
        }
        variants.append(
            {
                "baseline": "proposed_uncertainty_aware",
                "seed": seed,
                "config": cfg,
                "constraint_audit": {
                    "num_violations": audit.num_violations,
                    "checks": audit.checks,
                    "violations": audit.violations,
                },
                "metrics": metrics,
            }
        )

    for lam_fair in (0.0, 0.5, 1.0, 2.0):
        for lam_risk in (1.0, 3.0, 5.0):
            result = _run_allocate_variant(
                problem,
                mode="FAIRNESS_AWARE",
                enable_questions=True,
                lambdas={
                    "workload_unfairness": lam_fair,
                    "opportunity_unfairness": lam_fair,
                    "uncertainty_risk": lam_risk,
                    "coordination_overhead": 2.0,
                    "disruption": 5.0,
                },
            )
            record(lam_fair, lam_risk, result)
    return variants


# ---------------------------------------------------------------------------
# Scenario runner
# ---------------------------------------------------------------------------


def run_scenario_study(scenario_name: str) -> dict[str, Any]:
    """Run all baselines across all seeds for one scenario preset."""
    kwargs = scenario_kwargs(scenario_name)
    runner = ExperimentRunner(
        seeds=SEEDS,
        num_volunteers=NUM_VOLUNTEERS,
        num_tasks=NUM_TASKS,
        num_organizations=NUM_ORGANIZATIONS,
    )
    results = runner.run_suite(**kwargs)

    # Add ablations and sensitivity for the baseline scenario only (to keep
    # runtime bounded) — these are paired on seed 42.
    ablation_results: list[dict[str, Any]] = []
    sensitivity_results: list[dict[str, Any]] = []
    if scenario_name == "baseline_balanced_uniform_20pct_missing":
        for seed in SEEDS[:1]:  # keep runtime bounded; seed 42
            ablation_results.extend(run_ablations(runner, seed))
            sensitivity_results.extend(run_sensitivity(runner, seed))

    study = {
        "scenario": scenario_name,
        "scenario_kwargs": kwargs,
        "commit_hash": results.get("commit_hash"),
        "generated_at": _now_iso(),
        "experiment": results,
        "ablation": ablation_results,
        "sensitivity": sensitivity_results,
    }

    # Persist per-run artifacts.
    scenario_dir = os.path.join(RESULTS_DIR, scenario_name)
    os.makedirs(scenario_dir, exist_ok=True)

    # Per-run files.
    for run in results.get("results", []):
        base = f"{run['baseline']}_seed{run['seed']}"
        _save_json(os.path.join(scenario_dir, f"{base}.json"), run)

    # Ablation / sensitivity files.
    for i, run in enumerate(ablation_results):
        _save_json(os.path.join(scenario_dir, f"ablation_{run['baseline']}_seed{run['seed']}.json"), run)
    for i, run in enumerate(sensitivity_results):
        lam = run["config"].get("lambda_fairness", "?")
        _save_json(os.path.join(scenario_dir, f"sensitivity_lam{lam}_seed{run['seed']}.json"), run)

    # Aggregate report for the scenario.
    aggregate = _build_aggregate(results, ablation_results, sensitivity_results)
    _save_json(os.path.join(scenario_dir, "aggregate.json"), aggregate)
    study["aggregate"] = aggregate
    return study


def _build_aggregate(
    experiment: dict[str, Any],
    ablation: list[dict[str, Any]],
    sensitivity: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build an aggregate statistical report from one scenario's results."""
    results = experiment.get("results", [])
    by_baseline: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        by_baseline.setdefault(r["baseline"], []).append(r)

    metrics_to_compare = [
        "expected_completion_value",
        "workload_unfairness",
        "opportunity_unfairness",
        "preference_satisfaction",
        "coordination_quality",
        "feasible_allocation_rate",
        "completion_rate",
        "newcomer_exclusion_rate",
        "clarification_burden",
        "solver_runtime_ms",
        "constraint_violations",
    ]

    comparisons: dict[str, Any] = {}
    for key, comp in compare_all_pairs(by_baseline, metrics_to_compare).items():
        comparisons[key] = to_dict(comp)

    # Paired bootstrap CI for proposed vs each other baseline on the primary metric.
    ci_reports: list[dict[str, Any]] = []
    proposed_runs = by_baseline.get("proposed_uncertainty_aware", [])
    for other in ("random_feasible", "greedy_skill_match", "cp_sat_efficiency", "cp_sat_fairness"):
        other_runs = by_baseline.get(other, [])
        if proposed_runs and other_runs:
            ci = paired_bootstrap_ci(
                proposed_runs, other_runs, "expected_completion_value", seed=42
            )
            ci_reports.append(
                {
                    "metric": "expected_completion_value",
                    "baseline_a": "proposed_uncertainty_aware",
                    "baseline_b": other,
                    "n_pairs": ci.n_pairs,
                    "mean_diff": ci.mean_diff,
                    "ci_lower": ci.ci_lower,
                    "ci_upper": ci.ci_upper,
                    "ci_contains_zero": ci.ci_contains_zero,
                }
            )

    timeout = timeout_analysis(results)
    if isinstance(timeout, dict):
        timeout = {k: to_dict(v) for k, v in timeout.items()}
    else:
        timeout = to_dict(timeout)

    failures = failure_cases(results)

    # Constraint audit summary across all runs in the scenario.
    audits = [r.get("constraint_audit", {}) for r in results]
    constraint_summary = audit_summary(audits) if audits else {"n_runs": 0}

    return {
        "n_runs": len(results),
        "n_baselines": len(by_baseline),
        "seeds": SEEDS,
        "comparisons": comparisons,
        "bootstrap_ci": ci_reports,
        "timeout_analysis": timeout,
        "failure_cases": [to_dict(f) for f in failures],
        "constraint_audit_summary": constraint_summary,
        "ablation_n": len(ablation),
        "sensitivity_n": len(sensitivity),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    os.makedirs(RESULTS_DIR, exist_ok=True)
    study_summaries: list[dict[str, Any]] = []

    for scenario_name, _ in SCENARIO_PRESETS:
        print(f"=== Running scenario: {scenario_name} ===")
        study = run_scenario_study(scenario_name)
        study_summaries.append(
            {
                "scenario": scenario_name,
                "aggregate": study["aggregate"],
                "commit_hash": study["commit_hash"],
                "generated_at": study["generated_at"],
            }
        )
        agg = study["aggregate"]
        print(
            f"  runs={agg['n_runs']} baselines={agg['n_baselines']} "
            f"constraint_violations_total={agg['constraint_audit_summary'].get('total_violations')} "
            f"failures={len(agg['failure_cases'])}"
        )

    # Overall summary.
    overall = {
        "generated_at": _now_iso(),
        "commit_hash": ExperimentRunner().commit_hash,
        "seeds": SEEDS,
        "num_volunteers": NUM_VOLUNTEERS,
        "num_tasks": NUM_TASKS,
        "num_organizations": NUM_ORGANIZATIONS,
        "scenarios": study_summaries,
    }
    _save_json(os.path.join(RESULTS_DIR, "study_summary.json"), overall)
    print(f"\nAll artifacts written to {RESULTS_DIR}")


if __name__ == "__main__":
    main()
