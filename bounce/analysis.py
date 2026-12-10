"""
Turn the two parsed matrices into everything the browser needs, in one pass.

The output is a single JSON-serialisable dict. Keeping it to one payload means
the front end never has to orchestrate several requests or hold partial state,
and the whole dashboard is reproducible from one saved file.

Three conventions are enforced here and relied on by the UI:

  * blank and observed-zero are different cell states and stay different. A
    blank cell was never reported. A 0.00% cell means the billing cycle had
    just opened when the extract ran. Both are excluded from statistics, but
    the UI renders and labels them differently, because conflating them is how
    "no data" gets read as "no bounce".
  * T and T+1 share one colour domain. Without that the two heatmaps look
    similar while describing different magnitudes.
  * coverage travels with the findings. Only about half the cells have five
    earlier cohorts at the same loan age, so "nothing flagged" is a statement
    about the assessed subset only.
"""
from __future__ import annotations

import datetime as dt
import statistics
from dataclasses import replace
from typing import Iterable

from .config import Config
from .detect import ScanResult, Thresholds, scan, spread_series
from .tableau import Matrices, calendar_month, cohort_key

Key = tuple[str, int]

# Metric identifiers shared with the front end.
M_T = "t"
M_T_PLUS = "t_plus"
M_RESOLVED = "resolved_pct"
M_RATIO = "ratio"
M_SPREAD = "spread_pp"

# Multiplier on the percentage-point materiality floor, per metric unit.
METRIC_MATERIALITY_SCALE = {
    M_T: 1.0,          # percent
    M_T_PLUS: 1.0,     # percent
    M_RESOLVED: 1.0,   # percent of T bounce
    M_SPREAD: 1.0,     # percentage points
    M_RATIO: 0.01,     # dimensionless 0..1, so 2.0pp becomes 0.02
}


def _round(v, digits: int = 3):
    return None if v is None else round(v, digits)


def _finite(values: Iterable) -> list[float]:
    return [v for v in values if v is not None]


def _domain(values: Iterable) -> list[float] | None:
    vals = _finite(values)
    if not vals:
        return None
    lo, hi = min(vals), max(vals)
    if lo == hi:                      # flat metric: give the scale some width
        pad = abs(lo) * 0.05 or 1.0
        return [round(lo - pad, 4), round(hi + pad, 4)]
    return [round(lo, 4), round(hi, 4)]


# --------------------------------------------------------------- cell states
def cell_states(matrices: Matrices, cohorts: list[str], mobs: list[int]
                ) -> tuple[list[list[str]], set[Key], int, int]:
    """Per-cell state grid plus the set of cells statistics must skip."""
    states: list[list[str]] = []
    skip: set[Key] = set()
    zeros = blanks = 0
    for cohort in cohorts:
        row = []
        for mob in mobs:
            rec = matrices.t.get((cohort, mob))
            if rec is None or rec.get("bounce_pct") is None:
                row.append("blank")
                blanks += 1
            elif rec.get("is_observed_zero"):
                row.append("zero")
                skip.add((cohort, mob))
                zeros += 1
            else:
                row.append("ok")
        states.append(row)
    return states, skip, zeros, blanks


# ------------------------------------------------------------------- metrics
def metric_values(matrices: Matrices, skip: set[Key]) -> dict[str, dict[Key, float]]:
    """Compute every per-cell metric, keyed by (cohort, mob).

    Resolution metrics need both matrices and a non-zero T, so they are sparser
    than T itself. That sparsity is real information and is rendered as such.
    """
    t_vals: dict[Key, float] = {}
    tp_vals: dict[Key, float] = {}
    resolved: dict[Key, float] = {}
    ratio: dict[Key, float] = {}
    spread: dict[Key, float] = {}

    for key, rec in matrices.t.items():
        pct = rec.get("bounce_pct")
        if pct is None or key in skip:
            continue
        t_vals[key] = pct

    for key, rec in matrices.t_plus.items():
        pct = rec.get("bounce_pct")
        # `skip` holds cells whose T reading was a just-opened cycle. There is
        # no first-presentation outcome to compare against, so the T+1 reading
        # for that cell is not interpretable either.
        if pct is None or key in skip:
            continue
        tp_vals[key] = pct

    for key, t_val in t_vals.items():
        tp_val = tp_vals.get(key)
        if tp_val is None or t_val == 0:
            continue
        spread[key] = t_val - tp_val
        ratio[key] = tp_val / t_val
        resolved[key] = (t_val - tp_val) / t_val * 100

    return {M_T: t_vals, M_T_PLUS: tp_vals, M_RESOLVED: resolved,
            M_RATIO: ratio, M_SPREAD: spread}


GRID_META = {
    M_T: {
        "label": "Bounce % T (POS)",
        "short": "T",
        "unit": "%",
        "cmap": "RdYlGn_r",
        "help": "First presentation. Red is worse.",
    },
    M_T_PLUS: {
        "label": "Bounce % T+1 (POS)",
        "short": "T+1",
        "unit": "%",
        "cmap": "RdYlGn_r",
        "help": "After the next presentation. Red is worse. Same colour "
                "domain as T so the two panels are comparable.",
    },
    M_RESOLVED: {
        "label": "Resolved by T+1 (% of T bounce)",
        "short": "resolved %",
        "unit": "%",
        "cmap": "RdYlGn",
        "help": "(T \u2212 T+1) / T. The share of first-presentation bounce "
                "that cleared on re-presentation. Green is better.",
    },
    M_RATIO: {
        "label": "T+1 / T (unresolved share)",
        "short": "T+1 / T",
        "unit": "\u00d7",
        "cmap": "RdYlGn_r",
        "help": "The ratio of the two matrices. 0.65 means 65% of the T "
                "bounce was still bouncing at T+1. Red is worse.",
    },
    M_SPREAD: {
        "label": "T \u2212 T+1 (pp resolved)",
        "short": "spread pp",
        "unit": "pp",
        "cmap": "RdYlGn",
        "help": "Absolute percentage points that cleared. Green is better. "
                "Large spread with a flat T+1 points at presentation timing "
                "rather than credit quality.",
    },
}


def build_grids(values: dict[str, dict[Key, float]],
                cohorts: list[str], mobs: list[int]) -> dict:
    grids = {}
    for metric, meta in GRID_META.items():
        table = values[metric]
        rows = [[_round(table.get((c, m)), 4) for m in mobs] for c in cohorts]
        grids[metric] = {**meta,
                         "metric": metric,
                         "values": rows,
                         "domain": _domain(table.values())}

    shared = _domain(list(values[M_T].values()) + list(values[M_T_PLUS].values()))
    grids[M_T]["shared_domain"] = shared
    grids[M_T_PLUS]["shared_domain"] = shared
    return grids


def build_cells(matrices: Matrices, values: dict[str, dict[Key, float]],
                cohorts: list[str], mobs: list[int]) -> list[list[dict | None]]:
    """Per-cell detail for tooltips. None where the cell was never reported."""
    out: list[list[dict | None]] = []
    for cohort in cohorts:
        row: list[dict | None] = []
        for mob in mobs:
            key = (cohort, mob)
            t_rec = matrices.t.get(key)
            if t_rec is None:
                row.append(None)
                continue
            tp_rec = matrices.t_plus.get(key) or {}
            row.append({
                "cohort": cohort,
                "mob": mob,
                "calendar": calendar_month(cohort, mob),
                "t": _round(t_rec.get("bounce_pct"), 4),
                "t_display": t_rec.get("bounce_pct_display") or None,
                "t_plus": _round(tp_rec.get("bounce_pct"), 4),
                "t_plus_display": tp_rec.get("bounce_pct_display") or None,
                "resolved_pct": _round(values[M_RESOLVED].get(key), 1),
                "ratio": _round(values[M_RATIO].get(key), 4),
                "spread_pp": _round(values[M_SPREAD].get(key), 3),
                "t_bounced_m": _round(t_rec.get("bounced_m"), 2),
                "t_plus_bounced_m": _round(tp_rec.get("bounced_m"), 2),
                "base_m": _round(t_rec.get("base_m"), 2),
                "roi": _round(t_rec.get("wt_avg_roi"), 3),
                "tenor": _round(t_rec.get("wt_avg_tenor"), 2),
                "rem_pos_pct": _round(t_rec.get("rem_pos_pct"), 3),
            })
        out.append(row)
    return out


def rings_grid(result: ScanResult, cohorts: list[str], mobs: list[int]
               ) -> list[list[dict | None]]:
    """Map findings onto grid positions for the ring overlay."""
    by_cell = result.by_cell
    return [[_ring(by_cell.get((c, m))) for m in mobs] for c in cohorts]


def _ring(finding: dict | None) -> dict | None:
    if finding is None:
        return None
    return {
        "direction": finding["direction"],
        "detector": finding["detector"],
        "z": finding["z"],
        "local_z": finding["local_z"],
        "deviation_pp": finding["deviation_pp"],
        "median": finding["median"],
        "history_n": finding["history_n"],
    }


# -------------------------------------------------------------------- series
def mob_profiles(matrices: Matrices, cohorts: list[str], mobs: list[int],
                 flagged: set[str]) -> list[dict]:
    """Ageing curves: one line per cohort across loan age.

    This is the view that separates the two explanations. If the elevated
    cohorts sit above the pack at every age, they were different at
    origination. If every cohort bends at the same calendar point, something
    hit the whole book at once.
    """
    out = []
    for cohort in cohorts:
        t_row, tp_row = [], []
        for mob in mobs:
            t_rec = matrices.t.get((cohort, mob))
            tp_rec = matrices.t_plus.get((cohort, mob))
            ok = t_rec is not None and not t_rec.get("is_observed_zero")
            t_row.append(_round(t_rec.get("bounce_pct"), 3) if ok else None)
            tp_row.append(_round(tp_rec.get("bounce_pct"), 3)
                          if ok and tp_rec else None)
        out.append({"cohort": cohort, "flagged": cohort in flagged,
                    "t": t_row, "t_plus": tp_row})
    return out


def mob_summary(values: dict[str, dict[Key, float]], mobs: list[int]) -> list[dict]:
    """Per-loan-age averages, so the gap can be read across the whole matrix."""
    out = []
    for mob in mobs:
        t_vals = [v for (c, m), v in values[M_T].items() if m == mob]
        tp_vals = [v for (c, m), v in values[M_T_PLUS].items() if m == mob]
        spread = [v for (c, m), v in values[M_SPREAD].items() if m == mob]
        resolved = [v for (c, m), v in values[M_RESOLVED].items() if m == mob]
        out.append({
            "mob": mob,
            "n": len(t_vals),
            "n_paired": len(spread),
            "median_t": _round(statistics.median(t_vals), 3) if t_vals else None,
            "median_t_plus": _round(statistics.median(tp_vals), 3) if tp_vals else None,
            "median_spread_pp": _round(statistics.median(spread), 3) if spread else None,
            "median_resolved_pct": _round(statistics.median(resolved), 1) if resolved else None,
        })
    return out


def drivers(matrices: Matrices, cohorts: list[str], mob: int) -> list[dict]:
    """Is the move real money, or a shrinking denominator?

    A rate can rise because more rupees bounced or because the base shrank.
    Comparing each cohort with the previous one at the same loan age separates
    the two. Only the numerator case is money.
    """
    out = []
    previous = None
    for cohort in cohorts:
        rec = matrices.t.get((cohort, mob))
        if rec is None or rec.get("is_observed_zero"):
            continue
        num, den = rec.get("bounced_m"), rec.get("base_m")
        entry = {
            "cohort": cohort, "mob": mob,
            "rate": _round(rec.get("bounce_pct"), 3),
            "bounced_m": _round(num, 2), "base_m": _round(den, 2),
            "num_chg_pct": None, "den_chg_pct": None, "driver": None,
        }
        if previous and None not in (num, den, previous[0], previous[1]) \
                and previous[0] and previous[1]:
            num_chg = (num - previous[0]) / previous[0] * 100
            den_chg = (den - previous[1]) / previous[1] * 100
            entry["num_chg_pct"] = round(num_chg, 1)
            entry["den_chg_pct"] = round(den_chg, 1)
            entry["driver"] = ("numerator" if abs(num_chg) > abs(den_chg)
                               else "denominator")
        out.append(entry)
        if num is not None and den is not None:
            previous = (num, den)
    return out


# ---------------------------------------------------------------- shape test
def shape_test(result: ScanResult) -> dict:
    """Decide whether the flagged cells form a block or a stripe.

    This is the question that decides ownership, so it is computed from the
    data rather than asserted.

      horizontal block  the same cohorts flagged at many loan ages, which is
                        many different calendar months -> those loans were
                        different when they were written -> credit policy and
                        the product owner
      diagonal stripe   many cohorts flagged in the same calendar month -> one
                        event hit the whole book -> collections, a due-date
                        change, a system issue

    A single month's operational event cannot flag one cohort at six different
    loan ages, because those are six different months. That asymmetry is what
    makes the test work.
    """
    above = [f for f in result.findings if f["direction"] == "above"]
    by_cohort: dict[str, list[dict]] = {}
    by_calendar: dict[str, list[dict]] = {}
    for f in above:
        by_cohort.setdefault(f["cohort"], []).append(f)
        by_calendar.setdefault(calendar_month(f["cohort"], f["mob"]), []).append(f)

    cohort_rows = sorted(
        ({"cohort": cohort,
          "cells": len(items),
          "mobs": sorted(i["mob"] for i in items),
          "calendar_months": sorted({calendar_month(cohort, i["mob"])
                                     for i in items}),
          "worst_deviation_pp": max(i["deviation_pp"] for i in items)}
         for cohort, items in by_cohort.items()),
        key=lambda r: (-r["cells"], cohort_key(r["cohort"])))

    calendar_rows = sorted(
        ({"calendar": month,
          "cells": len(items),
          "cohorts": sorted({i["cohort"] for i in items}, key=cohort_key)}
         for month, items in by_calendar.items()),
        key=lambda r: (-r["cells"], r["calendar"]))

    block_evidence = stripe_evidence = False
    top_cohort = cohort_rows[0] if cohort_rows else None
    top_calendar = calendar_rows[0] if calendar_rows else None
    if top_cohort and top_cohort["cells"] >= 3 \
            and len(top_cohort["calendar_months"]) >= 3:
        block_evidence = True
    if top_calendar and top_calendar["cells"] >= 3 \
            and len(top_calendar["cohorts"]) >= 3:
        stripe_evidence = True

    if block_evidence and not stripe_evidence:
        verdict = "horizontal block"
        phrase = "a horizontal block"
        owner = "credit policy / product owner"
        detail = ("underwriting or product mix: the flagged loans were "
                  "different from the day they were written")
    elif stripe_evidence and not block_evidence:
        verdict = "diagonal stripe"
        phrase = "a diagonal stripe"
        owner = "collections / operations"
        detail = ("one calendar event hit every cohort at once: a due-date "
                  "change, a mandate or presentation problem, a system issue")
    elif block_evidence and stripe_evidence:
        verdict = "mixed"
        phrase = "both a horizontal block and a diagonal stripe"
        owner = "credit policy and collections jointly"
        detail = ("both patterns are present, so neither explanation accounts "
                  "for the findings on its own. The block says some cohorts "
                  "were written worse; the stripe says a calendar event hit "
                  "the book as well. Separating them needs both owners")
    else:
        verdict = "inconclusive"
        phrase = "no clear pattern"
        owner = "nobody yet"
        detail = ("too few flagged cells to form either pattern; treat the "
                  "findings as isolated until more cohorts age")

    return {
        "verdict": verdict,
        "phrase": phrase,
        "owner": owner,
        "detail": detail,
        "block_evidence": block_evidence,
        "stripe_evidence": stripe_evidence,
        "flagged_above": len(above),
        "flagged_below": len(result.findings) - len(above),
        "by_cohort": cohort_rows,
        "by_calendar": calendar_rows[:12],
    }


# ------------------------------------------------------------------- payload
def build_payload(matrices: Matrices, cfg: Config) -> dict:
    """The complete dashboard payload."""
    from .narrative import build_narrative, cohort_verdicts

    cohorts, mobs = matrices.cohorts, matrices.mobs
    if not cohorts or not mobs:
        raise ValueError("no cells in scope: check the cohort window in Config")

    thresholds = Thresholds.from_config(cfg)
    states, skip, zeros, blanks = cell_states(matrices, cohorts, mobs)
    values = metric_values(matrices, skip)

    # The same rule runs over every metric so each heatmap can carry its own
    # rings. The materiality floor is expressed in percentage points, so the
    # ratio metric -- which lives on a 0..1 scale -- needs it rescaled, or it
    # could never clear the floor and would silently never flag anything.
    scans = {}
    for metric in (M_T, M_T_PLUS, M_RESOLVED, M_RATIO, M_SPREAD):
        metric_thresholds = replace(
            thresholds,
            materiality=thresholds.materiality * METRIC_MATERIALITY_SCALE[metric])
        scans[metric] = scan(values[metric], thresholds=metric_thresholds,
                             skip=set(), cohorts=cohorts, mobs=mobs,
                             metric=metric)

    flagged_cohorts = {f["cohort"] for f in scans[M_T].findings
                       if f["direction"] == "above"}
    focus_mob = _default_focus_mob(values[M_SPREAD], mobs)

    series_by_mob = {
        str(mob): spread_series(matrices.t, matrices.t_plus, mob, thresholds)
        for mob in mobs
    }
    shape = shape_test(scans[M_T])
    driver_rows = drivers(matrices, cohorts, focus_mob)
    verdicts = cohort_verdicts(scans[M_T], driver_rows,
                               series_by_mob[str(focus_mob)], cohorts)

    totals_t = scans[M_T].totals()
    payload = {
        "meta": {
            "source_as_of_utc": matrices.source_as_of_utc,
            "retrieved_at_utc": matrices.retrieved_at_utc,
            "generated_at_utc": dt.datetime.now(dt.timezone.utc)
                                  .replace(microsecond=0).isoformat(),
            "origin": matrices.origin,
            "cache_file": matrices.cache_file,
            "worksheets": list(matrices.worksheets),
            "measure": matrices.measure or cfg.measure,
            "measures": [dict(m) for m in matrices.measures_available],
            "filters": dict(matrices.filters or {}),
            "scope": cfg.scope(),
            "rule": cfg.rule_settings(),
            "focus_mob": focus_mob,
            "counts": {
                "cohorts": len(cohorts),
                "mobs": len(mobs),
                "cells_total": len(cohorts) * len(mobs),
                "cells_reported": len(matrices.t),
                "cells_t_usable": len(values[M_T]),
                "cells_paired": len(values[M_SPREAD]),
                "observed_zeros": zeros,
                "blanks": blanks,
                "assessed": totals_t["assessed"],
                "findings_t": len(scans[M_T].findings),
                "findings_t_plus": len(scans[M_T_PLUS].findings),
                "findings_resolved": len(scans[M_RESOLVED].findings),
            },
            "caveats": _caveats(cfg, totals_t, matrices),
        },
        "cohorts": cohorts,
        "mobs": mobs,
        "states": states,
        "cells": build_cells(matrices, values, cohorts, mobs),
        "grids": build_grids(values, cohorts, mobs),
        "rings": {metric: rings_grid(scans[metric], cohorts, mobs)
                  for metric in scans},
        "findings": {metric: scans[metric].findings for metric in scans},
        "coverage": scans[M_T].coverage,
        "series": {
            "by_mob": series_by_mob,
            "profiles": mob_profiles(matrices, cohorts, mobs, flagged_cohorts),
            "mob_summary": mob_summary(values, mobs),
        },
        "drivers": driver_rows,
        "verdicts": verdicts,
    }
    payload["narrative"] = build_narrative(payload, shape, cfg)
    payload["shape"] = shape
    return payload


def _default_focus_mob(spread: dict[Key, float], mobs: list[int]) -> int:
    """The loan age with the most paired observations, preferring MOB 1.

    MOB 1 is the only column every cohort has reached, which makes it the
    fairest comparison point.
    """
    if not mobs:
        return 1
    counts = {mob: sum(1 for (_, m) in spread if m == mob) for mob in mobs}
    if counts.get(1, 0) >= 2:
        return 1
    best = max(counts.items(), key=lambda kv: (kv[1], -kv[0]))
    return best[0] if best[1] else mobs[0]


def _scope_caveat(cfg: Config) -> str:
    """What slice of the book these numbers describe.

    Only Zone and Partner Name reach the matrix; Cohort, MOB, Bounce Flag,
    Select View, NACH Status, State and Region are accepted by the server and
    then dropped. So the measure and the remaining filters really are fixed at
    whatever the view was saved with, and saying otherwise would overstate
    what the reader is looking at.
    """
    selected = cfg.filters
    if selected:
        applied = ", ".join(f"{k} = {v}" for k, v in selected.items())
        return (f"Filtered slice: {applied}. Tableau applied this "
                f"server-side, so every number here describes that slice "
                f"only, not the whole portfolio. Measure {cfg.mode_label}; "
                f"Bounce Flag, NACH Status and Select View remain fixed at "
                f"the saved view state because those filters do not reach "
                f"this matrix.")
    return (f"Unfiltered: the saved view state, which is partner "
            f"{cfg.partner_label}, measure {cfg.mode_label}, everything else "
            f"unrestricted. Zone and Partner can be re-cut from the header. "
            f"Bounce Flag, NACH Status, Select View, State, Region, Cohort "
            f"and MOB are accepted by the server and then silently dropped "
            f"on this matrix, so they are not offered.")


def _caveats(cfg: Config, totals: dict, matrices: Matrices) -> list[str]:
    assessed, planned = totals["assessed"], totals["planned"]
    return [
        f"Thresholds are not risk-approved. Rule {cfg.rule_version}: "
        f"z \u2265 {cfg.z_threshold}, deviation \u2265 {cfg.materiality_pp}pp, "
        f"at least {cfg.min_history} earlier cohorts. Defaults chosen to be "
        f"defensible, not signed off.",
        f"Only {assessed} of {planned} cell slots were statistically "
        f"assessable. An all-clear applies to the assessed subset only.",
        "Blank and 0.00% are different. A blank cell was never reported; a "
        "0.00% cell means the billing cycle had just opened. Neither is an "
        "improvement and neither enters the statistics.",
        "All timestamps are UTC. The source label tracks the Tableau "
        "datasource update time; reading it as IST is a 5.5 hour error.",
        _scope_caveat(cfg),
        "The number of cohorts shrinks as loan age grows, so a high-MOB "
        "column describes old vintages only.",
        "The T+1 worksheet carries no POS base of its own. Its denominator is "
        "the POS base from the T worksheet, which reproduces the displayed "
        "T+1 percentage on every paired cell.",
    ] + ([f"Live fetch unavailable. Showing the cached extract "
          f"{matrices.cache_file}."] if matrices.origin == "cache" else [])
