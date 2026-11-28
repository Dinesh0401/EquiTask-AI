from __future__ import annotations

from collections import defaultdict

from ..enums import Preference
from .candidate import Candidate, build_candidates


def risk_term(candidates: list[Candidate], selected: set[tuple[str, str]]) -> int:
    return int(sum(1000 * c.risk for c in candidates if (c.volunteer_id, c.task_id) in selected))


def overhead_term(candidates: list[Candidate], selected: set[tuple[str, str]]) -> int:
    return sum(len(c.unknown_fields) for c in candidates if (c.volunteer_id, c.task_id) in selected)


def expected_contribution(candidates: list[Candidate], selected: set[tuple[str, str]], values: dict[str, int]) -> int:
    return sum(values.get(c.task_id, 0) * c.fit for c in candidates if (c.volunteer_id, c.task_id) in selected)


def compute_fairness_metrics(
    problem,
    selected_proposals,
    eligible_counts: dict[str, int] | None = None,
) -> tuple[float, float]:
    """Compute workload and opportunity unfairness using the same formula as the
    engine's ``AllocationMetrics``.

    The formula mirrors the CP-SAT construction in :mod:`app.allocation.engine`:

    * Normalized utilization per volunteer:
      ``(committed_hours + sum(effort of assigned tasks)) / capacity_hours``
    * Workload unfairness: sum of absolute deviation from mean utilization.
    * Opportunity per volunteer:
      ``(history_offers + number_accepted) / expected_denominator`` where
      ``expected_denominator = max(1, history_offers + eligible_count)``.
    * Opportunity unfairness: sum of absolute deviation from mean opportunity.

    Returns ``(workload_unfairness, opportunity_unfairness)`` as floats.
    """
    effort_by_task = {t.id: t.effort_hours for t in problem.tasks}

    if eligible_counts is None:
        try:
            candidate_set = build_candidates(problem)
            counts: dict[str, int] = defaultdict(int)
            for candidate in candidate_set.candidates:
                counts[candidate.volunteer_id] += 1
            eligible_counts = {v.id: counts.get(v.id, 0) for v in problem.volunteers}
        except Exception:
            # Fall back to treating every task as a potential opportunity.
            num_tasks = len(problem.tasks)
            eligible_counts = {v.id: num_tasks for v in problem.volunteers}

    accepted_count: dict[str, int] = defaultdict(int)
    assigned_effort: dict[str, float] = defaultdict(float)
    for proposal in selected_proposals:
        if isinstance(proposal, dict):
            volunteer_id = proposal["volunteer_id"]
            task_id = proposal["task_id"]
        else:
            volunteer_id = getattr(proposal, "volunteer_id")
            task_id = getattr(proposal, "task_id")
        accepted_count[volunteer_id] += 1
        assigned_effort[volunteer_id] += effort_by_task.get(task_id, 0.0)

    utilizations: list[float] = []
    for volunteer in problem.volunteers:
        remaining_denominator = max(0.0, float(volunteer.capacity_hours))
        if remaining_denominator <= 0:
            utilizations.append(0.0)
            continue
        utilization = (float(volunteer.committed_hours) + assigned_effort.get(volunteer.id, 0.0)) / remaining_denominator
        utilizations.append(utilization)

    mean_utilization = sum(utilizations) / len(utilizations) if utilizations else 0.0
    workload_unfairness = sum(abs(u - mean_utilization) for u in utilizations)

    opportunities: list[float] = []
    for volunteer in problem.volunteers:
        denominator = max(1, int(volunteer.history_offers) + int(eligible_counts.get(volunteer.id, 0)))
        opportunity = (int(volunteer.history_offers) + accepted_count.get(volunteer.id, 0)) / denominator
        opportunities.append(opportunity)

    mean_opportunity = sum(opportunities) / len(opportunities) if opportunities else 0.0
    opportunity_unfairness = sum(abs(o - mean_opportunity) for o in opportunities)

    return workload_unfairness, opportunity_unfairness
