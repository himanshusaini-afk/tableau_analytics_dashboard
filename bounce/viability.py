"""
Which filter values actually have cohort history.

The Partner dimension lists 74 members, but most were never used for the
cohort product, so selecting them returns an empty matrix. Offering all 74 as
if they were equivalent makes the filter feel broken: most clicks land on
"no data".

Tableau cannot answer "which partners have cohort rows" in one call, and there
is no VizQL Data Service access to ask the datasource directly. So each value
is probed once and the result is cached on disk. A probe is one /allData call,
and only the row count of the T worksheet is kept.

The cache is advisory. A value marked empty is still selectable; it is just
labelled, the same way an unpopulated measure family is. If Tableau starts
publishing history for a partner, re-running the probe picks it up, and
nothing breaks in the meantime.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

from .config import Config
from .filters import FILTERS, FILTERS_BY_ID
from .tableau import Session, TableauError, _row_count, split_multipart

log = logging.getLogger(__name__)

FILENAME = "filter_viability.json"


def path_for(cfg: Config) -> Path:
    return cfg.cache_dir / FILENAME


def load(cfg: Config) -> dict:
    """Cached probe results, or an empty mapping if never run."""
    target = path_for(cfg)
    if not target.is_file():
        return {}
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning("could not read %s: %s", target, e)
        return {}


def save(cfg: Config, data: dict) -> Path:
    target = path_for(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return target


def probe(cfg: Config, members: dict[str, list[str]],
          progress=None) -> dict:
    """Test every value of every filter once. One /allData call each.

    `members` maps filter id -> candidate values. Returns a structure suitable
    for `save`, recording the T worksheet row count per value.
    """
    results: dict[str, dict] = {}
    total = sum(len(v) for v in members.values())
    done = 0

    with Session(cfg) as session:
        for spec in FILTERS:
            values = members.get(spec.id) or []
            if not values:
                continue
            results[spec.id] = {}
            for value in values:
                done += 1
                rows = -1
                try:
                    sheets = session.fetch_all_data(
                        filters={spec.id: value})
                    rows = _row_count(sheets.get(cfg.sheet_t))
                except (TableauError, OSError, ValueError) as e:
                    log.warning("probe %s=%s failed: %s",
                                spec.id, value, str(e)[:120])
                results[spec.id][value] = {
                    "rows": rows,
                    "available": rows > 0,
                }
                if progress:
                    progress(done, total, spec.id, value, rows)

    return {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc)
                              .replace(microsecond=0).isoformat(),
        "measure": cfg.measure,
        "sheet": cfg.sheet_t,
        "values": results,
    }


def annotate(options: list[dict], cached: dict) -> list[dict]:
    """Attach probe results to the filter option list for the UI.

    Values are returned in a stable order with the ones known to have data
    first, so the dropdown opens on something useful.
    """
    probed = (cached or {}).get("values", {})
    out = []
    for spec in options:
        known = probed.get(spec["id"], {})
        entries = []
        for value in spec["values"]:
            record = known.get(value)
            entries.append({
                "value": value,
                "rows": record["rows"] if record else None,
                # Unprobed values are offered without a claim either way.
                "available": record["available"] if record else None,
            })
        if known:
            entries.sort(key=lambda e: (e["available"] is False,
                                        e["value"].lower()))
        out.append({**spec,
                    "entries": entries,
                    "probed": bool(known),
                    "probed_at": (cached or {}).get("generated_at_utc")})
    return out
