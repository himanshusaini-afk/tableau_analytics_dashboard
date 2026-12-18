"""
Cell-level attribution: which slice of the book is driving one cell's anomaly.

A ringed cell says "this cohort bounced unusually at this loan age". It does
not say who. This module answers that by re-fetching the same cell once per
member of a dimension and decomposing the deviation.

The decomposition is the standard mix-versus-rate split. Writing the cell rate
as a base-weighted average over slices, R = sum(w_i * r_i):

    R - R0 = sum_i [ w_i*(r_i - r0_i)  +  r0_i*(w_i - w0_i) ]
                     \\___ rate effect ___/   \\___ mix effect ___/

The rate effect is "this slice got worse". The mix effect is "we wrote more of
this slice". They are different findings with different owners, which is why
they are reported separately rather than as one number.

Three traps this module exists to avoid, all of them demonstrated against live
data on cohort 01-2026 / MOB 4. The measured rates behind trap 1 are in
NOTES-portfolio-figures.md, kept out of git as segment-level bounce data.

  1. Ranking slices by absolute rate is misleading. The NTC bureau band bounces
     several points ABOVE the book in that cell, so by level it looks like the
     culprit. Measured against its OWN vintage norm it moved up by about half
     as much as the book did -- it deteriorated LESS than average and accounts
     for well under a tenth of the deviation. A UI that ranked on level would
     have named the wrong cause. This is the entire reason the deviation is
     measured per slice against that slice's own history rather than against
     the book's.

  2. Not every live filter partitions a cell. `MOB Band` groups loan ages, so a
     single cell sits in exactly one band and the dimension cannot split it.
     `Partner Name` replaces the book rather than splitting it, because the
     saved view is already one partner. Both are excluded, with the reason
     carried in the payload so the UI can say why.

  3. The slices need not cover the book. Only one member of `Bureau Score Band`
     is known, because Tableau will not enumerate a filter's domain over REST
     without VizQL Data Service and this token is denied that. So any bureau
     finding describes a small minority of the base -- well under the 60%
     floor -- and must not be read as a share of the whole. Coverage and
     residual are therefore first-class fields, not diagnostics.

Cost: one Tableau render per member, 2.6-6.5s measured. Zone is 4 renders, DPD
Bucket is 8. That is why this runs as a background job rather than inside a
request. Filtering happens server-side, so this needs a live connection: the
local cache only ever holds the unfiltered portfolio.
"""
from __future__ import annotations

import logging
import statistics
import time
from dataclasses import dataclass, field

from .config import Config
from .detect import Thresholds, modified_z
from .filters import FILTERS_BY_ID, signature
from .tableau import (Session, TableauError, cohort_key, parse_matrices)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Dimension:
    """A dimension that can split one cell, and what to distrust about it."""
    id: str
    label: str
    caveat: str = ""
    # False when the member list is known to be partial, so every number
    # derived from it describes only the members we can name.
    members_complete: bool = True


# Dimensions worth splitting a cell by. Order is the order they are offered.
DIMENSIONS: tuple[Dimension, ...] = (
    Dimension(
        id="Zone",
        label="Zone",
        members_complete=True,
    ),
    Dimension(
        id="Bureau Score Band",
        label="Bureau band",
        members_complete=False,
        caveat="Only the NTC member can be named. Tableau will not list this "
               "dimension's domain over REST without VizQL Data Service, so "
               "the rest of the book is unattributed rather than attributed "
               "elsewhere. Read the members off the dashboard's filter shelf "
               "and add them to bounce/filters.py to close the gap.",
    ),
    Dimension(
        id="DP Band",
        label="Down payment",
        # Was members_complete=False when 0% was the only member anyone had
        # named. All six are now known (0%, 0-10%, 10-20%, 20-25%, 25-50%,
        # >50%) and they partition the range without a gap, so a split over
        # this dimension can cover the book instead of leaving ~82% residual.
        members_complete=True,
        caveat="Down payment is set at origination, before any bounce, so "
               "unlike the DPD bucket it is a plausible cause rather than an "
               "outcome. Six bands cover the range with no gap; any residual "
               "is accounts carrying no band at all, so read a shortfall in "
               "coverage as missing data rather than as a seventh band.",
    ),
    Dimension(
        id="DPD Bucket",
        label="DPD bucket",
        members_complete=True,
        caveat="Days past due at observation is partly an OUTCOME of "
               "bouncing, not a cause of it: an account that bounced is "
               "likely to sit in a worse bucket because it bounced. Read the "
               "rate effect here as description, not explanation. The mix "
               "effect is the informative half, because a book shifting into "
               "worse buckets is a real change.",
    ),
)

DIMENSIONS_BY_ID = {d.id: d for d in DIMENSIONS}

# Live on the matrix, but cannot split a single cell. Carried in the payload
# so the UI can explain the absence rather than silently omitting them.
NOT_A_CELL_PARTITION: tuple[tuple[str, str], ...] = (
    ("MOB Band",
     "groups loan ages, and a cell sits at exactly one loan age, so this "
     "dimension cannot split it"),
    ("Partner Name",
     "selecting a partner replaces the book rather than splitting it: the "
     "saved view is already a single partner, so its cells have one partner"),
)


@dataclass
class Slice:
    """One member of a dimension, measured at the target cell."""
    value: str
    rate: float | None = None
    bounced_m: float | None = None
    base_m: float | None = None
    rate_norm: float | None = None
    share_now: float | None = None
    share_norm: float | None = None
    history_n: int = 0
    z: float | None = None
    rate_effect: float | None = None
    mix_effect: float | None = None
    profile: list[float | None] = field(default_factory=list)
    note: str = ""

    @property
    def total_effect(self) -> float | None:
        parts = [p for p in (self.rate_effect, self.mix_effect) if p is not None]
        return sum(parts) if parts else None

    def lift(self, deviation: float | None) -> float | None:
        """How disproportionate this slice's contribution is to its size.

        Contribution share divided by base share. 1.0 means the slice moved the
        cell exactly as much as its weight implies; 6.0 means it punched six
        times above its weight; 0.6 means it dragged less than its size.

        This is the number that decides whether a slice is a cause. Judging on
        the raw contribution instead names whichever slice is biggest: the
        Current DPD bucket carries 58% of one cell's move, which looks
        decisive until you notice it is 91% of the base and is therefore
        contributing LESS than proportionally.
        """
        total = self.total_effect
        if total is None or not deviation or not self.share_now:
            return None
        return (total / deviation) / self.share_now

    def as_dict(self, deviation: float | None = None) -> dict:
        total = self.total_effect
        return {
            "value": self.value,
            "contribution_pct": _r(
                None if total is None or not deviation
                else total / deviation * 100, 1),
            "lift": _r(self.lift(deviation), 2),
            "rate": _r(self.rate, 3),
            "bounced_m": _r(self.bounced_m, 2),
            "base_m": _r(self.base_m, 2),
            "rate_norm": _r(self.rate_norm, 3),
            "rate_move_pp": _r(None if None in (self.rate, self.rate_norm)
                               else self.rate - self.rate_norm, 3),
            "share_now_pct": _r(None if self.share_now is None
                                else self.share_now * 100, 2),
            "share_norm_pct": _r(None if self.share_norm is None
                                 else self.share_norm * 100, 2),
            "history_n": self.history_n,
            "z": _r(self.z, 2),
            "rate_effect_pp": _r(self.rate_effect, 3),
            "mix_effect_pp": _r(self.mix_effect, 3),
            "total_effect_pp": _r(self.total_effect, 3),
            "profile": [_r(v, 3) for v in self.profile],
            "note": self.note,
        }


def _r(value, digits):
    return None if value is None else round(value, digits)


def _median_or_none(values: list[float], minimum: int) -> float | None:
    return statistics.median(values) if len(values) >= minimum else None


def _earlier(t_cells: dict, cohort: str, mob: int) -> list[tuple[str, dict]]:
    """Earlier cohorts at the same loan age, oldest first.

    Walk-forward, matching detect.scan: a cell is only ever compared with
    cohorts that already existed when it was written. Observed zeros are
    dropped because a just-opened billing cycle is not an outcome.
    """
    target = cohort_key(cohort)
    rows = [(c, rec) for (c, m), rec in t_cells.items()
            if m == mob and cohort_key(c) < target
            and rec.get("bounce_pct") is not None
            and not rec.get("is_observed_zero")]
    return sorted(rows, key=lambda pair: cohort_key(pair[0]))


def available_dimensions(cfg: Config) -> list[dict]:
    """Which dimensions can be attributed under the current filter selection.

    A dimension already pinned by the header filter bar is dropped: splitting
    Zone when the reader has selected Zone = North would compare North with
    itself.
    """
    pinned = set(cfg.filters)
    out = []
    for dim in DIMENSIONS:
        out.append({
            "id": dim.id,
            "label": dim.label,
            "caveat": dim.caveat,
            "members_complete": dim.members_complete,
            "pinned": dim.id in pinned,
        })
    return out


def attribute(cfg: Config, cohort: str, mob: int,
              dimension_ids: list[str] | None = None,
              members: dict[str, list[str]] | None = None,
              progress=None,
              session: Session | None = None) -> dict:
    """Decompose one cell's deviation across one or more dimensions.

    `members` maps dimension id -> member values; the caller supplies them
    because listing them costs a fetch per dimension and the server already
    caches that. `progress(done, total, label)` is called before each render so
    a background job can report where it is.

    Raises TableauError if the live connection is unavailable: a filtered
    request cannot be served from cache, because the cache holds only the
    unfiltered portfolio and serving it would present one slice's numbers as
    the whole book.
    """
    started = time.time()
    wanted = [d for d in (dimension_ids or [d.id for d in DIMENSIONS])
              if d in DIMENSIONS_BY_ID and d not in cfg.filters]
    members = members or {}
    plan = [(d, v) for d in wanted for v in members.get(d, [])]
    total = len(plan) + 1          # +1 for the baseline fetch
    done = 0

    own_session = session is None
    s = session or Session(cfg)
    if own_session:
        s.__enter__()
    try:
        if progress:
            progress(done, total, "the current scope")
        base_sheets = s.fetch_all_data(filters=cfg.filters or None)
        whole_t, _ = parse_matrices(base_sheets, cfg)
        done += 1

        cell = whole_t.get((cohort, mob))
        if cell is None or cell.get("bounce_pct") is None:
            raise TableauError(
                f"cohort {cohort} has no reported T value at MOB {mob}, so "
                f"there is nothing to attribute.")

        th = Thresholds.from_config(cfg)
        hist = _earlier(whole_t, cohort, mob)
        hist_values = [rec["bounce_pct"] for _, rec in hist]
        whole_rate = cell["bounce_pct"]
        whole_base = cell.get("base_m")

        if len(hist_values) >= th.min_history:
            whole_z, whole_norm, _mad = modified_z(whole_rate, hist_values)
        else:
            whole_z, whole_norm = None, None

        mobs = sorted({m for _, m in whole_t})
        whole_profile = [
            (whole_t.get((cohort, m)) or {}).get("bounce_pct") for m in mobs]

        results: dict[str, list[Slice]] = {d: [] for d in wanted}
        for dim_id, value in plan:
            if progress:
                progress(done, total, f"{DIMENSIONS_BY_ID[dim_id].label} = {value}")
            done += 1
            sl = Slice(value=value)
            selection = dict(cfg.filters)
            selection[dim_id] = value
            try:
                sheets = s.fetch_all_data(filters=selection)
                slice_t, _ = parse_matrices(sheets, cfg)
            except (TableauError, OSError, ValueError) as e:
                sl.note = f"fetch failed: {str(e)[:120]}"
                results[dim_id].append(sl)
                continue

            rec = slice_t.get((cohort, mob))
            if rec is None or rec.get("bounce_pct") is None:
                sl.note = "no reported value for this cell in this slice"
                results[dim_id].append(sl)
                continue

            sl.rate = rec["bounce_pct"]
            sl.bounced_m = rec.get("bounced_m")
            sl.base_m = rec.get("base_m")
            if whole_base and sl.base_m is not None:
                sl.share_now = sl.base_m / whole_base

            # The slice's own history, from the same response. One fetch gives
            # both the cell and the vintage it must be judged against.
            s_hist = _earlier(slice_t, cohort, mob)
            s_values = [r["bounce_pct"] for _, r in s_hist]
            sl.history_n = len(s_values)
            if sl.history_n >= th.min_history:
                sl.z, sl.rate_norm, _m = modified_z(sl.rate, s_values)

            # Historical share at the same loan age, so a mix shift can be
            # told apart from a rate move.
            shares = []
            for c, r in s_hist:
                wb = (whole_t.get((c, mob)) or {}).get("base_m")
                sb = r.get("base_m")
                if wb and sb is not None:
                    shares.append(sb / wb)
            sl.share_norm = _median_or_none(shares, th.min_history)

            if None not in (sl.share_now, sl.rate, sl.rate_norm):
                sl.rate_effect = sl.share_now * (sl.rate - sl.rate_norm)
            if None not in (sl.share_now, sl.share_norm, sl.rate_norm):
                sl.mix_effect = (sl.share_now - sl.share_norm) * sl.rate_norm

            sl.profile = [
                (slice_t.get((cohort, m)) or {}).get("bounce_pct") for m in mobs]
            results[dim_id].append(sl)
    finally:
        if own_session:
            s.__exit__(None, None, None)

    deviation = None if whole_norm is None else whole_rate - whole_norm
    dims_out = []
    for dim_id in wanted:
        dim = DIMENSIONS_BY_ID[dim_id]
        slices = sorted(results[dim_id],
                        key=lambda x: -abs(x.total_effect or 0))
        dims_out.append(_summarise(dim, slices, whole_base,
                                   cell.get("bounced_m"), deviation))

    return {
        "cell": {
            "cohort": cohort,
            "mob": mob,
            "calendar": _calendar(cohort, mob),
            "rate": _r(whole_rate, 3),
            "bounced_m": _r(cell.get("bounced_m"), 2),
            "base_m": _r(whole_base, 2),
            "norm": _r(whole_norm, 3),
            "deviation_pp": _r(deviation, 3),
            "z": _r(whole_z, 2),
            "history_n": len(hist_values),
            "profile": [_r(v, 3) for v in whole_profile],
        },
        "mobs": mobs,
        "dimensions": dims_out,
        "excluded": [{"id": i, "reason": why} for i, why in NOT_A_CELL_PARTITION],
        "scope": {
            "filters": dict(cfg.filters),
            "signature": signature(cfg.filters),
            "measure": cfg.measure,
            "partner": cfg.partner_label,
        },
        "rule": cfg.rule_settings(),
        "renders": total,
        "build_seconds": round(time.time() - started, 1),
    }


def _summarise(dim: Dimension, slices: list[Slice], whole_base: float | None,
               whole_bounced: float | None, deviation: float | None) -> dict:
    """Reconcile one dimension's slices against the whole cell.

    Coverage is reported before any ranking, because a dimension covering 14%
    of the base cannot name a cause however large its effects look.
    """
    measured = [s for s in slices if s.base_m is not None]
    sum_base = sum(s.base_m for s in measured) or None
    sum_bounced = sum(s.bounced_m for s in measured
                      if s.bounced_m is not None) or None
    explained = sum(s.total_effect for s in slices
                    if s.total_effect is not None)
    rate_part = sum(s.rate_effect for s in slices if s.rate_effect is not None)
    mix_part = sum(s.mix_effect for s in slices if s.mix_effect is not None)

    coverage = (sum_base / whole_base * 100
                if sum_base and whole_base else None)

    return {
        "id": dim.id,
        "label": dim.label,
        "caveat": dim.caveat,
        "members_complete": dim.members_complete,
        "slices": [s.as_dict(deviation) for s in slices],
        "reconciliation": {
            "slice_base_m": _r(sum_base, 2),
            "whole_base_m": _r(whole_base, 2),
            "base_coverage_pct": _r(coverage, 1),
            "residual_base_m": _r(None if not (sum_base and whole_base)
                                  else whole_base - sum_base, 2),
            "slice_bounced_m": _r(sum_bounced, 2),
            "whole_bounced_m": _r(whole_bounced, 2),
            "deviation_pp": _r(deviation, 3),
            "explained_pp": _r(explained, 3),
            "unexplained_pp": _r(None if deviation is None
                                 else deviation - explained, 3),
            "explained_share_pct": _r(
                None if not deviation else explained / deviation * 100, 1),
            "rate_effect_pp": _r(rate_part, 3),
            "mix_effect_pp": _r(mix_part, 3),
        },
        "verdict": _verdict(dim, slices, coverage, deviation,
                            rate_part, mix_part),
    }


def _verdict(dim: Dimension, slices: list[Slice],
             coverage: float | None, deviation: float | None,
             rate_part: float, mix_part: float) -> dict:
    """What this dimension does and does not establish.

    Deliberately conservative. "Concentrated" requires the leader to carry most
    of the effect AND to be unusual against its own history; otherwise a slice
    that merely happens to be large gets named as a cause.
    """
    if coverage is None or deviation is None:
        return {"finding": "indeterminate",
                "text": "Not enough history at this loan age to judge the "
                        "slices against their own vintages."}
    if coverage < 60:
        return {
            "finding": "insufficient-coverage",
            "text": f"These members cover {coverage:.0f}% of the base, so "
                    f"this dimension cannot say what drives the cell. It can "
                    f"only describe the members named.",
        }

    moved = [s for s in slices if s.total_effect is not None
             and s.lift(deviation) is not None]
    if not moved:
        return {"finding": "indeterminate",
                "text": "No slice had enough of its own history to compare."}

    def contribution(s: Slice) -> float:
        return s.total_effect / deviation * 100

    # The driver is the slice that punches hardest above its weight while
    # still moving a material share of the cell. Ranking on raw contribution
    # instead just names the biggest slice.
    candidates = [s for s in moved
                  if s.lift(deviation) >= 1.5 and contribution(s) >= 12]
    candidates.sort(key=lambda s: -contribution(s))
    driver = candidates[0] if candidates else None
    lifts = [s.lift(deviation) for s in moved if contribution(s) > 0]
    uniform = bool(lifts) and max(lifts) <= 1.6 and min(lifts) >= 0.4

    if driver is not None:
        share = contribution(driver)
        lift = driver.lift(deviation)
        finding = "concentrated"
        text = (f"{driver.value} carries {share:.0f}% of the move on "
                f"{driver.share_now * 100:.1f}% of the base, {lift:.1f}x its "
                f"weight. That disproportion is what makes it a driver rather "
                f"than merely the largest slice.")
        others = [s for s in candidates[1:] if contribution(s) >= 12]
        if others:
            text += (" Also over-represented: "
                     + ", ".join(f"{s.value} ({s.lift(deviation):.1f}x)"
                                 for s in others) + ".")
    elif uniform:
        finding = "broad-based"
        text = (f"Every measured slice moved roughly in line with its size, so "
                f"the cell is not explained by one member of "
                f"{dim.label.lower()}. A move that is broad across this "
                f"dimension points at something acting on the whole book "
                f"rather than at this split.")
    else:
        biggest = max(moved, key=lambda s: contribution(s))
        finding = "mixed"
        text = (f"No slice is disproportionate enough to call a driver. "
                f"{biggest.value} contributes most at "
                f"{contribution(biggest):.0f}%, but on "
                f"{biggest.share_now * 100:.1f}% of the base that is "
                f"{biggest.lift(deviation):.1f}x its weight.")

    if abs(mix_part) > abs(rate_part):
        text += (" The mix effect outweighs the rate effect, so this is more "
                 "about how much of each slice the book now holds than about "
                 "any slice bouncing worse than it used to.")
    return {
        "finding": finding,
        "text": text,
        "driver": driver.value if driver else None,
        "driver_contribution_pct": _r(contribution(driver) if driver else None, 1),
        "driver_lift": _r(driver.lift(deviation) if driver else None, 2),
        "dominant_effect": "mix" if abs(mix_part) > abs(rate_part) else "rate",
    }


def _calendar(cohort: str, mob: int) -> str:
    mm, yy = (int(x) for x in cohort.split("-"))
    total = yy * 12 + (mm - 1) + (mob - 1)
    return f"{total % 12 + 1:02d}-{total // 12}"
