"""Tests for the allocation engine fallback path (Stage 1 of Phase 2.1).

These tests verify that when the fairness-aware solve times out and the
EFFICIENCY / FEASIBILITY fallback runs, no hard constraint is relaxed:
- required-task coverage (H3) is still enforced
- volunteer capacity (H2) is still respected
- no overlapping windows (H4) is still respected
- declined/withdrawn consent is still excluded
- MAX_TIME_LIMIT is importable from policy
"""

from __future__ import annotations

from datetime import datetime, timezone

from ortools.sat.python import cp_model

from app.allocation import allocate
from app.schemas import (
    AllocationProblem,
    ConsentState,
    KnowledgeState,
    SkillFact,
    SkillRequirement,
    SolverMode,
    SolverStatus,
    TaskInput,
    VolunteerInput,
)

import backend.app.allocation.engine as engine_module

_NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _task(
    task_id: str,
    effort: float = 4.0,
    skill: str = "translation",
    proficiency: int = 50,
    required: bool = True,
    value: int = 100,
    max_assignees: int = 1,
) -> TaskInput:
    return TaskInput(
        id=task_id,
        organization_id="o1",
        required_skills=[SkillRequirement(skill=skill, min_proficiency=proficiency, mandatory=True)],
        effort_hours=effort,
        start_utc=_NOW,
        end_utc=_NOW.replace(day=3),
        deadline_utc=_NOW.replace(day=4),
        max_assignees=max_assignees,
        value=value,
        acceptance_criteria_present=True,
        organization_verified=True,
        required=required,
    )


def _volunteer(
    volunteer_id: str,
    capacity: float = 10.0,
    committed: float = 0.0,
    skills=None,
    availability: KnowledgeState = KnowledgeState.KNOWN_TRUE,
    consent=None,
) -> VolunteerInput:
    return VolunteerInput(
        id=volunteer_id,
        capacity_hours=capacity,
        committed_hours=committed,
        skills=skills or [SkillFact(skill="translation", proficiency=80, state=KnowledgeState.KNOWN_TRUE)],
        availability_state=availability,
        languages=["en"],
        preference_by_task={},
        consent_by_task=consent or {},
        contact_permitted=True,
    )


def _problem(volunteers, tasks) -> AllocationProblem:
    return AllocationProblem(volunteers=volunteers, tasks=tasks, mode=SolverMode.FAIRNESS_AWARE)


def _effort(task_id: str, tasks) -> float:
    for t in tasks:
        if t.id == task_id:
            return t.effort_hours
    return 0.0


class _ImmediateTimeoutSolver:
    """A stand-in solver that reports UNKNOWN immediately, forcing the fallback."""

    def Solve(self, model):  # noqa: ARG002
        return cp_model.UNKNOWN


def _force_main_fallback(monkeypatch) -> None:
    """Make the fairness-aware main solve time out so the EFFICIENCY fallback runs.

    The first ``configure_solver`` call (main solve) returns a solver that
    reports UNKNOWN right away; the second call (fallback solve) returns a real
    solver that can find a feasible solution.
    """
    real_configure = engine_module.configure_solver
    calls = {"n": 0}

    def fake_configure_solver(limit):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 1:
            return _ImmediateTimeoutSolver()
        return real_configure(limit)

    monkeypatch.setattr(engine_module, "configure_solver", fake_configure_solver)


def _assert_hard_invariants(problem: AllocationProblem, proposals) -> None:
    """Recompute every non-negotiable hard invariant from the proposals."""
    task_by_id = {t.id: t for t in problem.tasks}
    publishable = [
        t
        for t in problem.tasks
        if t.organization_verified and t.acceptance_criteria_present and t.end_utc <= t.deadline_utc
    ]
    by_task: dict[str, list] = {}
    by_volunteer: dict[str, list] = {}
    for p in proposals:
        by_task.setdefault(p.task_id, []).append(p)
        by_volunteer.setdefault(p.volunteer_id, []).append(p)

    # H3: required tasks covered exactly; optional tasks best-effort.
    for task in publishable:
        n = len(by_task.get(task.id, []))
        if task.required:
            assert n == task.max_assignees, (
                f"required task {task.id} not exactly covered: {n} != {task.max_assignees}"
            )
        else:
            assert n <= task.max_assignees, (
                f"optional task {task.id} over-covered: {n} > {task.max_assignees}"
            )

    # H2: volunteer capacity (sum of effort <= remaining capacity).
    for volunteer in problem.volunteers:
        remaining = volunteer.capacity_hours - volunteer.committed_hours
        total = sum(_effort(p.task_id, problem.tasks) for p in by_volunteer.get(volunteer.id, []))
        assert total <= remaining + 1e-9, (
            f"capacity breached for {volunteer.id}: {total} > {remaining}"
        )

    # H4: no overlapping windows for the same volunteer.
    def overlaps(a: TaskInput, b: TaskInput) -> bool:
        return a.start_utc < b.end_utc and b.start_utc < a.end_utc

    for volunteer_id, props in by_volunteer.items():
        for i in range(len(props)):
            for j in range(i + 1, len(props)):
                ta = task_by_id[props[i].task_id]
                tb = task_by_id[props[j].task_id]
                assert not overlaps(ta, tb), (
                    f"overlap for {volunteer_id}: {props[i].task_id} & {props[j].task_id}"
                )

    # Consent restrictions: declined/withdrawn consent never assigned.
    for p in proposals:
        volunteer = next(v for v in problem.volunteers if v.id == p.volunteer_id)
        state = volunteer.consent_by_task.get(p.task_id)
        assert state not in (ConsentState.DECLINED, ConsentState.WITHDRAWN), (
            f"declined/withdrawn consent assigned: {p.volunteer_id}/{p.task_id}"
        )


# ---------------------------------------------------------------------------
# Defect 1: MAX_TIME_LIMIT must be importable from policy
# ---------------------------------------------------------------------------
def test_fallback_max_time_limit_imported():
    from app.allocation.policy import MAX_TIME_LIMIT

    assert MAX_TIME_LIMIT == 30.0


# ---------------------------------------------------------------------------
# H3: required-task coverage enforced in the fallback
# ---------------------------------------------------------------------------
def test_fallback_enforces_required_coverage(monkeypatch):
    _force_main_fallback(monkeypatch)

    # One volunteer, capacity 10. Required t1 (effort 6, value 10); optional
    # t2 (effort 6, value 100). Same window -> only one task fits capacity.
    # H3 forces the required (lower-value) t1 to be covered even in fallback.
    v1 = _volunteer("v1", capacity=10.0)
    t1 = _task("t1", effort=6.0, value=10, required=True, max_assignees=1)
    t2 = _task("t2", effort=6.0, value=100, required=False, max_assignees=1)

    result = allocate(_problem([v1], [t1, t2]))

    assert result.status in (SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.FEASIBLE_PROPOSALS)
    task_ids = {p.task_id for p in result.proposals}
    assert "t1" in task_ids  # required coverage enforced in fallback


# ---------------------------------------------------------------------------
# H2: capacity respected in the fallback
# ---------------------------------------------------------------------------
def test_fallback_enforces_capacity(monkeypatch):
    _force_main_fallback(monkeypatch)

    v1 = _volunteer("v1", capacity=6.0)
    t1 = _task("t1", effort=4.0, required=False, value=100, max_assignees=1)
    t2 = _task("t2", effort=4.0, required=False, value=100, max_assignees=1)

    result = allocate(_problem([v1], [t1, t2]))

    assert result.status in (SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.FEASIBLE_PROPOSALS)
    total_effort = sum(_effort(p.task_id, [t1, t2]) for p in result.proposals)
    assert total_effort <= v1.capacity_hours - v1.committed_hours


# ---------------------------------------------------------------------------
# H4: no overlapping assignments in the fallback
# ---------------------------------------------------------------------------
def test_fallback_enforces_overlap(monkeypatch):
    _force_main_fallback(monkeypatch)

    v1 = _volunteer("v1")
    t1 = _task("t1", effort=4.0, required=True)  # window Dec 1 -> Dec 3
    t2 = TaskInput(
        id="t2",
        organization_id="o1",
        required_skills=[SkillRequirement(skill="translation", min_proficiency=50, mandatory=True)],
        effort_hours=4.0,
        start_utc=_NOW.replace(day=2),  # overlaps t1 (Dec 2 -> Dec 4)
        end_utc=_NOW.replace(day=4),
        deadline_utc=_NOW.replace(day=5),
        max_assignees=1,
        value=100,
        acceptance_criteria_present=True,
        organization_verified=True,
        required=False,
    )

    result = allocate(_problem([v1], [t1, t2]))

    assert result.status in (SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.FEASIBLE_PROPOSALS)
    # H3 requires t1; H4 prevents the overlapping t2 for the same volunteer.
    assert len(result.proposals) == 1
    assert result.proposals[0].task_id == "t1"


# ---------------------------------------------------------------------------
# Consent: declined volunteers not assigned in the fallback
# ---------------------------------------------------------------------------
def test_fallback_enforces_consent(monkeypatch):
    _force_main_fallback(monkeypatch)

    v1 = _volunteer("v1", consent={"t1": ConsentState.DECLINED})
    v2 = _volunteer("v2")
    t1 = _task("t1", required=True, max_assignees=1)

    result = allocate(_problem([v1, v2], [t1]))

    assert result.status in (SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.FEASIBLE_PROPOSALS)
    assigned = {(p.volunteer_id, p.task_id) for p in result.proposals}
    assert ("v2", "t1") in assigned  # required coverage by the eligible volunteer
    assert ("v1", "t1") not in assigned  # declined consent not assigned


# ---------------------------------------------------------------------------
# No hard constraint is relaxed in either the main or fallback path
# ---------------------------------------------------------------------------
def test_fallback_does_not_relax_constraints(monkeypatch):
    v1 = _volunteer("v1", capacity=10.0, consent={"t2": ConsentState.DECLINED})
    v2 = _volunteer("v2", capacity=10.0)
    t1 = _task("t1", effort=6.0, required=True, value=10)  # window Dec 1 -> Dec 3
    t2 = _task("t2", effort=6.0, required=False, value=100)  # same window, v1 declined consent
    problem = _problem([v1, v2], [t1, t2])

    # Main path (no fallback) enforces all hard constraints.
    main_result = allocate(problem)
    assert main_result.status in (SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.FEASIBLE_PROPOSALS)
    _assert_hard_invariants(problem, main_result.proposals)

    # Fallback path: force the fairness-aware solve to time out.
    _force_main_fallback(monkeypatch)
    fb_result = allocate(problem)
    assert fb_result.status in (SolverStatus.OPTIMAL_PROPOSALS, SolverStatus.FEASIBLE_PROPOSALS)
    _assert_hard_invariants(problem, fb_result.proposals)
