"""Metrics computation for Phase 2 simulation experiments.

All metrics are computed from deterministic simulation output. No results are
claimed; this is a measurement instrument only.

Constraint verification is *independent* of the solver: ``verify_constraints``
re-checks every hard constraint against the allocation result rather than
trusting the solver's status, and ``feasible_allocation_rate`` reflects actual
feasibility rather than being hardcoded.
"""

from __future__ import annotations

import types
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from app.allocation.metrics import compute_fairness_metrics


@dataclass
class Metrics:
    """Aggregated metrics for a single allocation run."""

    # Core feasibility.
    feasible_allocation_rate: float = 0.0
    constraint_violations: int = 0

    # Task coverage: tasks covered / total required tasks.
    task_coverage: float = 0.0

    # Completion.
    expected_completion_value: float = 0.0   # sum of value * fit (expected contribution)
    realized_completion_value: float = 0.0   # simulated acceptance * delivered
    completion_rate: float = 0.0

    # Fairness (same formula as the engine's AllocationMetrics).
    workload_unfairness: float = 0.0
    opportunity_unfairness: float = 0.0
    preference_satisfaction: float = 0.0
    newcomer_exclusion_rate: float = 0.0

    # Coordination.
    clarification_questions: int = 0
    clarification_burden: float = 0.0
    reassignment_disruption: float = 0.0
    disturbance_hours: float = 0.0
    recovery_latency_ms: float = 0.0

    # Solver.
    solver_runtime_ms: float = 0.0
    solver_status: str = ""
    optimality_gap: float | None = None

    # Composite.
    coordination_quality: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "feasible_allocation_rate": self.feasible_allocation_rate,
            "constraint_violations": self.constraint_violations,
            "task_coverage": self.task_coverage,
            "expected_completion_value": self.expected_completion_value,
            "realized_completion_value": self.realized_completion_value,
            "completion_rate": self.completion_rate,
            "workload_unfairness": self.workload_unfairness,
            "opportunity_unfairness": self.opportunity_unfairness,
            "preference_satisfaction": self.preference_satisfaction,
            "newcomer_exclusion_rate": self.newcomer_exclusion_rate,
            "clarification_questions": self.clarification_questions,
            "clarification_burden": self.clarification_burden,
            "reassignment_disruption": self.reassignment_disruption,
            "disturbance_hours": self.disturbance_hours,
            "recovery_latency_ms": self.recovery_latency_ms,
            "solver_runtime_ms": self.solver_runtime_ms,
            "solver_status": self.solver_status,
            "optimality_gap": self.optimality_gap,
            "coordination_quality": self.coordination_quality,
        }


# ---------------------------------------------------------------------------
# Generic attribute access: scenario specs are dataclasses/dicts while the
# engine uses pydantic models. Access both uniformly.
# ---------------------------------------------------------------------------

def _get_attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _skill_state_map(volunteer: Any) -> dict[str, str]:
    """{skill_name_lower: state_str} for a volunteer (dict or model)."""
    states: dict[str, str] = {}
    for fact in _get_attr(volunteer, "skills", []) or []:
        skill = _get_attr(fact, "skill")
        state = _get_attr(fact, "state")
        if skill is not None:
            states[str(skill).casefold()] = str(state)
    return states


def _task_required_skills(task: Any) -> list[tuple[str, float, bool]]:
    """[(skill, min_proficiency, mandatory)] for a task (dict or model)."""
    rows: list[tuple[str, float, bool]] = []
    for req in _get_attr(task, "required_skills", []) or []:
        rows.append(
            (
                str(_get_attr(req, "skill")),
                float(_get_attr(req, "min_proficiency", 0) or 0),
                bool(_get_attr(req, "mandatory", True)),
            )
        )
    return rows


def _consent_state(volunteer: Any, task_id: str) -> str:
    consent_by_task = _get_attr(volunteer, "consent_by_task", {}) or {}
    return str(consent_by_task.get(task_id, "NONE"))


def _windows_overlap(a: Any, b: Any) -> bool:
    return _get_attr(a, "start_utc") < _get_attr(b, "end_utc") and _get_attr(b, "start_utc") < _get_attr(a, "end_utc")


# ---------------------------------------------------------------------------
# Independent constraint verification.
# ---------------------------------------------------------------------------

def verify_constraints(allocation_result: Any, problem: Any) -> int:
    """Independently re-check every hard constraint against the allocation.

    Re-checks (capacity, overlap, consent, skills, dependencies, org
    verification, acceptance criteria) without trusting the solver status and
    returns a count of violations. A count of 0 means the result satisfies all
    hard constraints; any positive count means the result is not actually
    feasible regardless of what the solver reported.
    """
    proposals = getattr(allocation_result, "proposals", []) or []
    volunteers = _get_attr(problem, "volunteers", []) or []
    tasks = _get_attr(problem, "tasks", []) or []
    completed_task_ids = set(_get_attr(problem, "completed_task_ids", []) or [])

    volunteers_by_id = {str(_get_attr(v, "id")): v for v in volunteers}
    tasks_by_id = {str(_get_attr(t, "id")): t for t in tasks}

    task_effort = {str(_get_attr(t, "id")): float(_get_attr(t, "effort_hours", 0.0) or 0.0) for t in tasks}
    task_max_assignees = {str(_get_attr(t, "id")): int(_get_attr(t, "max_assignees", 1) or 1) for t in tasks}
    task_org_verified = {str(_get_attr(t, "id")): bool(_get_attr(t, "organization_verified", True)) for t in tasks}
    task_acceptance = {str(_get_attr(t, "id")): bool(_get_attr(t, "acceptance_criteria_present", True)) for t in tasks}
    task_dependencies = {str(_get_attr(t, "id")): list(_get_attr(t, "dependencies", []) or []) for t in tasks}

    # Assigned effort per volunteer and assigned tasks per (volunteer, task).
    effort_by_volunteer: dict[str, float] = defaultdict(float)
    assigned_task_ids: list[str] = []
    proposal_task_ids: list[str] = []
    for p in proposals:
        vid = str(_get_attr(p, "volunteer_id"))
        tid = str(_get_attr(p, "task_id"))
        effort_by_volunteer[vid] += task_effort.get(tid, 0.0)
        assigned_task_ids.append(tid)
        proposal_task_ids.append(tid)

    violations = 0

    # H2: capacity -- sum of proposed effort <= remaining capacity per volunteer.
    for volunteer in volunteers:
        vid = str(_get_attr(volunteer, "id"))
        capacity = float(_get_attr(volunteer, "capacity_hours", 0.0) or 0.0)
        committed = float(_get_attr(volunteer, "committed_hours", 0.0) or 0.0)
        if effort_by_volunteer.get(vid, 0.0) > max(0.0, capacity - committed) + 1e-9:
            violations += 1

    # H4: overlap -- a volunteer is not assigned two tasks with overlapping windows.
    tasks_for_volunteer: dict[str, list[str]] = defaultdict(list)
    for p in proposals:
        vid = str(_get_attr(p, "volunteer_id"))
        tid = str(_get_attr(p, "task_id"))
        tasks_for_volunteer[vid].append(tid)
    for vid, tids in tasks_for_volunteer.items():
        for i in range(len(tids)):
            for j in range(i + 1, len(tids)):
                a = tasks_by_id.get(tids[i])
                b = tasks_by_id.get(tids[j])
                if a is not None and b is not None and _windows_overlap(a, b):
                    violations += 1

    # H1/H6: consent, skills, org verification, acceptance criteria, dependencies.
    for p in proposals:
        vid = str(_get_attr(p, "volunteer_id"))
        tid = str(_get_attr(p, "task_id"))
        volunteer = volunteers_by_id.get(vid)
        task = tasks_by_id.get(tid)

        if task is None or not task_org_verified.get(tid, True):
            violations += 1  # organization verification
            continue
        if not task_acceptance.get(tid, True):
            violations += 1  # acceptance criteria

        if volunteer is not None:
            if _consent_state(volunteer, tid) in ("DECLINED", "WITHDRAWN"):
                violations += 1  # consent
            skill_states = _skill_state_map(volunteer)
            for skill, min_prof, mandatory in _task_required_skills(task):
                state = skill_states.get(skill.casefold())
                if mandatory and state in ("KNOWN_FALSE",):
                    violations += 1  # mandatory skill explicitly false
                    break
                if mandatory and state == "KNOWN_TRUE":
                    # Proficiency check requires the fact object; re-scan.
                    for fact in _get_attr(volunteer, "skills", []) or []:
                        if str(_get_attr(fact, "skill")).casefold() == skill.casefold() and str(
                            _get_attr(fact, "state")
                        ) == "KNOWN_TRUE":
                            if float(_get_attr(fact, "proficiency", 0) or 0) < min_prof:
                                violations += 1  # insufficient proficiency
                            break

        # H5: dependencies -- dependency completed or covered (by any volunteer).
        for dep in task_dependencies.get(tid, []):
            if dep in completed_task_ids:
                continue
            if dep not in assigned_task_ids:
                violations += 1  # dependency not covered at all

    return violations


def compute_task_coverage(problem: Any, proposals: list[Any]) -> float:
    """Tasks covered divided by total required (organization-verified) tasks."""
    tasks = _get_attr(problem, "tasks", []) or []
    covered_count: dict[str, int] = defaultdict(int)
    for p in proposals:
        covered_count[str(_get_attr(p, "task_id"))] += 1

    required = [t for t in tasks if _get_attr(t, "organization_verified", True)]
    if not required:
        return 0.0
    covered = sum(
        1
        for t in required
        if covered_count.get(str(_get_attr(t, "id")), 0) >= int(_get_attr(t, "max_assignees", 1) or 1)
    )
    return covered / len(required)


# ---------------------------------------------------------------------------
# Run-level metric computation.
# ---------------------------------------------------------------------------

def compute_run_metrics(
    allocation_result: Any,
    scenario_volunteers: list[Any],
    scenario_tasks: list[Any],
) -> Metrics:
    """Compute metrics from a single allocation engine result.

    Constraint violations come from independent verification (never hardcoded),
    feasibility reflects the verified result, and workload/opportunity unfairness
    use the same formula as the engine's ``AllocationMetrics`` for every
    baseline.
    """
    m = Metrics()
    raw_status = getattr(allocation_result, "status", "UNKNOWN")
    # SolverStatus is a str enum; str(member) can render as "SolverStatus.X" on
    # some versions, so use the value for comparisons and storage.
    m.solver_status = raw_status.value if hasattr(raw_status, "value") else str(raw_status)

    engine_metrics = getattr(allocation_result, "metrics", None)
    if engine_metrics is not None:
        m.solver_runtime_ms = float(getattr(engine_metrics, "solver_runtime_ms", 0.0) or 0.0)
        m.optimality_gap = getattr(engine_metrics, "optimality_gap", None)

    proposals = getattr(allocation_result, "proposals", []) or []

    # Problem-like view built purely from scenario data so verification is
    # independent of the solver's internal state.
    problem_view = types.SimpleNamespace(
        volunteers=scenario_volunteers,
        tasks=scenario_tasks,
        completed_task_ids=[],
    )

    m.constraint_violations = verify_constraints(allocation_result, problem_view)
    m.task_coverage = compute_task_coverage(problem_view, proposals)

    # Real feasibility: the solver reported a solution AND independent
    # verification finds no constraint violations.
    has_solution = m.solver_status in ("OPTIMAL_PROPOSALS", "FEASIBLE_PROPOSALS")
    m.feasible_allocation_rate = 1.0 if (has_solution and m.constraint_violations == 0) else 0.0

    # Fairness: identical formula for every baseline.
    workload_unfairness, opportunity_unfairness = compute_fairness_metrics(problem_view, proposals)
    m.workload_unfairness = workload_unfairness
    m.opportunity_unfairness = opportunity_unfairness

    # Expected contribution vs. actual simulated completion.
    task_values = {str(_get_attr(t, "id")): float(_get_attr(t, "value", 0) or 0) for t in scenario_tasks}
    expected_contribution = 0.0
    realized_contribution = 0.0
    for p in proposals:
        tid = str(_get_attr(p, "task_id"))
        fit = float(_get_attr(p, "fit_score", 0) or 0)
        value = task_values.get(tid, 0.0)
        contribution = value * (fit / 100.0)
        expected_contribution += contribution
        # Simulated acceptance: probability proportional to fit (deterministic
        # simulation assumption; not a calibrated predictor).
        acceptance = fit / 100.0
        realized_contribution += contribution * acceptance

    m.expected_completion_value = expected_contribution
    m.realized_completion_value = realized_contribution
    m.completion_rate = (realized_contribution / expected_contribution) if expected_contribution > 0 else 0.0

    m.coordination_quality = (
        expected_contribution
        - m.workload_unfairness / 1000.0
        - m.opportunity_unfairness / 1000.0
    )

    return m


def aggregate_metrics(run_metrics: list[Metrics]) -> dict[str, Any]:
    """Aggregate metrics across multiple simulation runs."""
    if not run_metrics:
        return {}

    def _field(name: str) -> list[float]:
        return [getattr(rm, name) for rm in run_metrics if getattr(rm, name) is not None]

    def _summary(values: list[float]) -> dict[str, float | None]:
        if not values:
            return {"mean": None, "min": None, "max": None, "count": 0}
        return {
            "mean": sum(values) / len(values),
            "min": min(values),
            "max": max(values),
            "count": len(values),
        }

    return {
        "n_runs": len(run_metrics),
        "feasible_allocation_rate": _summary(_field("feasible_allocation_rate")),
        "constraint_violations": _summary(_field("constraint_violations")),
        "task_coverage": _summary(_field("task_coverage")),
        "expected_completion_value": _summary(_field("expected_completion_value")),
        "realized_completion_value": _summary(_field("realized_completion_value")),
        "workload_unfairness": _summary(_field("workload_unfairness")),
        "opportunity_unfairness": _summary(_field("opportunity_unfairness")),
        "preference_satisfaction": _summary(_field("preference_satisfaction")),
        "clarification_questions": _summary(_field("clarification_questions")),
        "reassignment_disruption": _summary(_field("reassignment_disruption")),
        "solver_runtime_ms": _summary(_field("solver_runtime_ms")),
        "coordination_quality": _summary(
            [rm.coordination_quality for rm in run_metrics if rm.coordination_quality is not None]
        ),
    }
