"""
Dimension filters that actually reach the Cohortwise POS matrices.

This module exists because the obvious test for "does this filter work" gives
the wrong answer. Earlier work in this repository concluded that `vf_`
parameters never reach the dashboard's inner worksheets, and that conclusion
was wrong. Two traps produced it:

  1. Testing with a value the saved view already has. The saved state is
     Partner = Samsung Mobility, so `vf_Partner Name=Samsung Mobility` is a
     no-op, and "the output did not change" was read as "the filter was
     ignored". It was applied and matched everything.

  2. Comparing row counts. A Zone or Partner filter changes the VALUES in a
     cohort x MOB grid while leaving the grid the same shape, so 210 rows
     before and after proves nothing either way.

The test that works is a value that cannot match anything: if the filter is
live, the matrix comes back empty. Verified against the live server:

    vf_Zone=ZZZ          ->   0 rows   filter is live
    vf_Cohort=ZZZ-9999   -> 210 rows   parameter is dropped

Confirmed live, each returning the same 19 x 20 grid with different numbers:

    Zone           all four zones return the full grid at different rates
    Partner Name   87 values, each a different slice of the book
    (they also combine: Zone + Partner narrows further than either alone,
     which is how we know one does not override the other)

The measured POS behind those statements is in NOTES-portfolio-figures.md,
kept out of git because it is the book's size and its partner exposure.

Confirmed dropped, no effect on the matrix whatever the value:

    Cohort, MOB, Bounce Flag, Select View, NACH Status, State, Region,
    Lead Source

Run the unmatchable-value test with a known-live field (Zone) and a known-
dropped field (Cohort) alongside whatever is under test. Lead Source sat in
the live list for a fortnight on the strength of one member whose body
differed, and controls in the same pass are what caught it: this datasource
refreshes while you probe, so comparing two bodies taken minutes apart proves
nothing on its own.

Two further gotchas, both of which will bite anyone extending this:

  * "All" is NOT a valid value. Passing it returns an empty matrix. To mean
    "no restriction", omit the parameter entirely.
  * An unknown field name returns HTTP 200, not 400. Field names cannot be
    validated by asking the server, so a filter is only ever "live" because
    someone proved the data moved. That is why this registry is a hand-checked
    allowlist rather than anything auto-discovered.
"""
from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Values that are UI furniture in the source worksheets rather than real
# members, and which return an empty matrix if passed through as a filter.
_NOT_REAL_VALUES = {"", "All", "*", "Null", "null", "(All)", "Grand Total"}


@dataclass(frozen=True)
class FilterDef:
    """A filter proven to reach the matrix, and where to find its values.

    Values come from a sibling view that happens to display the dimension, or
    from `fixed_values` where no such view exists. Tableau offers no way to
    list a filter's domain over REST without VizQL Data Service, which this
    token is denied, so there is no third option.
    """
    id: str                 # the vf_ field name, exactly as Tableau wants it
    label: str              # what the UI calls it
    source_view: str = ""   # a sibling view that lists the members
    source_column: str = ""  # the column in that view holding the members
    fixed_values: tuple[str, ...] = ()   # when no view exposes the dimension
    # False when the member list is known to be incomplete, so the UI can say
    # so rather than implying the dimension has only these members.
    values_complete: bool = True
    help: str = ""

    @property
    def param(self) -> str:
        return f"vf_{self.id}"


# Zone's members live under the caption "Zone Modified" in the zone view, but
# the filter itself answers to "Zone". Both spellings work as the vf_ name;
# "Zone" is used because it is what the dashboard's filter shelf is called.
FILTERS: tuple[FilterDef, ...] = (
    FilterDef(
        id="Zone",
        label="Zone",
        source_view="5b9bd973-f47c-4051-a221-599639a46b45",
        source_column="Zone Modified",
        help="Geographic zone. Re-cuts the matrix without changing its shape: "
             "all four zones return the full 19x20 grid with different rates.",
    ),
    FilterDef(
        id="Partner Name",
        label="Partner",
        # Read from "Bucket Wise Bounce" rather than "MOM Partner Wise".
        # Both views display Partner Name, but they do not agree on its
        # domain: MOM Partner Wise renders 74 members while Bucket Wise
        # renders 87, and the 87 is the union across every view in the
        # workbook. All 13 that only Bucket Wise lists were probed and all 13
        # have cohort history, so the shorter list was hiding real slices
        # rather than filtering out dead ones; they are named in
        # NOTES-portfolio-figures.md. A dimension's domain is whatever the
        # sourcing worksheet happens to draw, not the field's real domain, so
        # the widest view available is the least wrong one.
        source_view="7c901251-52e9-49e6-ae79-bdb2d62e339d",
        source_column="Partner Name",
        help="Origination partner. The saved view is Samsung Mobility, so "
             "that selection reproduces the unfiltered numbers. 87 partners "
             "are listed; some have no cohort history and are labelled.",
    ),
    FilterDef(
        id="DPD Bucket",
        label="DPD bucket",
        source_view="7c901251-52e9-49e6-ae79-bdb2d62e339d",
        source_column="DPD Bucket",
        # The view yields exactly these eight once "All" is stripped, and each
        # was then confirmed against the matrix: Current 210 rows, 1-30 190,
        # 31-60 170, 61-90 150, 91-120 83, 121-150 1, and 151-180 / > 180
        # valid but empty. Held as fixed_values too so a sibling-view failure
        # degrades to a known-good list instead of emptying the control.
        fixed_values=("Current", "1-30 days", "31-60 days", "61-90 days",
                      "91-120 days", "121-150 days", "151-180 days",
                      "> 180 days"),
        values_complete=True,
        help="Days past due at the time of observation. Narrows the matrix to "
             "accounts in that bucket, so both the shape and the rates change. "
             "The two worst buckets are real members with no rows today.",
    ),
    FilterDef(
        id="MOB Band",
        label="MOB band",
        # No view in this workbook displays the band, so members were found by
        # probing. 1-3 returns 57 rows, 4-6 returns 48, 7-12 returns 69.
        # 7-9 and 10-12 return nothing, so the third band really is 7-12.
        #
        # values_complete is True as a claim about MEMBERS, not about reach,
        # and the distinction matters here. Filtering to each band returns
        # exactly that band's loan ages (1-3 -> MOB 1..3, 7-12 -> MOB 7..12),
        # and 57 + 48 + 69 = 174 of the matrix's 210 cells. The other 36 sit
        # at MOB 13-20 and belong to no band: 31 candidate labels for them
        # (13-20, 13+, 12+, >12, 13-18, 17-20, Above 12, ...) all came back
        # empty, so those rows carry no MOB Band value rather than one we
        # have failed to name. Three members is the whole list; the filter
        # simply cannot reach the right-hand end of the grid.
        fixed_values=("1-3", "4-6", "7-12"),
        values_complete=True,
        help="Groups of loan ages. Restricts which MOB columns are populated, "
             "so the grid narrows rather than being re-rated. Reaches MOB 1-12 "
             "only: the matrix runs to MOB 20 and the last 36 cells sit in no "
             "band, so this filter cannot isolate them.",
    ),
    FilterDef(
        id="Bureau Score Band",
        label="Bureau band",
        # The one filter probing has not cracked. 47 candidate labels have
        # been tried across two sweeps -- numeric ranges in several
        # separators and widths (600-650, 601-700, 300-600, 750-900),
        # open-ended forms (<600, 751+, Above 750), and the categorical
        # spellings that would pair with NTC (ETC, ETB, NH, New To Credit,
        # Thin File, No Bureau, Not Available) -- and every one returned an
        # empty matrix. NTC is real and the rest of the domain is unknown,
        # so this stays values_complete=False and the UI says so.
        fixed_values=("NTC",),
        values_complete=False,
        help="Credit bureau score band. NTC (new to credit) is roughly a "
             "sixth of the book and bounces materially worse than average, "
             "so a bureau split is worth running despite the thin coverage.",
    ),
    FilterDef(
        id="DP Band",
        label="Down payment",
        # Found by probing, like MOB Band: no view displays the band, and the
        # datasource calls the underlying field "dp_band" while the filter
        # shelf captions it "DP Band" -- the vf_ name follows the caption.
        #
        # These six are a gapless partition of 0 to infinity, which is why
        # values_complete is True. Each returns the full 19x20 grid with
        # different numbers, so it re-cuts the matrix the way Zone does
        # rather than narrowing it. Near-miss labels are the evidence the
        # list is exact: 20-25% and 25-50% hit while 20-30%, 25-30%, 30-50%
        # and 20-50% all return nothing, so the boundaries really do fall at
        # 10, 20, 25 and 50. Roughly 30 other spellings were tried.
        #
        # One caveat the partition cannot rule out: rows carrying no band at
        # all, which is exactly what bites MOB Band above. Nothing here
        # detects that, because unlike MOB Band there is no second axis to
        # count unreached cells against.
        fixed_values=("0%", "0-10%", "10-20%", "20-25%", "25-50%", ">50%"),
        values_complete=True,
        help="Down payment as a share of asset cost. The 0% band is roughly "
             "a sixth of the book and bounces better than average, not worse, "
             "which is the opposite of what most readers expect. Re-cuts the "
             "matrix without changing its shape, so compare rates rather "
             "than coverage.",
    ),
)

# Live on the matrix, but no way to enumerate their members has worked.
# A filter whose values you cannot name is not usable, so these are withheld.
#
# All six are confirmed present in the 'Bounce Report' datasource schema via
# the Metadata API, which an Explorer PAT can read: the field names are
# exactly as spelled here. The Metadata API returns schema only, never data,
# so it names the fields and not their members.
#
# Four routes to the members have been tried and closed:
#   * VizQL Data Service -- 403800, VIZQL_DATA_API_ACCESS. Explorer is NOT
#     enough; it is a per-datasource capability a site admin must grant.
#   * Workbook download (/workbooks/{id}/content), which would carry the
#     domains in the XML -- 403 for this account.
#   * Harvesting a sibling view, which is how Zone, Partner Name and DPD
#     Bucket get their members -- none of the workbook's 7 views puts any of
#     these six on a shelf, so there is no column to read them off. Only two
#     workbooks use this datasource and the other one is 403.
#   * Probing plausible labels, which found MOB Band and all six DP Band
#     members -- 50+ candidates across these six, zero hits.
#
# Cheapest way to close this: read the members off the dashboard's own filter
# shelf in a browser and paste them in as fixed_values. Failing that, ask an
# admin for API Access on 'Bounce Report' and the domains come back in one
# VDS call.
LIVE_BUT_UNKNOWN_VALUES = (
    "CPV Flag", "Record Type", "Program Type", "Sourcing Program",
    "Bureau Profile", "Customer Segment",
)

# Accepted by the server and then silently dropped on this matrix. Confirmed
# by giving each an unmatchable value and getting the full 210 rows back.
# Do not offer these; they would appear to work and change nothing.
#
# Lead Source is in this list on a RETEST, having previously been recorded as
# live and worth adding. Giving it an unmatchable value now returns the full
# 210 rows byte-identical to baseline, with Zone and Partner Name (live) and
# Cohort (dropped) run in the same pass as controls. A single member, Vivo,
# did come back with a different body, which is how the earlier reading got
# made; that is not sufficient, because this datasource refreshes under the
# probe and two calls minutes apart can differ for reasons that have nothing
# to do with filtering. Row count on an unmatchable value is the signal that
# does not lie, and it says dropped. Re-add only if that test flips.
NOT_WIRED_TO_MATRIX = (
    "Select View", "Cohort", "Product Type", "State", "Loan Tenor",
    "Loan Category", "NACH Status", "Restructure Flag", "Employment Type",
    "Bounce Flag", "MOB", "Region", "Lead Source",
)

FILTERS_BY_ID = {f.id: f for f in FILTERS}


def normalise(selected: dict[str, str] | None) -> dict[str, str]:
    """Drop unknown fields and placeholder values.

    Passing "All" through would empty the matrix, which is the opposite of
    what a reader selecting "All" expects, so it is removed here rather than
    sent to Tableau.
    """
    out: dict[str, str] = {}
    for field, value in (selected or {}).items():
        if field not in FILTERS_BY_ID:
            continue
        text = (value or "").strip()
        if text in _NOT_REAL_VALUES:
            continue
        out[field] = text
    return dict(sorted(out.items()))


def signature(selected: dict[str, str]) -> str:
    """Stable cache key for a filter selection."""
    if not selected:
        return "unfiltered"
    return "&".join(f"{k}={v}" for k, v in sorted(selected.items()))


def vf_params(selected: dict[str, str]) -> dict[str, str]:
    """Filter selection as Tableau query parameters."""
    return {FILTERS_BY_ID[k].param: v for k, v in selected.items()
            if k in FILTERS_BY_ID}


def members_from_sheets(sheets: dict[str, str], column: str) -> list[str]:
    """Distinct members of one column across every worksheet in a response."""
    found: set[str] = set()
    for text in sheets.values():
        if not text.strip():
            continue
        try:
            rows = list(csv.DictReader(io.StringIO(text)))
        except csv.Error:
            continue
        if not rows:
            continue
        match = next((c for c in rows[0]
                      if c is not None and c.strip() == column), None)
        if match is None:
            continue
        for row in rows:
            value = (row.get(match) or "").strip()
            if value and value not in _NOT_REAL_VALUES:
                found.add(value)
    return sorted(found)
