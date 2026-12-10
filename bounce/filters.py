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

    Zone           East [redacted] / North [redacted] / South [redacted] / West [redacted]
    Partner Name   89 values, e.g. Vivo [redacted], Flipkart [redacted]
    (they also combine: Zone=North + Partner=Vivo -> [redacted])

Confirmed dropped, no effect on the matrix whatever the value:

    Cohort, MOB, Bounce Flag, Select View, NACH Status, State, Region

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
    """A filter proven to reach the matrix, and where to find its values."""
    id: str                 # the vf_ field name, exactly as Tableau wants it
    label: str              # what the UI calls it
    source_view: str        # a sibling view that lists the members
    source_column: str      # the column in that view holding the members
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
        help="Geographic zone. Verified to re-cut the matrix: the grid keeps "
             "its 19x20 shape and every rate changes.",
    ),
    FilterDef(
        id="Partner Name",
        label="Partner",
        source_view="a3c04cdd-eed8-45e0-84fc-c7f1da84034e",
        source_column="Partner Name",
        help="Origination partner. The saved view is Samsung Mobility, so "
             "that selection reproduces the unfiltered numbers. Many partners "
             "have no cohort history and will return nothing.",
    ),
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
