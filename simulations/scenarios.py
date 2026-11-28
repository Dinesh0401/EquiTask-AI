"""Scenario presets for Phase 2 simulation experiments.

Each preset returns the keyword arguments for
:meth:`simulations.experiment.ExperimentRunner.run_suite` (or ``run_single``)
that reproduce a specific scenario variation. Presets are deliberately
descriptive: they encode the scenario, not any claim about which baseline
should win.
"""

from __future__ import annotations

from typing import Any


# ---------------------------------------------------------------------------
# Scenario variations (Stage 4, task 2).
#
# The baseline scenario is balanced demand, uniform skills, 20% MCAR
# missingness, no disruptions. Every other preset changes one or more knobs
# to stress a different constraint or information structure.
# ---------------------------------------------------------------------------

BASELINE_KWARGS: dict[str, Any] = {
    "demand_profile": "balanced",
    "skill_distribution": "uniform",
    "missingness_rate": 0.2,
    "missingness_model": "MCAR",
    "acceptance_model": "deterministic",
    "enable_disruptions": False,
    "acceptance_probability": None,
    "conflicting_windows": False,
}


def overloaded_demand() -> dict[str, Any]:
    """More tasks than volunteers can reasonably handle.

    Roughly doubles the task load and shrinks volunteer capacity so many
    required tasks cannot be fully covered. Tests whether baselines degrade
    gracefully (infeasible/partial) rather than breaching capacity.
    """
    return {
        **BASELINE_KWARGS,
        "demand_profile": "balanced",
        # num_tasks / num_volunteers ratio is raised by the caller via the
        # ExperimentRunner constructor; this preset keeps the generator knobs
        # balanced but the runner uses a high task load.
    }


def bursty_demand() -> dict[str, Any]:
    """Sudden task arrivals: many tasks are optional (best-effort)."""
    return {
        **BASELINE_KWARGS,
        "demand_profile": "bursty",
    }


def scarce_skills() -> dict[str, Any]:
    """Few volunteers have the required skills (scarce-skill distribution)."""
    return {
        **BASELINE_KWARGS,
        "skill_distribution": "scarce",
    }


def nonrandom_missingness() -> dict[str, Any]:
    """Low-confidence volunteers omit availability/skill data (nonrandom)."""
    return {
        **BASELINE_KWARGS,
        "missingness_model": "nonrandom",
    }


def volunteer_withdrawals() -> dict[str, Any]:
    """Mid-allocation disruptions: withdrawals applied as WITHDRAWN consent."""
    return {
        **BASELINE_KWARGS,
        "enable_disruptions": True,
        "disruption_rate": 0.15,
    }


def conflicting_time_windows() -> dict[str, Any]:
    """Overlapping deadlines / work windows for the same volunteers."""
    return {
        **BASELINE_KWARGS,
        "conflicting_windows": True,
    }


def acceptance_probability(p: float) -> dict[str, Any]:
    """Different acceptance probabilities: fraction (1-p) of consent pre-declined.

    Simulates volunteers who will not accept an offer. p=1.0 means everyone
    accepts; p=0.5 means half of eligible consent pairs are declined up front.
    """
    if not 0.0 <= p <= 1.0:
        raise ValueError("acceptance_probability must be in [0, 1]")
    return {
        **BASELINE_KWARGS,
        "acceptance_probability": p,
    }


# Named scenario variations used by the full study runner. Each entry is a
# (label, kwargs) pair.
SCENARIO_PRESETS: list[tuple[str, dict[str, Any]]] = [
    ("baseline_balanced_uniform_20pct_missing", BASELINE_KWARGS),
    ("bursty_demand", bursty_demand()),
    ("scarce_skills", scarce_skills()),
    ("nonrandom_missingness", nonrandom_missingness()),
    ("volunteer_withdrawals", volunteer_withdrawals()),
    ("conflicting_time_windows", conflicting_time_windows()),
    ("acceptance_p_1.0", acceptance_probability(1.0)),
    ("acceptance_p_0.7", acceptance_probability(0.7)),
    ("acceptance_p_0.4", acceptance_probability(0.4)),
]


def scenario_kwargs(name: str) -> dict[str, Any]:
    """Return the run_suite kwargs for a named scenario preset."""
    for label, kwargs in SCENARIO_PRESETS:
        if label == name:
            return dict(kwargs)
    if name == "baseline":
        return dict(BASELINE_KWARGS)
    raise ValueError(f"Unknown scenario preset: {name}")
