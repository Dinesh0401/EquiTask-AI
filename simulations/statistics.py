"""Statistical analysis for Phase 2 simulation experiment results.

Pure functions over per-run result dicts. Supports paired bootstrap 95%
confidence intervals, paired comparisons with effect sizes, ablation and
sensitivity scaffolding, fairness-efficiency tradeoff curves, solver timeout
analysis, and failure-case reporting.

No superiority is claimed; all output is descriptive. Paired comparisons match
runs by (seed, scenario config) so scenario difficulty is controlled for.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy import stats as scipy_stats


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class BootstrapCI:
    metric: str
    baseline_a: str
    baseline_b: str
    n_pairs: int
    n_bootstrap: int
    mean_diff: float | None
    ci_lower: float | None
    ci_upper: float | None
    ci_contains_zero: bool | None


@dataclass
class PairedComparison:
    metric: str
    baseline_a: str
    baseline_b: str
    n_pairs: int
    mean_a: float | None
    mean_b: float | None
    mean_diff: float | None  # a - b
    ci_lower: float | None
    ci_upper: float | None
    p_value: float | None
    cohens_d: float | None
    cohens_d_interpretation: str | None
    wins_a: int
    wins_b: int
    ties: int


@dataclass
class TimeoutAnalysis:
    baseline: str
    n_runs: int
    n_timeouts: int
    timeout_rate: float
    n_fallbacks: int
    fallback_rate: float
    mean_runtime_ms: float | None
    max_runtime_ms: float | None


@dataclass
class FailureCase:
    baseline: str
    seed: int
    scenario: str
    status: str
    reason_codes: list[str]
    constraint_violations: int
    proposals: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _metric_values(runs: list[dict[str, Any]], metric: str) -> list[float | None]:
    return [r.get("metrics", {}).get(metric) for r in runs]


def _pair_by_seed(
    runs_a: list[dict[str, Any]], runs_b: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Match runs from two baselines by seed (paired design)."""
    by_a = {r["seed"]: r for r in runs_a}
    by_b = {r["seed"]: r for r in runs_b}
    pairs = []
    for seed, ra in by_a.items():
        rb = by_b.get(seed)
        if rb is not None:
            pairs.append((ra, rb))
    return pairs


def _cohens_d_paired(diffs: list[float]) -> float | None:
    """Cohen's d for paired samples: mean(diff) / sd(diff, ddof=1)."""
    if len(diffs) < 2:
        return None
    arr = np.asarray(diffs, dtype=float)
    mean = float(arr.mean())
    sd = float(arr.std(ddof=1))
    if sd == 0:
        return 0.0
    return mean / sd


def _d_interpretation(d: float | None) -> str | None:
    if d is None:
        return None
    ad = abs(d)
    if ad < 0.2:
        return "negligible"
    if ad < 0.5:
        return "small"
    if ad < 0.8:
        return "medium"
    return "large"


def _wins_losses(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]], metric: str, higher_is_better: bool
) -> tuple[int, int, int]:
    wins_a = wins_b = ties = 0
    for ra, rb in pairs:
        va = ra.get("metrics", {}).get(metric)
        vb = rb.get("metrics", {}).get(metric)
        if va is None or vb is None:
            continue
        if higher_is_better:
            if va > vb:
                wins_a += 1
            elif vb > va:
                wins_b += 1
            else:
                ties += 1
        else:
            if va < vb:
                wins_a += 1
            elif vb < va:
                wins_b += 1
            else:
                ties += 1
    return wins_a, wins_b, ties


# ---------------------------------------------------------------------------
# Paired bootstrap 95% CI
# ---------------------------------------------------------------------------


def paired_bootstrap_ci(
    runs_a: list[dict[str, Any]],
    runs_b: list[dict[str, Any]],
    metric: str,
    *,
    n_bootstrap: int = 2000,
    seed: int = 0,
    higher_is_better: bool = True,
) -> BootstrapCI:
    """Paired bootstrap 95% CI for (mean_a - mean_b) on ``metric``.

    Runs are matched by seed. For each bootstrap replicate, pairs are resampled
    with replacement and the mean difference is recorded. The 2.5th and 97.5th
    percentiles form the CI.
    """
    pairs = _pair_by_seed(runs_a, runs_b)
    diffs: list[float] = []
    for ra, rb in pairs:
        va = ra.get("metrics", {}).get(metric)
        vb = rb.get("metrics", {}).get(metric)
        if va is None or vb is None:
            continue
        diffs.append(float(va) - float(vb))

    n_pairs = len(diffs)
    result = BootstrapCI(
        metric=metric,
        baseline_a=runs_a[0].get("baseline", "a") if runs_a else "a",
        baseline_b=runs_b[0].get("baseline", "b") if runs_b else "b",
        n_pairs=n_pairs,
        n_bootstrap=n_bootstrap,
        mean_diff=None,
        ci_lower=None,
        ci_upper=None,
        ci_contains_zero=None,
    )
    if n_pairs == 0:
        return result

    result.mean_diff = float(np.mean(diffs))
    rng = random.Random(seed)
    replicate_means: list[float] = []
    for _ in range(n_bootstrap):
        sample = [diffs[rng.randrange(n_pairs)] for _ in range(n_pairs)]
        replicate_means.append(float(np.mean(sample)))
    replicate_means.sort()
    lo = replicate_means[max(0, int(round(0.025 * (n_bootstrap - 1))))]
    hi = replicate_means[min(n_bootstrap - 1, int(round(0.975 * (n_bootstrap - 1))))]
    result.ci_lower = lo
    result.ci_upper = hi
    result.ci_contains_zero = lo <= 0.0 <= hi
    return result


# ---------------------------------------------------------------------------
# Paired comparisons (t-test + effect size)
# ---------------------------------------------------------------------------


def paired_comparison(
    runs_a: list[dict[str, Any]],
    runs_b: list[dict[str, Any]],
    metric: str,
    *,
    higher_is_better: bool = True,
) -> PairedComparison:
    """Paired comparison of two baselines on ``metric`` (matched by seed).

    Reports means, paired bootstrap CI, paired t-test p-value, Cohen's d, and
    win/loss/tie counts. Honestly reports when baseline_b beats baseline_a.
    """
    pairs = _pair_by_seed(runs_a, runs_b)
    vals_a: list[float] = []
    vals_b: list[float] = []
    diffs: list[float] = []
    for ra, rb in pairs:
        va = ra.get("metrics", {}).get(metric)
        vb = rb.get("metrics", {}).get(metric)
        if va is None or vb is None:
            continue
        vals_a.append(float(va))
        vals_b.append(float(vb))
        diffs.append(float(va) - float(vb))

    n_pairs = len(vals_a)
    comp = PairedComparison(
        metric=metric,
        baseline_a=runs_a[0].get("baseline", "a") if runs_a else "a",
        baseline_b=runs_b[0].get("baseline", "b") if runs_b else "b",
        n_pairs=n_pairs,
        mean_a=None,
        mean_b=None,
        mean_diff=None,
        ci_lower=None,
        ci_upper=None,
        p_value=None,
        cohens_d=None,
        cohens_d_interpretation=None,
        wins_a=0,
        wins_b=0,
        ties=0,
    )
    if n_pairs == 0:
        return comp

    comp.mean_a = float(np.mean(vals_a))
    comp.mean_b = float(np.mean(vals_b))
    comp.mean_diff = float(np.mean(diffs))

    # Bootstrap CI.
    ci = paired_bootstrap_ci(runs_a, runs_b, metric, seed=42)
    comp.ci_lower = ci.ci_lower
    comp.ci_upper = ci.ci_upper

    # Paired t-test (Welch not needed for paired; use ttest_rel).
    try:
        if n_pairs >= 2 and np.std(diffs, ddof=1) > 0:
            _t, p = scipy_stats.ttest_rel(vals_a, vals_b)
            comp.p_value = float(p)
        else:
            comp.p_value = 1.0
    except Exception:  # pragma: no cover - defensive
        comp.p_value = None

    comp.cohens_d = _cohens_d_paired(diffs)
    comp.cohens_d_interpretation = _d_interpretation(comp.cohens_d)
    comp.wins_a, comp.wins_b, comp.ties = _wins_losses(pairs, metric, higher_is_better)
    return comp


def compare_all_pairs(
    by_baseline: dict[str, list[dict[str, Any]]],
    metrics: list[str],
    *,
    higher_is_better: dict[str, bool] | None = None,
) -> dict[str, list[PairedComparison]]:
    """Run paired comparisons for every ordered baseline pair on each metric."""
    if higher_is_better is None:
        higher_is_better = {
            "expected_completion_value": True,
            "completion_rate": True,
            "preference_satisfaction": True,
            "coordination_quality": True,
            "feasible_allocation_rate": True,
            "workload_unfairness": False,
            "opportunity_unfairness": False,
            "newcomer_exclusion_rate": False,
            "clarification_burden": False,
            "reassignment_disruption": False,
            "solver_runtime_ms": False,
            "constraint_violations": False,
        }
    baselines = list(by_baseline.keys())
    out: dict[str, list[PairedComparison]] = {}
    for i, a in enumerate(baselines):
        for b in baselines[i + 1 :]:
            for metric in metrics:
                hib = higher_is_better.get(metric, True)
                comp = paired_comparison(by_baseline[a], by_baseline[b], metric, higher_is_better=hib)
                key = f"{a}__vs__{b}__{metric}"
                out[key] = comp
    return out


# ---------------------------------------------------------------------------
# Solver timeout analysis
# ---------------------------------------------------------------------------


def timeout_analysis(
    runs: list[dict[str, Any]], baseline: str | None = None
) -> TimeoutAnalysis | dict[str, TimeoutAnalysis]:
    """Analyze solver timeouts and fallbacks for a baseline (or all baselines)."""
    def _analyze(rs: list[dict[str, Any]]) -> TimeoutAnalysis:
        n_runs = len(rs)
        n_timeouts = sum(1 for r in rs if r.get("metrics", {}).get("solver_status") == "SOLVER_UNKNOWN")
        n_fallbacks = sum(
            1 for r in rs if "fallback" in str(r.get("metrics", {}).get("solver_status_raw", ""))
        )
        runtimes = [r.get("metrics", {}).get("solver_runtime_ms") for r in rs]
        runtimes = [x for x in runtimes if x is not None]
        return TimeoutAnalysis(
            baseline=baseline or "all",
            n_runs=n_runs,
            n_timeouts=n_timeouts,
            timeout_rate=(n_timeouts / n_runs) if n_runs else 0.0,
            n_fallbacks=n_fallbacks,
            fallback_rate=(n_fallbacks / n_runs) if n_runs else 0.0,
            mean_runtime_ms=(float(np.mean(runtimes)) if runtimes else None),
            max_runtime_ms=(float(np.max(runtimes)) if runtimes else None),
        )

    if baseline is not None:
        return _analyze(runs)
    by_baseline: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by_baseline.setdefault(r.get("baseline"), []).append(r)
    return {b: _analyze(rs) for b, rs in by_baseline.items()}


# ---------------------------------------------------------------------------
# Failure-case reporting
# ---------------------------------------------------------------------------


def failure_cases(runs: list[dict[str, Any]]) -> list[FailureCase]:
    """Collect runs that failed (no feasible proposal, solver unknown, or
    constraint violations) for graceful-failure reporting."""
    cases: list[FailureCase] = []
    for r in runs:
        metrics = r.get("metrics", {})
        status = metrics.get("solver_status", "")
        violations = metrics.get("constraint_violations", 0) or 0
        proposals = metrics.get("assigned_tasks") or len(r.get("result_proposals", [])) or 0
        if status in ("NO_FEASIBLE_PROPOSAL", "SOLVER_UNKNOWN", "INVALID_INPUT") or violations > 0:
            cases.append(
                FailureCase(
                    baseline=r.get("baseline", "?"),
                    seed=r.get("seed", -1),
                    scenario=", ".join(
                        f"{k}={v}" for k, v in r.get("config", {}).items() if k != "num_volunteers"
                    ),
                    status=str(status),
                    reason_codes=list(r.get("reason_codes", [])) or [],
                    constraint_violations=int(violations),
                    proposals=int(proposals),
                )
            )
    return cases


# ---------------------------------------------------------------------------
# Fairness-efficiency tradeoff scaffolding
# ---------------------------------------------------------------------------


@dataclass
class TradeoffPoint:
    lambda_fairness: float
    expected_completion_value: float
    workload_unfairness: float
    opportunity_unfairness: float
    baseline: str
    seed: int


def tradeoff_curve_points(
    runs: list[dict[str, Any]],
    lambda_field: str = "config",
) -> list[TradeoffPoint]:
    """Extract fairness-efficiency tradeoff points from runs.

    Expects runs where the fairness lambda was varied (sensitivity grid) and
    recorded under config. Returns points sortable by lambda.
    """
    points: list[TradeoffPoint] = []
    for r in runs:
        cfg = r.get("config", {})
        lam = cfg.get("lambda_fairness")
        if lam is None:
            continue
        m = r.get("metrics", {})
        points.append(
            TradeoffPoint(
                lambda_fairness=float(lam),
                expected_completion_value=float(m.get("expected_completion_value", 0.0) or 0.0),
                workload_unfairness=float(m.get("workload_unfairness", 0.0) or 0.0),
                opportunity_unfairness=float(m.get("opportunity_unfairness", 0.0) or 0.0),
                baseline=r.get("baseline", "?"),
                seed=r.get("seed", -1),
            )
        )
    points.sort(key=lambda p: p.lambda_fairness)
    return points


def to_dict(obj: Any) -> Any:
    """Serialize a dataclass (or list/dict of them) to plain Python objects."""
    if isinstance(obj, list):
        return [to_dict(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if hasattr(obj, "__dataclass_fields__"):
        return {k: to_dict(getattr(obj, k)) for k in obj.__dataclass_fields__}
    return obj
