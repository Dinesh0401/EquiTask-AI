from __future__ import annotations

import random
import time
from collections import defaultdict

from ..enums import KnowledgeState, Preference, SolverStatus
from ..schemas import AllocationMetrics, AllocationProblem, AllocationResult, ProposalOut
from .candidate import build_candidates
from .engine import allocate
from .metrics import (
    compute_fairness_metrics,
    expected_contribution,
    overhead_term,
    risk_term,
)
from .policy import version_metadata


def _build_proposals(candidates, selected) -> list[ProposalOut]:
    return sorted(
        (
            ProposalOut(
                volunteer_id=c.volunteer_id,
                task_id=c.task_id,
                fit_score=c.fit,
                risk_score=round(c.risk, 4),
                reasons=list(c.reasons),
            )
            for c in candidates
            if (c.volunteer_id, c.task_id) in selected
        ),
        key=lambda p: (p.task_id, p.volunteer_id),
    )


def _allocation_metrics(problem, candidates, selected, task_values, runtime_ms: float) -> AllocationMetrics:
    """Build engine-compatible metrics for a non-CP-SAT baseline.

    Workload and opportunity unfairness use the exact same formula as the
    engine's ``AllocationMetrics`` (via ``compute_fairness_metrics``) so that
    every baseline reports comparable fairness numbers.
    """
    proposals = _build_proposals(candidates, selected)
    workload_unfairness, opportunity_unfairness = compute_fairness_metrics(problem, proposals)
    return AllocationMetrics(
        assigned_tasks=len(selected),
        candidates=len(candidates),
        workload_unfairness=int(round(workload_unfairness)),
        opportunity_unfairness=int(round(opportunity_unfairness)),
        expected_contribution=expected_contribution(candidates, selected, task_values),
        uncertainty_risk=risk_term(candidates, selected),
        coordination_overhead=overhead_term(candidates, selected),
        objective_value=None,
        optimality_gap=None,
        solver_runtime_ms=round(runtime_ms, 3),
    )


def greedy_skill_match(problem: AllocationProblem) -> AllocationResult:
    """B3: highest fit first, with the same hard gates and capacity checks.

    Reports ``FEASIBLE_PROPOSALS`` when it covers all publishable tasks -- it
    makes no optimality claim, because no optimization certificate exists.
    """
    started = time.perf_counter()
    candidates = build_candidates(problem).candidates
    policy_version, solver_version = version_metadata()
    effort = {t.id: t.effort_hours for t in problem.tasks}
    remaining = {v.id: v.capacity_hours - v.committed_hours for v in problem.volunteers}
    covered: dict[str, int] = {t.id: 0 for t in problem.tasks}
    selected: set[tuple[str, str]] = set()

    ordered = sorted(candidates, key=lambda c: (-c.fit, c.task_id, c.volunteer_id))
    for candidate in ordered:
        task = next(t for t in problem.tasks if t.id == candidate.task_id)
        if covered[task.id] >= task.max_assignees:
            continue
        if remaining[candidate.volunteer_id] < effort[task.id]:
            continue
        selected.add((candidate.volunteer_id, candidate.task_id))
        covered[task.id] += 1
        remaining[candidate.volunteer_id] -= effort[task.id]

    complete = all(covered[t.id] >= t.max_assignees for t in problem.tasks if t.organization_verified)
    proposals = _build_proposals(candidates, selected)
    task_values = {t.id: t.value for t in problem.tasks}
    metrics = _allocation_metrics(problem, candidates, selected, task_values, (time.perf_counter() - started) * 1000)
    return AllocationResult(
        status=SolverStatus.FEASIBLE_PROPOSALS if complete else SolverStatus.NO_FEASIBLE_PROPOSAL,
        proposals=proposals,
        reason_codes=[] if complete else ["NO_CANDIDATES"],
        messages=[] if complete else ["Greedy baseline could not cover all publishable tasks."],
        metrics=metrics,
        policy_version=policy_version,
        solver_version=solver_version + "/greedy",
        solver_status_raw=f"greedy_runtime_ms={(time.perf_counter() - started) * 1000:.3f}",
    )


def random_feasible(problem: AllocationProblem, seed: int) -> AllocationResult:
    """B1: random feasible assignment using candidate gates and capacity checks.

    Reports ``FEASIBLE_PROPOSALS`` when it covers all publishable tasks -- it
    makes no optimality claim.
    """
    started = time.perf_counter()
    rng = random.Random(seed)
    candidates = build_candidates(problem).candidates
    policy_version, solver_version = version_metadata()
    effort = {t.id: t.effort_hours for t in problem.tasks}
    remaining = {v.id: v.capacity_hours - v.committed_hours for v in problem.volunteers}
    covered: dict[str, int] = {t.id: 0 for t in problem.tasks}
    selected: set[tuple[str, str]] = set()

    shuffled = list(candidates)
    rng.shuffle(shuffled)
    for candidate in shuffled:
        task = next(t for t in problem.tasks if t.id == candidate.task_id)
        if covered[task.id] >= task.max_assignees:
            continue
        if remaining[candidate.volunteer_id] < effort[task.id]:
            continue
        selected.add((candidate.volunteer_id, candidate.task_id))
        covered[task.id] += 1
        remaining[candidate.volunteer_id] -= effort[task.id]

    complete = all(covered[t.id] >= t.max_assignees for t in problem.tasks if t.organization_verified)
    proposals = _build_proposals(candidates, selected)
    task_values = {t.id: t.value for t in problem.tasks}
    metrics = _allocation_metrics(problem, candidates, selected, task_values, (time.perf_counter() - started) * 1000)
    return AllocationResult(
        status=SolverStatus.FEASIBLE_PROPOSALS if complete else SolverStatus.NO_FEASIBLE_PROPOSAL,
        proposals=proposals,
        reason_codes=[] if complete else ["NO_CANDIDATES"],
        messages=[] if complete else ["Random baseline could not cover all publishable tasks."],
        metrics=metrics,
        policy_version=policy_version,
        solver_version=solver_version + f"/random-seed-{seed}",
    )


def cp_sat_efficiency(problem: AllocationProblem) -> AllocationResult:
    """B5: isolates contribution from fairness terms."""
    return allocate(problem, mode="EFFICIENCY")


def cp_sat_fairness(problem: AllocationProblem) -> AllocationResult:
    """B6: CP-SAT fairness core (baseline)."""
    return allocate(problem, mode="FAIRNESS_AWARE")


def _apply_clarification_answers(problem: AllocationProblem, questions: list) -> AllocationProblem:
    """Simulate receiving answers to clarification questions.

    Hypothesis (untested): clarifying a volunteer resolves their UNKNOWN/STALE
    fields toward their self-reported capability -- interested volunteers
    confirm availability, avoiders decline, and stale skills are re-confirmed at
    reported proficiency. This is a simulation assumption, not ground truth, and
    is the central claim to be falsified by experiment.
    """
    clarified = problem.model_copy(deep=True)
    volunteers_by_id = {v.id: v for v in clarified.volunteers}
    tasks_by_id = {t.id: t for t in clarified.tasks}
    for question in questions:
        volunteer = volunteers_by_id.get(getattr(question, "volunteer_id", None))
        if volunteer is None:
            continue
        task = tasks_by_id.get(getattr(question, "task_id", None)) if getattr(question, "task_id", None) else None
        field = getattr(question, "field", None)
        if field == "availability":
            declined = (
                task is not None
                and volunteer.preference_by_task.get(task.id) == Preference.AVOID
            )
            volunteer.availability_state = (
                KnowledgeState.KNOWN_FALSE if declined else KnowledgeState.KNOWN_TRUE
            )
        elif field == "skill":
            if task is not None:
                for fact in volunteer.skills:
                    for req in task.required_skills:
                        if fact.skill.casefold() == req.skill.casefold() and fact.state in (
                            KnowledgeState.UNKNOWN,
                            KnowledgeState.STALE,
                        ):
                            fact.state = KnowledgeState.KNOWN_TRUE
        elif field == "preference":
            if task is not None:
                volunteer.preference_by_task[task.id] = Preference.INTERESTED
        # "language" questions are treated as resolved/known; risk remains priced in.
    return clarified


def proposed_uncertainty_aware(problem: AllocationProblem) -> AllocationResult:
    """B7: Proposed uncertainty-aware allocation with clarification.

    Genuinely distinct from CP-SAT fairness:

    1. Runs the base CP-SAT fairness solve with clarification questions enabled.
    2. Identifies high-impact UNKNOWN/STALE fields (already ranked by expected
       value by the engine) up to the clarification budget.
    3. Simulates receiving answers (modeled acceptance behavior) and builds a
       clarified problem.
    4. Re-solves with the clarified information.
    5. Reports the value of information (change in objective/feasibility).

    The higher uncertainty_risk weight makes the base solve avoid assignments
    that depend on UNKNOWN/STALE fields more than CP-SAT fairness. This is a
    hypothesis requiring evidence, not an established result.
    """
    from .policy import version_metadata

    # Work on a deep copy so the caller's problem is never mutated (the previous
    # implementation mutated ``problem.policy.lambdas`` in place).
    base_problem = problem.model_copy(deep=True)
    base_problem.policy.lambdas.uncertainty_risk = 3.0
    base_problem.policy.lambdas.coordination_overhead = 2.0
    base_problem.policy.lambdas.disruption = 5.0

    # 1. Base CP-SAT fairness solve (clarification questions enabled).
    base = allocate(base_problem, mode="FAIRNESS_AWARE", enable_questions=True)

    # 2. High-impact unknown fields, limited by the clarification budget.
    budget = base_problem.policy.max_questions_per_round
    questions = list(base.questions or [])[:budget]

    # 3. Simulate answers and re-solve with clarified information.
    clarified_problem = _apply_clarification_answers(base_problem, questions)
    clarified = allocate(clarified_problem, mode="FAIRNESS_AWARE", enable_questions=False)

    # 4. Value of information: change in objective from clarification.
    base_obj = base.metrics.objective_value if base.metrics else None
    clar_obj = clarified.metrics.objective_value if clarified.metrics else None
    voi = round(clar_obj - base_obj, 4) if (base_obj is not None and clar_obj is not None) else None

    mean_selected_risk = None
    if clarified.proposals:
        mean_selected_risk = round(sum(p.risk_score for p in clarified.proposals) / len(clarified.proposals), 4)

    clarified.solver_version = (clarified.solver_version or "") + "/proposed-uncertainty-aware"
    for p in clarified.proposals:
        if "proposed_uncertainty_aware" not in p.reasons:
            p.reasons = list(p.reasons) + ["proposed_uncertainty_aware"]
    clarified.value_of_information = voi
    clarified.clarification_burden = float(len(questions))
    clarified.base_objective_value = base_obj
    clarified.clarified_objective_value = clar_obj
    clarified.messages = list(clarified.messages or []) + [
        f"proposed: simulated {len(questions)} clarification question(s); "
        f"value_of_information={voi}; mean_selected_risk={mean_selected_risk}"
    ]
    return clarified
