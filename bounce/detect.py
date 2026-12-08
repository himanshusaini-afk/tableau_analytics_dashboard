"""
Vertical (same-MOB vintage) anomaly detection.

Ported from `cohort_bounce_T_POS/anomaly.py`. The statistics are unchanged; the
thresholds became arguments instead of module globals so the dashboard can
expose them without monkeypatching, and the scan works on any metric grid so
the same rule can run over T, over T+1, and over the resolution rate.

Two detectors, because they answer different questions:

  LEVEL  target vs ALL earlier cohorts at the same MOB.
         "Is this cohort unusual for this loan age, historically?"
         Weakness: if the whole book has shifted up, every recent cohort looks
         anomalous even though the shift itself is the story.

  LOCAL  target vs the trailing window of earlier cohorts at the same MOB.
         "Did this cohort jump relative to its immediate neighbours?"
         Weakness: a slow drift never trips it.

Both use median + MAD rather than mean + standard deviation. With n as low as
5, one outlier drags the mean and inflates sd, which then hides the next
outlier. MAD resists that.

Rules applied to every candidate:
  - history uses ONLY earlier cohorts, so the scan is walk-forward
  - observed 0.00% cells are excluded (the cycle just opened; not an outcome)
  - blank cells are excluded and counted separately
  - at least `min_history` distinct earlier cohorts are required
  - the deviation must clear `materiality_pp` as well as the z threshold

THRESHOLDS ARE NOT RISK-APPROVED. They are defaults chosen to be defensible,
not signed off by anyone. Tune them with the credit risk team.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from .tableau import cohort_key


@dataclass(frozen=True)
class Thresholds:
    min_history: int = 5
    materiality: float = 2.0
    z_threshold: float = 3.5
    local_window: int = 6

    @classmethod
    def from_config(cls, cfg) -> "Thresholds":
        return cls(min_history=cfg.min_history,
                   materiality=cfg.materiality_pp,
                   z_threshold=cfg.z_threshold,
                   local_window=cfg.local_window)


def modified_z(x: float, history: list[float]) -> tuple[float, float, float]:
    """Return (modified z, median, MAD), with MAD scaled to compare with sd.

    0.6745 is the Iglewicz & Hoaglin constant: it makes MAD a consistent
    estimator of sd for normal data, so the familiar 3.5 cutoff applies.
    """
    median = statistics.median(history)
    mad = statistics.median([abs(h - median) for h in history])
    if mad == 0:
        # Degenerate: identical history. Fall back to sd, else report no signal
        # rather than dividing by zero.
        sd = statistics.pstdev(history) if len(history) > 1 else 0.0
        if sd == 0:
            return 0.0, median, 0.0
        return (x - median) / sd, median, 0.0
    return 0.6745 * (x - median) / mad, median, mad


def column(values: dict[tuple[str, int], float | None],
           skip: set[tuple[str, int]],
           mob: int) -> list[tuple[str, float]]:
    """One MOB column read downwards, cleaned, oldest cohort first."""
    out = [(cohort, value)
           for (cohort, m), value in values.items()
           if m == mob and value is not None and (cohort, m) not in skip]
    return sorted(out, key=lambda pair: cohort_key(pair[0]))


@dataclass
class ScanResult:
    findings: list[dict] = field(default_factory=list)
    coverage: list[dict] = field(default_factory=list)
    # Cells that had enough history to be judged. Needed to tell "tested and
    # clean" apart from "never tested", which a findings list alone cannot do.
    assessed_cells: set[tuple[str, int]] = field(default_factory=set)

    @property
    def by_cell(self) -> dict[tuple[str, int], dict]:
        return {(f["cohort"], f["mob"]): f for f in self.findings}

    @property
    def assessed_cohorts(self) -> set[str]:
        return {cohort for cohort, _ in self.assessed_cells}

    def findings_for(self, cohort: str) -> list[dict]:
        return [f for f in self.findings if f["cohort"] == cohort]

    def totals(self) -> dict:
        return {
            "findings": len(self.findings),
            "above": sum(1 for f in self.findings if f["direction"] == "above"),
            "below": sum(1 for f in self.findings if f["direction"] == "below"),
            "planned": sum(c["planned"] for c in self.coverage),
            "assessed": sum(c["assessed"] for c in self.coverage),
            "observed_zeros": sum(c["observed_zeros"] for c in self.coverage),
            "blanks": sum(c["blanks"] for c in self.coverage),
        }


def scan(values: dict[tuple[str, int], float | None],
         *,
         thresholds: Thresholds,
         skip: set[tuple[str, int]] | None = None,
         cohorts: list[str] | None = None,
         mobs: list[int] | None = None,
         metric: str = "value") -> ScanResult:
    """Run both detectors over every MOB column of one metric.

    `values` maps (cohort, mob) -> metric value or None.
    `skip` holds cells that exist but must not be judged -- observed zeros.
    `cohorts` is the full cohort list, needed to count blanks honestly; without
    it, a cell that was never returned cannot be distinguished from one outside
    the scope.
    """
    skip = skip or set()
    all_mobs = mobs if mobs is not None else sorted({m for _, m in values})
    all_cohorts = cohorts if cohorts is not None else \
        sorted({c for c, _ in values}, key=cohort_key)

    result = ScanResult()
    for mob in all_mobs:
        series = column(values, skip, mob)
        present = {c for (c, m) in values if m == mob}
        zeros = sum(1 for key in skip if key[1] == mob)
        assessed = 0

        for i, (target, value) in enumerate(series):
            history = [v for _, v in series[:i]]
            if len(history) < thresholds.min_history:
                continue
            assessed += 1
            result.assessed_cells.add((target, mob))

            z, median, mad = modified_z(value, history)
            deviation = value - median
            level_hit = (abs(z) >= thresholds.z_threshold
                         and abs(deviation) >= thresholds.materiality)

            window = history[-thresholds.local_window:]
            lz, lmedian, lmad = modified_z(value, window)
            local_deviation = value - lmedian
            local_hit = (len(window) >= thresholds.min_history
                         and abs(lz) >= thresholds.z_threshold
                         and abs(local_deviation) >= thresholds.materiality)

            if not (level_hit or local_hit):
                continue

            detectors = [name for name, hit in
                         (("LEVEL", level_hit), ("LOCAL", local_hit)) if hit]
            result.findings.append({
                "metric": metric,
                "cohort": target,
                "mob": mob,
                "value": round(value, 4),
                "detector": "+".join(detectors),
                "detectors_hit": len(detectors),
                "median": round(median, 3),
                "mad": round(mad, 3),
                "deviation_pp": round(deviation, 3),
                "z": round(z, 2),
                "local_median": round(lmedian, 3),
                "local_mad": round(lmad, 3),
                "local_deviation_pp": round(local_deviation, 3),
                "local_z": round(lz, 2),
                "history_n": len(history),
                "direction": "above" if deviation > 0 else "below",
            })

        result.coverage.append({
            "mob": mob,
            "planned": len(all_cohorts),
            "present": len(present),
            "series_n": len(series),
            "assessed": assessed,
            "skipped_short_history": len(series) - assessed,
            "observed_zeros": zeros,
            "blanks": len(all_cohorts) - len(present),
        })

    # Strongest signal first, then by loan age, so the table reads usefully.
    result.findings.sort(key=lambda f: (-abs(f["z"]), f["mob"]))
    return result


def spread_series(t_cells: dict, tp_cells: dict, mob: int,
                  thresholds: Thresholds) -> list[dict]:
    """T vs T+1 down one MOB column, with the resolution rate.

    Three derived quantities, all per cohort at a fixed loan age:
      spread_pp     T - T+1, the percentage points that clear by the next
                    presentation
      resolved_pct  (T - T+1) / T * 100, the share of T bounce that cured
      spread_z      modified z of spread_pp against its own earlier history

    A widening spread with a flat T+1 suggests a presentation or mandate timing
    effect rather than credit deterioration. It is not proof of either.
    """
    rows: list[dict] = []
    ordered = sorted((key for key in t_cells if key[1] == mob),
                     key=lambda key: cohort_key(key[0]))
    for key in ordered:
        t_rec = t_cells[key]
        tp_rec = tp_cells.get(key)
        if t_rec.get("is_observed_zero") or t_rec.get("bounce_pct") is None:
            continue
        if tp_rec is None or tp_rec.get("bounce_pct") is None:
            continue
        t_val, tp_val = t_rec["bounce_pct"], tp_rec["bounce_pct"]
        rows.append({
            "cohort": key[0],
            "mob": mob,
            "t": round(t_val, 4),
            "t_plus": round(tp_val, 4),
            "spread_pp": round(t_val - tp_val, 3),
            "resolved_pct": round((t_val - tp_val) / t_val * 100, 1)
                            if t_val else None,
            "ratio": round(tp_val / t_val, 4) if t_val else None,
            "t_bounced_m": t_rec.get("bounced_m"),
            "t_plus_bounced_m": tp_rec.get("bounced_m"),
            "base_m": t_rec.get("base_m"),
            "spread_z": None,
            "spread_median": None,
        })

    spreads = [r["spread_pp"] for r in rows]
    for i, row in enumerate(rows):
        if i < thresholds.min_history:
            continue
        z, median, _ = modified_z(row["spread_pp"], spreads[:i])
        row["spread_z"] = round(z, 2)
        row["spread_median"] = round(median, 3)
    return rows
