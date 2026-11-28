"""Tests for the Phase 2 simulation framework.

Tests reproducibility, determinism, and metric computation. No algorithmic
superiority is claimed; these tests verify the simulation instrument works.
"""

from __future__ import annotations

import types

from simulations.generator import ScenarioConfig, generate_scenario, scenario_to_allocation_problem
from simulations.metrics import (
    Metrics,
    compute_run_metrics,
    aggregate_metrics,
    verify_constraints,
    compute_task_coverage,
)
from simulations.baselines import BaselineRunner
from simulations.experiment import ExperimentRunner

from app.schemas import AllocationProblem, SolverStatus
from app.allocation.baselines import greedy_skill_match, random_feasible, cp_sat_efficiency, cp_sat_fairness
from app.allocation import allocate
from app.allocation.metrics import compute_fairness_metrics


def test_scenario_is_deterministic_given_seed():
    """Same seed produces identical scenario."""
    c1 = ScenarioConfig(seed=42, num_volunteers=20, num_tasks=6)
    c2 = ScenarioConfig(seed=42, num_volunteers=20, num_tasks=6)
    s1 = generate_scenario(c1)
    s2 = generate_scenario(c2)
    assert len(s1.volunteers) == len(s2.volunteers)
    assert len(s1.tasks) == len(s2.tasks)
    assert s1.volunteers[0].id == s2.volunteers[0].id
    assert s1.volunteers[0].skills == s2.volunteers[0].skills


def test_scenario_differs_by_seed():
    """Different seeds produce different scenarios."""
    s1 = generate_scenario(ScenarioConfig(seed=1, num_volunteers=10, num_tasks=4))
    s2 = generate_scenario(ScenarioConfig(seed=2, num_volunteers=10, num_tasks=4))
    assert s1.volunteers[0].capacity_hours != s2.volunteers[0].capacity_hours or \
           s1.volunteers[0].skills != s2.volunteers[0].skills


def test_scenario_to_allocation_problem():
    """Scenario converts to a valid AllocationProblem."""
    scenario = generate_scenario(ScenarioConfig(seed=7, num_volunteers=10, num_tasks=4))
    problem_dict = scenario_to_allocation_problem(scenario)
    problem = AllocationProblem(**problem_dict)
    assert len(problem.volunteers) == 10
    assert len(problem.tasks) == 4


def test_all_baselines_run_on_scenario():
    """All registered baselines execute without crashing on a small scenario."""
    scenario = generate_scenario(ScenarioConfig(seed=7, num_volunteers=10, num_tasks=4))
    problem_dict = scenario_to_allocation_problem(scenario)
    problem = AllocationProblem(**problem_dict)

    for name in ["random_feasible", "greedy_skill_match", "cp_sat_efficiency", "cp_sat_fairness", "proposed_uncertainty_aware"]:
        runner = BaselineRunner(name)
        result = runner.run(problem)
        assert result is not None
        assert hasattr(result, "status")
        assert hasattr(result, "proposals")


def test_baselines_produce_different_or_same_results():
    """Baselines may agree or disagree; both are valid outcomes."""
    scenario = generate_scenario(ScenarioConfig(seed=7, num_volunteers=10, num_tasks=4))
    problem_dict = scenario_to_allocation_problem(scenario)
    problem = AllocationProblem(**problem_dict)

    greedy = BaselineRunner("greedy_skill_match").run(problem)
    fair = BaselineRunner("cp_sat_fairness").run(problem)
    # Both should produce a status string.
    assert greedy.status in ("OPTIMAL_PROPOSALS", "FEASIBLE_PROPOSALS", "NO_FEASIBLE_PROPOSAL")
    assert fair.status in ("OPTIMAL_PROPOSALS", "FEASIBLE_PROPOSALS", "NO_FEASIBLE_PROPOSAL")


def test_metrics_aggregation():
    """aggregate_metrics handles empty and populated inputs."""
    empty = aggregate_metrics([])
    assert empty == {}

    m1 = Metrics(
        feasible_allocation_rate=1.0,
        expected_completion_value=100.0,
        workload_unfairness=10.0,
        solver_runtime_ms=50.0,
        solver_status="OPTIMAL_PROPOSALS",
    )
    m2 = Metrics(
        feasible_allocation_rate=1.0,
        expected_completion_value=120.0,
        workload_unfairness=5.0,
        solver_runtime_ms=80.0,
        solver_status="OPTIMAL_PROPOSALS",
    )
    agg = aggregate_metrics([m1, m2])
    assert agg["n_runs"] == 2
    assert agg["feasible_allocation_rate"]["mean"] == 1.0
    assert agg["expected_completion_value"]["mean"] == 110.0
    assert agg["workload_unfairness"]["mean"] == 7.5
    assert agg["solver_runtime_ms"]["min"] == 50.0
    assert agg["solver_runtime_ms"]["max"] == 80.0


def test_experiment_runner_init():
    """ExperimentRunner initializes with defaults."""
    runner = ExperimentRunner(seeds=[7, 42])
    assert runner.seeds == [7, 42]
    assert len(runner.baselines) == 5
    assert "proposed_uncertainty_aware" in runner.baselines


def test_experiment_run_suite_small():
    """Full experiment suite runs on a small configuration."""
    runner = ExperimentRunner(
        seeds=[7, 42],
        num_volunteers=20,
        num_tasks=6,
        num_organizations=3,
        baselines=["random_feasible", "greedy_skill_match", "cp_sat_fairness", "proposed_uncertainty_aware"],
    )
    results = runner.run_suite(
        demand_profile="balanced",
        skill_distribution="uniform",
        missingness_rate=0.2,
    )
    assert "commit_hash" in results
    assert "config" in results
    assert "results" in results
    assert results["config"]["seeds"] == [7, 42]
    # Each baseline should have 2 runs (one per seed).
    for baseline in runner.baselines:
        baseline_runs = [r for r in results["results"] if r["baseline"] == baseline]
        assert len(baseline_runs) == 2


def _small_problem_view(scenario):
    return types.SimpleNamespace(
        volunteers=scenario.volunteers,
        tasks=scenario.tasks,
        completed_task_ids=[],
    )


def test_metrics_independent_constraint_verification():
    """constraint_violations comes from independent verification (never hardcoded)
    and feasible_allocation_rate reflects actual feasibility."""
    scenario = generate_scenario(ScenarioConfig(seed=7, num_volunteers=10, num_tasks=4))
    problem = AllocationProblem(**scenario_to_allocation_problem(scenario))
    result = BaselineRunner("greedy_skill_match").run(problem)
    metrics = compute_run_metrics(result, scenario.volunteers, scenario.tasks)
    problem_view = _small_problem_view(scenario)

    assert metrics.constraint_violations == verify_constraints(result, problem_view)
    has_solution = result.status in ("FEASIBLE_PROPOSALS", "OPTIMAL_PROPOSALS")
    expected_rate = 1.0 if (has_solution and metrics.constraint_violations == 0) else 0.0
    assert metrics.feasible_allocation_rate == expected_rate
    assert 0.0 <= metrics.feasible_allocation_rate <= 1.0


def test_fairness_metrics_same_formula_across_baselines():
    """Every baseline reports workload/opportunity unfairness via compute_fairness_metrics."""
    scenario = generate_scenario(ScenarioConfig(seed=7, num_volunteers=10, num_tasks=4))
    problem = AllocationProblem(**scenario_to_allocation_problem(scenario))
    problem_view = _small_problem_view(scenario)
    for name in ["greedy_skill_match", "random_feasible", "cp_sat_fairness", "proposed_uncertainty_aware"]:
        result = BaselineRunner(name).run(problem)
        metrics = compute_run_metrics(result, scenario.volunteers, scenario.tasks)
        wu, ou = compute_fairness_metrics(problem_view, result.proposals)
        assert metrics.workload_unfairness == wu
        assert metrics.opportunity_unfairness == ou
        assert metrics.task_coverage >= 0.0


def test_distinguished_metrics_dimensions():
    """Metrics distinguish task coverage, expected vs. realized completion,
    fairness, constraint violations, solver status, and runtime."""
    scenario = generate_scenario(ScenarioConfig(seed=7, num_volunteers=10, num_tasks=4))
    problem = AllocationProblem(**scenario_to_allocation_problem(scenario))
    result = BaselineRunner("cp_sat_fairness").run(problem)
    metrics = compute_run_metrics(result, scenario.volunteers, scenario.tasks)
    d = metrics.to_dict()
    for key in (
        "task_coverage",
        "expected_completion_value",
        "realized_completion_value",
        "completion_rate",
        "workload_unfairness",
        "opportunity_unfairness",
        "constraint_violations",
        "solver_status",
        "optimality_gap",
        "solver_runtime_ms",
    ):
        assert key in d, f"missing metric dimension: {key}"
    # Realized completion is expected completion scaled by simulated acceptance (<= 1).
    assert metrics.realized_completion_value <= metrics.expected_completion_value + 1e-9
    assert metrics.completion_rate <= 1.0 + 1e-9


def test_proposed_simulation_reports_value_of_information():
    """Proposed uncertainty-aware simulates clarification and reports VOI;
    the plain fairness baseline does not. Claims are hypotheses, not results."""
    scenario = generate_scenario(
        ScenarioConfig(seed=7, num_volunteers=20, num_tasks=6, missingness_rate=0.3)
    )
    problem = AllocationProblem(**scenario_to_allocation_problem(scenario))
    fair = BaselineRunner("cp_sat_fairness").run(problem)
    prop = BaselineRunner("proposed_uncertainty_aware").run(problem)

    assert fair.status in (SolverStatus.FEASIBLE_PROPOSALS, SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.NO_FEASIBLE_PROPOSAL)
    assert prop.status in (SolverStatus.FEASIBLE_PROPOSALS, SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.NO_FEASIBLE_PROPOSAL)

    # When either baseline produces a solution, it must be independently feasible
    # (no constraint violations) — the core Stage 2 guarantee.
    for result in (fair, prop):
        if result.status in (SolverStatus.FEASIBLE_PROPOSALS, SolverStatus.OPTIMAL_PROPOSALS):
            result_metrics = compute_run_metrics(result, scenario.volunteers, scenario.tasks)
            assert result_metrics.constraint_violations == 0
            assert result_metrics.feasible_allocation_rate == 1.0

    # Proposed carries clarification diagnostics; fairness does not.
    assert prop.clarification_burden is not None and prop.clarification_burden >= 0
    assert prop.value_of_information is not None
    assert prop.base_objective_value is not None
    assert prop.clarified_objective_value is not None
    assert fair.value_of_information is None

    # Proposed tags its proposals and does not mutate the caller's problem.
    assert all("proposed_uncertainty_aware" in p.reasons for p in prop.proposals) or len(prop.proposals) == 0
