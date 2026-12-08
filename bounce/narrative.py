"""
Per-cohort verdicts and the generated explanation.

Both are computed from the data on every run rather than written down once, so
the dashboard cannot keep asserting last week's conclusion after the numbers
move.

The verdict ladder is adapted from the research notebook
`cohort_bounce_T_POS/business_verdict.ipynb`. That version weighed how many of
27 detection methods flagged a cohort and how stable each was under
leave-one-out resampling. Those methods need scikit-learn, ruptures and a
notebook run, and their outputs are not reproducible inside a web request, so
this version weighs the evidence it can actually recompute: whether both
vertical detectors agree, whether the finding repeats across loan ages, and
whether the rate moved because of the numerator or the denominator. That is
less evidence, and the UI says so.
"""
from __future__ import annotations

import statistics

from .config import Config

VERDICT_ORDER = ["ACT", "INVESTIGATE", "WATCH", "NOT ASSESSED",
                 "DISMISS", "NORMAL"]
VERDICT_COLOURS = {
    "ACT": "#c0392b",
    "INVESTIGATE": "#e67e22",
    "WATCH": "#f1c40f",
    "NOT ASSESSED": "#95a5a6",
    "DISMISS": "#5dade2",
    "NORMAL": "#d5dbdb",
}


def cohort_verdicts(scan_t, driver_rows: list[dict],
                    spread_rows: list[dict],
                    cohorts: list[str]) -> list[dict]:
    """One row per cohort: the evidence, then the call.

    Deliberately conservative. ACT requires both detectors to agree AND the
    move to be driven by the numerator, because a rate that rose on a
    shrinking base is not the same problem as more rupees bouncing.
    """
    drivers = {r["cohort"]: r for r in driver_rows}
    spreads = {r["cohort"]: r for r in spread_rows}
    assessed = scan_t.assessed_cohorts

    rows = []
    for cohort in cohorts:
        findings = scan_t.findings_for(cohort)
        above = [f for f in findings if f["direction"] == "above"]
        below = [f for f in findings if f["direction"] == "below"]
        driver = drivers.get(cohort, {})
        spread = spreads.get(cohort, {})

        mobs_flagged = sorted({f["mob"] for f in above})
        both_detectors = any(f["detectors_hit"] == 2 for f in above)
        worst = max((f["deviation_pp"] for f in above), default=None)
        worst_z = max((abs(f["z"]) for f in above), default=None)

        verdict, reason = _decide(
            assessed=cohort in assessed,
            above=above, below=below,
            both_detectors=both_detectors,
            persistence=len(mobs_flagged),
            driver=driver.get("driver"))

        rows.append({
            "cohort": cohort,
            "verdict": verdict,
            "reason": reason,
            "colour": VERDICT_COLOURS[verdict],
            "assessed": cohort in assessed,
            "cells_flagged_above": len(above),
            "cells_flagged_below": len(below),
            "mobs_flagged": mobs_flagged,
            "both_detectors": both_detectors,
            "worst_deviation_pp": worst,
            "worst_z": round(worst_z, 2) if worst_z is not None else None,
            "driver": driver.get("driver"),
            "num_chg_pct": driver.get("num_chg_pct"),
            "den_chg_pct": driver.get("den_chg_pct"),
            "rate": driver.get("rate"),
            "bounced_m": driver.get("bounced_m"),
            "base_m": driver.get("base_m"),
            "t": spread.get("t"),
            "t_plus": spread.get("t_plus"),
            "resolved_pct": spread.get("resolved_pct"),
            "spread_pp": spread.get("spread_pp"),
        })
    return rows


def _decide(*, assessed: bool, above: list, below: list,
            both_detectors: bool, persistence: int,
            driver: str | None) -> tuple[str, str]:
    if not assessed:
        return ("NOT ASSESSED",
                "too new: no loan age yet has enough earlier cohorts to "
                "compare against")
    if not above:
        if below:
            return ("DISMISS",
                    "below the historical norm: good news statistically, "
                    "worth a data-quality check in case of under-reporting")
        return "NORMAL", "neither detector flagged it"

    if both_detectors and driver == "numerator":
        if persistence >= 3:
            return ("ACT",
                    f"both detectors agree, the rise is in bounced rupees "
                    f"rather than a shrinking base, and it persists at "
                    f"{persistence} loan ages")
        return ("ACT",
                "both detectors agree and the rise is in bounced rupees, "
                "though the cohort has not aged far enough to show "
                "persistence yet")
    if both_detectors and driver == "denominator":
        return ("INVESTIGATE",
                "both detectors agree, but the base shrank faster than the "
                "bounced amount moved, so part of this is a base effect")
    if both_detectors:
        return ("INVESTIGATE",
                "both detectors agree; the numerator-versus-base split could "
                "not be computed for this cohort")
    if persistence >= 2:
        return ("WATCH",
                f"one detector only, but it repeats at {persistence} loan "
                f"ages, so it is not a single-cell artefact")
    return ("WATCH",
            "one detector at one loan age: the weakest evidence this rule "
            "produces; confirm against the 27-method research notebook before "
            "escalating")


def verdict_summary(verdicts: list[dict]) -> list[dict]:
    counts: dict[str, dict] = {}
    for row in verdicts:
        slot = counts.setdefault(row["verdict"],
                                 {"verdict": row["verdict"],
                                  "colour": row["colour"],
                                  "cohorts": [], "bounced_m": 0.0})
        slot["cohorts"].append(row["cohort"])
        if row.get("bounced_m"):
            slot["bounced_m"] += row["bounced_m"]
    out = []
    for name in VERDICT_ORDER:
        if name in counts:
            slot = counts[name]
            slot["n"] = len(slot["cohorts"])
            slot["bounced_m"] = round(slot["bounced_m"], 2)
            out.append(slot)
    return out


# ----------------------------------------------------------------- narrative
def build_narrative(payload: dict, shape: dict, cfg: Config) -> dict:
    counts = payload["meta"]["counts"]
    verdicts = payload["verdicts"]
    focus_mob = payload["meta"]["focus_mob"]
    spread_rows = payload["series"]["by_mob"][str(focus_mob)]

    acting = [v["cohort"] for v in verdicts if v["verdict"] == "ACT"]
    investigating = [v["cohort"] for v in verdicts
                     if v["verdict"] == "INVESTIGATE"]
    resolution = _resolution_trend(spread_rows)
    driver_counts = _driver_counts(verdicts)

    headline = _headline(counts, shape, acting, investigating)

    sections = [
        {
            "title": "What the matrices show",
            "paras": [
                f"The T matrix holds {counts['cells_reported']} reported "
                f"cells across {counts['cohorts']} origination cohorts and "
                f"{counts['mobs']} loan ages. Reading a column downwards "
                f"compares the same loan age across successive cohorts, which "
                f"is the vintage comparison; reading a row across follows one "
                f"cohort as it ages.",
                f"The vertical scan flagged {counts['findings_t']} cells on T "
                f"({shape['flagged_above']} above the norm, "
                f"{shape['flagged_below']} below) and "
                f"{counts['findings_t_plus']} on T+1. The resolution rate, "
                f"which is the share of first-presentation bounce that clears "
                f"on re-presentation, flagged "
                f"{counts['findings_resolved']} cells.",
            ],
            "bullets": [],
        },
        {
            "title": "Who owns this",
            "paras": [
                f"The flagged cells form **{shape['phrase']}**, so this "
                f"belongs to **{shape['owner']}**: {shape['detail']}.",
                "The test is a shape test, and the asymmetry is what makes it "
                "work. A cohort flagged at six different loan ages was "
                "flagged in six different calendar months, and no single "
                "month's operational event can do that. Conversely, many "
                "cohorts flagged in one calendar month is exactly what an "
                "operational event looks like.",
            ],
            "bullets": _shape_bullets(shape),
        },
        {
            "title": "Real money, or a shrinking base?",
            "paras": [
                f"A bounce rate can rise because more rupees bounced or "
                f"because the base shrank. Comparing each cohort with the "
                f"one before it at MOB {focus_mob} separates the two. Among "
                f"cohorts the scan flagged, "
                f"{driver_counts['numerator']} moved on the numerator and "
                f"{driver_counts['denominator']} on the denominator"
                + (f", with {driver_counts['unknown']} undetermined."
                   if driver_counts["unknown"] else "."),
                "Only the numerator cases are money. A denominator-driven "
                "rise still deserves an explanation, but it is a different "
                "conversation and a different owner.",
            ],
            "bullets": [],
        },
        {
            "title": "Does the bounce resolve?",
            "paras": [resolution["prose"]],
            "bullets": resolution["bullets"],
        },
        {
            "title": "What was not assessed",
            "paras": [
                f"{counts['assessed']} of {counts['cells_total']} cell slots "
                f"had at least {cfg.min_history} earlier cohorts at the same "
                f"loan age, which is the minimum this rule needs. The rest "
                f"were skipped: {counts['blanks']} were never reported, "
                f"{counts['observed_zeros']} read 0.00% because the billing "
                f"cycle had just opened, and the remainder are recent cohorts "
                f"with too little history behind them.",
                "This matters for how an all-clear should be read. Nothing "
                "flagged outside the assessed subset means nothing was "
                "tested there, not that nothing is wrong there.",
            ],
            "bullets": [],
        },
        {
            "title": "How the rule works",
            "paras": [
                f"Every candidate cell is compared with earlier cohorts at "
                f"the same loan age, never later ones, so the scan is "
                f"walk-forward and a cell's verdict never changes because of "
                f"something that happened after it.",
                f"Two detectors run on each cell. **LEVEL** compares it with "
                f"all earlier cohorts and answers whether the cohort is "
                f"unusual for this loan age historically. **LOCAL** compares "
                f"it with the trailing {cfg.local_window} cohorts and answers "
                f"whether it jumped relative to its immediate neighbours. "
                f"LEVEL flags everything once the whole book shifts; LOCAL "
                f"misses a slow drift. Agreement between them is the useful "
                f"signal, and it is what the verdict ladder keys on.",
                f"Both use median and median absolute deviation rather than "
                f"mean and standard deviation. With as few as "
                f"{cfg.min_history} observations a single outlier drags the "
                f"mean and inflates the standard deviation, which then hides "
                f"the next outlier. A cell is flagged only when the modified "
                f"z-score reaches {cfg.z_threshold} **and** the deviation "
                f"reaches {cfg.materiality_pp}pp, so statistically odd but "
                f"commercially trivial moves stay quiet.",
            ],
            "bullets": [],
        },
        {
            "title": "Limits",
            "paras": [],
            "bullets": payload["meta"]["caveats"],
        },
    ]

    return {
        "headline": headline,
        "shape": shape,
        "resolution": resolution,
        "verdict_summary": verdict_summary(verdicts),
        "act": acting,
        "investigate": investigating,
        "sections": sections,
    }


def _driver_counts(verdicts: list[dict]) -> dict:
    """Numerator vs denominator split among the cohorts the scan flagged."""
    counts = {"numerator": 0, "denominator": 0, "unknown": 0}
    for row in verdicts:
        if not row["cells_flagged_above"]:
            continue
        counts[row["driver"] if row["driver"] in counts else "unknown"] += 1
    return counts


def _headline(counts: dict, shape: dict, acting: list[str],
              investigating: list[str]) -> str:
    if not counts["findings_t"]:
        return (f"No cell cleared both the z and materiality thresholds across "
                f"the {counts['assessed']} assessed slots.")
    parts = [f"{shape['flagged_above']} cells sit above the vintage norm"]
    if shape["flagged_below"]:
        parts.append(f"{shape['flagged_below']} below it")
    lead = " and ".join(parts)
    if acting:
        tail = (f"{len(acting)} cohort{'s' if len(acting) > 1 else ''} "
                f"({', '.join(acting)}) meet the bar to act")
    elif investigating:
        tail = (f"no cohort meets the bar to act; {len(investigating)} "
                f"warrant investigation ({', '.join(investigating)})")
    else:
        tail = "no cohort meets the bar to act or investigate"
    return (f"{lead}. The flagged cells form {shape['phrase']}, which points "
            f"at {shape['owner']}. {tail[0].upper()}{tail[1:]}.")


def _shape_bullets(shape: dict) -> list[str]:
    bullets = []
    for row in shape["by_cohort"][:5]:
        bullets.append(
            f"Cohort {row['cohort']}: {row['cells']} flagged "
            f"cell{'s' if row['cells'] > 1 else ''} at loan age "
            f"{', '.join(str(m) for m in row['mobs'])}, spanning "
            f"{len(row['calendar_months'])} distinct calendar "
            f"month{'s' if len(row['calendar_months']) > 1 else ''} "
            f"({row['calendar_months'][0]} to "
            f"{row['calendar_months'][-1]}); worst deviation "
            f"{row['worst_deviation_pp']:+.2f}pp")
    busiest = shape["by_calendar"][0] if shape["by_calendar"] else None
    if busiest:
        bullets.append(
            f"Busiest single calendar month: {busiest['calendar']} with "
            f"{busiest['cells']} flagged cell"
            f"{'s' if busiest['cells'] > 1 else ''} across "
            f"{len(busiest['cohorts'])} cohort"
            f"{'s' if len(busiest['cohorts']) > 1 else ''}"
            f" \u2014 {'enough to look like a stripe' if busiest['cells'] >= 3 and len(busiest['cohorts']) >= 3 else 'not enough to form a stripe'}")
    return bullets


def _resolution_trend(spread_rows: list[dict]) -> dict:
    """Has the cure rate moved? Compare the oldest and newest halves."""
    usable = [r for r in spread_rows if r.get("resolved_pct") is not None]
    if len(usable) < 4:
        return {"prose": "Too few paired cohorts to describe a resolution "
                         "trend at this loan age.",
                "bullets": [], "early_pct": None, "late_pct": None,
                "change_pct": None}

    half = len(usable) // 2
    early = [r["resolved_pct"] for r in usable[:half]]
    late = [r["resolved_pct"] for r in usable[-half:]]
    early_med = statistics.median(early)
    late_med = statistics.median(late)
    delta = late_med - early_med
    rel = (delta / early_med * 100) if early_med else None

    direction = "fallen" if delta < 0 else "risen"
    mob = usable[0]["mob"]
    prose = (
        f"At MOB {mob}, the median share of first-presentation bounce that "
        f"cleared by the next presentation has {direction} from "
        f"{early_med:.0f}% across the oldest {len(early)} cohorts to "
        f"{late_med:.0f}% across the newest {len(late)}"
        + (f", a relative change of {rel:+.0f}%. " if rel is not None else ". ")
        + ("A falling resolution rate means the bounce that appears at first "
           "presentation is increasingly not a timing artefact. That pushes "
           "the explanation away from mandate and presentation mechanics and "
           "towards the borrower's ability to pay."
           if delta < 0 else
           "A rising resolution rate means more of the first-presentation "
           "bounce is clearing on re-presentation, which is what a timing or "
           "mandate effect looks like rather than credit deterioration.")
    )
    bullets = [
        f"{r['cohort']}: T {r['t']:.2f}% \u2192 T+1 {r['t_plus']:.2f}%, "
        f"{r['resolved_pct']:.0f}% resolved"
        + (f" (spread z {r['spread_z']:+.1f})"
           if r.get("spread_z") is not None and abs(r["spread_z"]) >= 3 else "")
        for r in usable[-6:]
    ]
    return {"prose": prose, "bullets": bullets,
            "early_pct": round(early_med, 1), "late_pct": round(late_med, 1),
            "change_pct": round(rel, 1) if rel is not None else None}
