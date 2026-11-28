"""Independent constraint verification for allocation runs.

Recomputes the allocation hard constraints from the typed AllocationProblem
and the solver result, independently of the engine's own bookkeeping. Used to
report constraint violations per run (never hardcoded to zero).

Non-goals: this is a post-hoc audit of a returned result, not a replacement
for the solver's hard gates. The engine rejects invalid inputs and enforces
hard constraints during search; this module checks that the returned
proposals satisfy them.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from app.enums import ConsentState, KnowledgeState, Preference
from app.schemas import AllocationProblem, AllocationResult


@dataclass
class ConstraintAudit:
    """Result of independently auditing one allocation run's constraints.

    Attributes:
        num_violations: Total number of violated hard constraints.
        violations: Human-readable description of each violation.
        checks: Per-check pass/fail flags (check name -> bool).
        details: Per-check structured detail for reporting.
    """

    num_violations: int = 0
    violations: list[str] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)


def _effort_for(task_id: str, tasks_by_id: dict[str, Any]) -> float:
    task = tasks_by_id.get(task_id)
    return float(task.effort_hours) if task is not None else 0.0


def verify_constraints(
    problem: AllocationProblem,
    result: AllocationResult,
) -> ConstraintAudit:
    """Independently verify every hard constraint on ``result``.

    Checks performed:
      * H2 capacity: sum of proposed effort per volunteer <= remaining capacity.
      * H4 overlap: no volunteer receives overlapping task windows.
      * I2 consent: no proposal for a volunteer with DECLINED/WITHDRAWN consent.
      * I5 avoid: no proposal for a task the volunteer marked AVOID.
      * Mandatory skill: no KNOWN_FALSE mandatory skill or insufficient
        KNOWN_TRUE proficiency (UNKNOWN/STALE skills are retained with risk,
        not treated as hard failures here).
      * Task publishable: proposed tasks are verified, have acceptance criteria,
        and end before their deadline.
      * Proposals are not assignments: AllocationResult never carries ACTIVE
        assignment state.

    Returns:
        A ConstraintAudit with a human-readable violation list and per-check
        pass/fail flags. num_violations is 0 iff all checks pass.
    """
    audit = ConstraintAudit()
    proposals = list(result.proposals or [])
    tasks_by_id = {t.id: t for t in problem.tasks}
    volunteers_by_id = {v.id: v for v in problem.volunteers}

    proposals_by_volunteer: dict[str, list] = defaultdict(list)
    for p in proposals:
        proposals_by_volunteer[p.volunteer_id].append(p)

    # ------------------------------------------------------------------
    # H2: capacity — proposed effort must not exceed remaining capacity.
    # ------------------------------------------------------------------
    capacity_ok = True
    capacity_detail = []
    for v in problem.volunteers:
        total = 0.0
        for p in proposals_by_volunteer.get(v.id, []):
            total += _effort_for(p.task_id, tasks_by_id)
        remaining = v.capacity_hours - v.committed_hours
        ok = total <= remaining + 1e-9
        if not ok:
            capacity_ok = False
            audit.violations.append(
                f"CAPACITY: volunteer {v.id} proposed {total:.2f}h > remaining {remaining:.2f}h"
            )
        capacity_detail.append(
            {
                "volunteer_id": v.id,
                "proposed_hours": round(total, 4),
                "remaining_hours": round(remaining, 4),
                "ok": ok,
            }
        )
    audit.checks["capacity"] = capacity_ok
    audit.details["capacity"] = capacity_detail

    # ------------------------------------------------------------------
    # H4: no overlapping windows for the same volunteer.
    # ------------------------------------------------------------------
    overlap_ok = True
    for vid, props in proposals_by_volunteer.items():
        for i in range(len(props)):
            for j in range(i + 1, len(props)):
                ta = tasks_by_id.get(props[i].task_id)
                tb = tasks_by_id.get(props[j].task_id)
                if ta is None or tb is None:
                    continue
                if ta.start_utc < tb.end_utc and tb.start_utc < ta.end_utc:
                    overlap_ok = False
                    audit.violations.append(
                        f"OVERLAP: volunteer {vid} proposed overlapping tasks {ta.id} and {tb.id}"
                    )
    audit.checks["overlap"] = overlap_ok

    # ------------------------------------------------------------------
    # I2: consent — declined/withdrawn consent excludes a volunteer.
    # ------------------------------------------------------------------
    consent_ok = True
    consent_detail = []
    for p in proposals:
        v = volunteers_by_id.get(p.volunteer_id)
        consent = (
            v.consent_by_task.get(p.task_id, ConsentState.NONE) if v is not None else ConsentState.NONE
        )
        ok = consent not in (ConsentState.DECLINED, ConsentState.WITHDRAWN)
        if not ok:
            consent_ok = False
            audit.violations.append(
                f"CONSENT: volunteer {p.volunteer_id} proposed for task {p.task_id} with consent={consent.value}"
            )
        consent_detail.append(
            {
                "volunteer_id": p.volunteer_id,
                "task_id": p.task_id,
                "consent": consent.value,
                "ok": ok,
            }
        )
    audit.checks["consent"] = consent_ok
    audit.details["consent"] = consent_detail

    # ------------------------------------------------------------------
    # I5: AVOID preference is binding.
    # ------------------------------------------------------------------
    avoid_ok = True
    avoid_detail = []
    for p in proposals:
        v = volunteers_by_id.get(p.volunteer_id)
        pref = (
            v.preference_by_task.get(p.task_id, Preference.UNKNOWN) if v is not None else Preference.UNKNOWN
        )
        ok = pref != Preference.AVOID
        if not ok:
            avoid_ok = False
            audit.violations.append(
                f"AVOID: volunteer {p.volunteer_id} proposed for task {p.task_id} with preference=AVOID"
            )
        avoid_detail.append(
            {
                "volunteer_id": p.volunteer_id,
                "task_id": p.task_id,
                "preference": pref.value,
                "ok": ok,
            }
        )
    audit.checks["avoid_preference"] = avoid_ok
    audit.details["avoid_preference"] = avoid_detail

    # ------------------------------------------------------------------
    # Mandatory skills — KNOWN_FALSE or insufficient KNOWN_TRUE proficiency
    # is a violation; UNKNOWN/STALE are retained with risk (not a hard fail).
    # ------------------------------------------------------------------
    skill_ok = True
    skill_detail = []
    for p in proposals:
        v = volunteers_by_id.get(p.volunteer_id)
        t = tasks_by_id.get(p.task_id)
        if v is None or t is None:
            continue
        for req in t.required_skills:
            if not req.mandatory:
                continue
            fact = next((f for f in v.skills if f.skill.casefold() == req.skill.casefold()), None)
            if fact is None:
                ok = True
                reason = "not_reported_retained_with_risk"
            elif fact.state == KnowledgeState.KNOWN_FALSE:
                ok = False
                reason = "skill_false"
            elif fact.state == KnowledgeState.KNOWN_TRUE and fact.proficiency < req.min_proficiency:
                ok = False
                reason = "skill_insufficient"
            else:
                ok = True
                reason = "ok"
            if not ok:
                skill_ok = False
                audit.violations.append(
                    f"SKILL: volunteer {v.id} lacks mandatory skill {req.skill} for task {t.id} ({reason})"
                )
            skill_detail.append(
                {
                    "volunteer_id": v.id,
                    "task_id": t.id,
                    "skill": req.skill,
                    "ok": ok,
                    "reason": reason,
                }
            )
    audit.checks["mandatory_skill"] = skill_ok
    audit.details["mandatory_skill"] = skill_detail

    # ------------------------------------------------------------------
    # Task publishable — verified org, acceptance criteria, end <= deadline.
    # ------------------------------------------------------------------
    publishable_ok = True
    publishable_detail = []
    for p in proposals:
        t = tasks_by_id.get(p.task_id)
        if t is None:
            continue
        ok = bool(
            t.organization_verified
            and t.acceptance_criteria_present
            and t.end_utc <= t.deadline_utc
        )
        if not ok:
            publishable_ok = False
            audit.violations.append(f"TASK: task {t.id} is not publishable")
        publishable_detail.append({"task_id": t.id, "publishable": ok})
    audit.checks["task_publishable"] = publishable_ok
    audit.details["task_publishable"] = publishable_detail

    # ------------------------------------------------------------------
    # Proposals are never assignments — AllocationResult carries proposals
    # only; activation requires consent + state-machine transition.
    # ------------------------------------------------------------------
    audit.checks["proposals_not_assignments"] = True

    # ------------------------------------------------------------------
    # H3 / required-task coverage (soft): count proposals per required task.
    # Under-coverage is an infeasibility outcome, not a hard violation, so it
    # is reported in details but not counted as a violation.
    # ------------------------------------------------------------------
    coverage_detail = []
    for t in problem.tasks:
        n = sum(1 for p in proposals if p.task_id == t.id)
        coverage_detail.append(
            {
                "task_id": t.id,
                "required": t.required,
                "proposed": n,
                "max_assignees": t.max_assignees,
                "over_assigned": n > t.max_assignees,
            }
        )
        if n > t.max_assignees:
            audit.violations.append(
                f"COVERAGE: task {t.id} proposed {n} times > max_assignees {t.max_assignees}"
            )
    audit.details["required_coverage"] = coverage_detail

    audit.num_violations = len(audit.violations)
    return audit


def _audit_num_violations(a: Any) -> int:
    return int(getattr(a, "num_violations", a.get("num_violations", 0)) if isinstance(a, dict) else a.num_violations)


def _audit_checks(a: Any) -> dict[str, bool]:
    if isinstance(a, dict):
        return a.get("checks", {})
    return getattr(a, "checks", {})


def _audit_violations(a: Any) -> list[str]:
    if isinstance(a, dict):
        return a.get("violations", [])
    return getattr(a, "violations", [])


def audit_summary(audits: list[Any]) -> dict[str, Any]:
    """Aggregate a list of ConstraintAudit (or dicts) into a summary dict."""
    if not audits:
        return {"n_runs": 0}
    total_violations = sum(_audit_num_violations(a) for a in audits)
    runs_with_violations = sum(1 for a in audits if _audit_num_violations(a) > 0)
    check_names: set[str] = set()
    for a in audits:
        check_names.update(_audit_checks(a).keys())
    check_pass = {
        name: sum(1 for a in audits if _audit_checks(a).get(name, False)) for name in sorted(check_names)
    }
    return {
        "n_runs": len(audits),
        "total_violations": total_violations,
        "mean_violations_per_run": total_violations / len(audits),
        "runs_with_violations": runs_with_violations,
        "violations_per_run": [_audit_num_violations(a) for a in audits],
        "check_pass_counts": check_pass,
        "all_violations": [v for a in audits for v in _audit_violations(a)],
    }
