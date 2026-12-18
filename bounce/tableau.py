"""
Tableau acquisition and parsing for the Cohortwise POS T / T+ matrices.

Ported from the research module `cohort_bounce_T_POS/tpos.py`, keeping the
endpoint choices that were established by testing there and fixing three
things that mattered for a long-running service:

1.  The T+ worksheet has no `POS or SA` column. Its numerator is
    `Bounce T+ (POS)` and its denominator is the SAME POS base carried on the T
    worksheet. The research parser looked for the T column names in both
    sheets, so every T+ amount came back None. Verified on the cached pull:
    `Bounce T+ (POS)` / T's `POS or SA` reproduces the displayed T+ percentage
    on 209 of 210 rows.
2.  Cache selection sorted filenames lexicographically. With mixed tag
    prefixes (`nb_`, `plot_`, `trendplot_`) that is not chronological, so it
    returned a Dec 2 file while a Dec 4 file sat next to it. Now sorted on the
    timestamp embedded in the name, with mtime as a fallback.
3.  Paths, credentials and timeouts come from Config / the environment instead
    of module constants and a hardcoded relative `.env`.

Endpoint notes carried over, all established by testing in the research folder:
  * `/views/{id}/data` returns a single newline byte for a dashboard. Useless.
  * `/views/{id}/allData` returns multipart form-data, one tidy CSV per inner
    worksheet, one row per (Cohort, MOB). Both T and T+ arrive in one call.
  * `vf_` filter parameters DO reach this dashboard's inner worksheets, but
    only for some fields. Zone, Partner Name, DPD Bucket, MOB Band, Bureau
    Score Band and DP Band re-cut the matrix; Cohort, State, Select View and
    others are accepted and silently dropped. An unknown field name also
    returns HTTP 200, so a field is only "live" once someone has proved the
    data moved. See bounce.filters for the allowlist and the test that
    establishes it. (This note previously said filtering never worked at all,
    which was an artefact of testing with the saved view's own values.)
  * VizQL Data Service returns 403 for a Viewer PAT, so arbitrary slicing is
    not available at all.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .filters import members_from_sheets, signature, vf_params

log = logging.getLogger(__name__)

# --------------------------------------------------------------- column names
# These literals are what Tableau emits. Several carry doubled or trailing
# spaces and that is load-bearing: `MOB` without its trailing space is a
# different string to the source. All lookups go through `_pick`, which
# compares on stripped keys, so the table below is the human-readable record.
COL_COHORT = "Cohort"
COL_MOB = "MOB"                                   # source caption is "MOB "
COL_PCT_T = "Bounce % T (POS) for Cohort"
COL_PCT_T_PLUS = "Bounce  % T+ (POS) for Cohort"  # two spaces after "Bounce"
COL_NUM_T = "Bounce Pos T00"
COL_NUM_T_PLUS = "Bounce T+ (POS)"
COL_DENOM = "POS or SA"                           # T sheet only
COL_PARTNER = "Partner Name"
COL_TENOR = "Wt Avg Tenor"
COL_ROI = "Wt Avg ROI"
COL_SANCTION = "Sanction Amount"
COL_REM_POS = "Rem. POS %"

_TS_IN_NAME = re.compile(r"(\d{8}T\d{6})")
_SSL_CTX = ssl.create_default_context()


class TableauError(RuntimeError):
    """Any failure talking to Tableau."""


class MeasureUnavailable(TableauError):
    """The requested measure family is unknown, or published but empty.

    Distinct from TableauError because it is a problem with the request, not
    with the connection or the credentials, and the two deserve different
    status codes and different advice.
    """


class FilterYieldsNoData(TableauError):
    """The filter selection is valid but matches no cohort history.

    Separate from MeasureUnavailable because the cause is the opposite: the
    measure is fine, the slice is just empty. Many of the 89 partners have no
    cohort history at all, so this is an ordinary outcome of browsing, not a
    fault.
    """


class NoDataAvailable(RuntimeError):
    """Neither a live fetch nor a cached body could supply data."""


# ------------------------------------------------------------------- numbers
def to_float(value) -> float | None:
    """Parse a Tableau display string to a float, or None.

    Handles thousands separators (including Indian lakh/crore grouping, which
    is just more commas), a trailing percent sign, and a trailing M or K unit
    suffix. Returns None for blanks so that "no observation" never silently
    becomes zero -- blank and 0.00% mean different things here.
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s in ("-", "--", "null", "Null"):
        return None
    s = s.replace(",", "").rstrip("%").strip()
    mult = 1.0
    if s and s[-1] in "MmKk":
        mult = 1e6 if s[-1] in "Mm" else 1e3
        s = s[:-1].strip()
    try:
        return float(s) * mult
    except ValueError:
        return None


def to_millions(value) -> float | None:
    """Parse an amount and express it in millions.

    Tableau is inconsistent here: `POS or SA` arrives as "1,262.54M" while
    `Orig.  Amount` arrives as raw rupees "1,27,73,86,399". `to_float`
    normalises both to absolute units, so dividing by 1e6 is correct for
    either. The research code divided only on one of its two parse paths,
    which is why its two CSV exports disagreed by 1e6 on some columns.
    """
    v = to_float(value)
    return None if v is None else v / 1e6


def cohort_key(cohort: str) -> tuple[int, int]:
    """Sortable (year, month) from a 'MM-YYYY' label."""
    mm, yy = cohort.split("-")
    return int(yy), int(mm)


def cohort_label(year: int, month: int) -> str:
    return f"{month:02d}-{year:04d}"


def shift_cohort(cohort: str, months: int) -> str:
    """Calendar label `months` after a cohort label."""
    yy, mm = cohort_key(cohort)
    total = (yy * 12 + (mm - 1)) + months
    return cohort_label(total // 12, total % 12 + 1)


def calendar_month(cohort: str, mob: int) -> str:
    """The calendar month a (cohort, MOB) cell was observed in.

    MOB 1 is the cohort's own month, so MOB n is n-1 months later. This is what
    makes the horizontal-block vs diagonal-stripe test possible.
    """
    return shift_cohort(cohort, mob - 1)


def in_scope(cohort: str, cfg: Config) -> bool:
    try:
        return (cohort_key(cfg.cohort_first)
                <= cohort_key(cohort)
                <= cohort_key(cfg.cohort_last))
    except (ValueError, AttributeError):
        return False


# --------------------------------------------------------------- credentials
@dataclass(frozen=True)
class Credentials:
    name: str
    secret: str

    @classmethod
    def load(cls, cfg: Config) -> "Credentials":
        """Environment first, then the .env file. Never from a committed file.

        The repository's existing `.env` is colon-delimited ("Token name: x"),
        not dotenv KEY=VALUE, so both shapes are accepted.
        """
        name = os.environ.get("TABLEAU_PAT_NAME")
        secret = os.environ.get("TABLEAU_PAT_VALUE")
        if name and secret:
            return cls(name.strip(), secret.strip())

        path = cfg.env_file
        if not path.exists():
            raise TableauError(
                "No Tableau credentials. Set TABLEAU_PAT_NAME and "
                f"TABLEAU_PAT_VALUE, or create {path} with 'Token name:' and "
                "'Secret:' lines.")

        found: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            for sep in (":", "="):
                if sep in line:
                    k, _, v = line.partition(sep)
                    found.setdefault(k.strip().lower(), v.strip())
                    break
        name = name or found.get("token name") or found.get("pat_name") \
            or found.get("tableau_pat_name")
        secret = secret or found.get("secret") or found.get("pat_value") \
            or found.get("tableau_pat_value")
        if not name or not secret:
            raise TableauError(f"PAT name/secret not found in {path}")
        return cls(name, secret)


def _http(method: str, url: str, timeout: float, token: str | None = None,
          body: dict | None = None, accept: str = "*/*"
          ) -> tuple[int, bytes, dict]:
    headers = {"Accept": accept}
    if token:
        headers["X-Tableau-Auth"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)
    except Exception as e:                                        # noqa: BLE001
        # Connection refused, DNS failure, VPN down, TLS interception, timeout.
        return 0, str(e).encode(), {}


class Session:
    """Signed-in Tableau REST session. Use as a context manager."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        creds = Credentials.load(cfg)
        status, body, _ = _http(
            "POST", f"{cfg.api_base}/auth/signin", cfg.http_timeout,
            accept="application/json",
            body={"credentials": {
                "personalAccessTokenName": creds.name,
                "personalAccessTokenSecret": creds.secret,
                "site": {"contentUrl": cfg.site}}})
        if status != 200:
            raise TableauError(
                f"sign-in failed (HTTP {status}). A Tableau Cloud PAT expires "
                f"after 15 unused days and is invalidated by a new one with "
                f"the same name. Detail: {body[:200]!r}")
        creds_out = json.loads(body)["credentials"]
        self.token: str = creds_out["token"]
        self.site_id: str = creds_out["site"]["id"]

    @property
    def base(self) -> str:
        return f"{self.cfg.api_base}/sites/{self.site_id}"

    def close(self) -> None:
        _http("POST", f"{self.cfg.api_base}/auth/signout",
              self.cfg.http_timeout, self.token)

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *_exc) -> None:
        try:
            self.close()
        except Exception:                                         # noqa: BLE001
            log.debug("sign-out failed; token will expire on its own")

    # ------------------------------------------------------------ freshness
    def freshness(self) -> dict:
        """Datasource update time. These timestamps are UTC, not IST.

        The dashboard's on-screen "Last Update" label tracked this value within
        8 seconds on two consecutive days, so the label is UTC. Reading it as
        IST introduces a 5.5 hour error.
        """
        status, body, _ = _http(
            "GET", f"{self.base}/datasources/{self.cfg.datasource_luid}",
            self.cfg.http_timeout, self.token, accept="application/json")
        ds = json.loads(body).get("datasource", {}) if status == 200 else {}
        return {
            "source_as_of_utc": ds.get("updatedAt"),
            "has_extracts": ds.get("hasExtracts"),
            "retrieved_at_utc": dt.datetime.now(dt.timezone.utc)
                                  .replace(microsecond=0).isoformat(),
        }

    # ------------------------------------------------------------- fetching
    def fetch_all_data(self, save_to: Path | None = None,
                       view_id: str | None = None,
                       filters: dict[str, str] | None = None
                       ) -> dict[str, str]:
        """GET /views/{id}/allData -> {worksheet name: csv text}.

        `filters` is a {field: value} selection; it is translated to vf_
        parameters. Only fields proven to reach the matrix should be passed,
        and "All" must never be: see bounce.filters for why.
        """
        params = {"maxAge": "1"}
        params.update(vf_params(filters or {}))
        url = (f"{self.base}/views/{view_id or self.cfg.view_id}/allData?"
               + urllib.parse.urlencode(params))
        status, body, _ = _http("GET", url, self.cfg.http_timeout, self.token)
        if status != 200:
            raise TableauError(f"allData failed (HTTP {status}): {body[:200]!r}")
        if save_to is not None:
            # The trailing Z marks this as UTC. The research scripts in the
            # sibling folder stamp local time with the same digit layout, and
            # the two are easy to confuse when both land in one directory.
            #
            # Only the unfiltered pull is cached. A filtered one is a different
            # slice of the book, and letting it land in the same directory
            # would make the offline fallback silently serve one zone's numbers
            # as though they were the whole portfolio.
            if not filters:
                stamp = dt.datetime.now(dt.timezone.utc).strftime(
                    "%Y%m%dT%H%M%SZ")
                save_to.mkdir(parents=True, exist_ok=True)
                target = save_to / f"alldata_{stamp}.multipart"
                target.write_bytes(body)
                log.info("cached raw body -> %s", target)
        return split_multipart(body)

    def fetch_filter_members(self, spec) -> list[str]:
        """Members of a filter's dimension.

        From a sibling view that displays it, or from the hardcoded list where
        no such view exists. Tableau cannot report a filter's domain over REST
        without VizQL Data Service, and this token is denied that.
        """
        if not spec.source_view:
            return list(spec.fixed_values)
        sheets = self.fetch_all_data(view_id=spec.source_view)
        found = members_from_sheets(sheets, spec.source_column)
        return found or list(spec.fixed_values)


# -------------------------------------------------------------------- parse
def split_multipart(body: bytes) -> dict[str, str]:
    """Split a multipart/form-data body into {X-Tableau-Sheet-Name: csv}."""
    text = body.decode("utf-8-sig", errors="replace")
    m = re.match(r"\s*(--+=?[^\r\n]+)", text)
    if not m:
        raise TableauError("response is not multipart; cannot split worksheets")
    out: dict[str, str] = {}
    for part in text.split(m.group(1).strip()):
        if "X-Tableau-Sheet-Name" not in part:
            continue
        name = re.search(r"X-Tableau-Sheet-Name:\s*([^\r\n]+)", part)
        halves = re.split(r"\r?\n\r?\n", part, maxsplit=1)
        if name and len(halves) == 2:
            out[name.group(1).strip()] = halves[1].strip()
    return out


def _pick(row: dict, *names: str):
    """Fetch a column by stripped name, tolerating Tableau's stray spaces."""
    for wanted in names:
        for key, value in row.items():
            if key is not None and key.strip() == wanted:
                return value
    return None


def _rows(sheets: dict[str, str], sheet: str) -> list[dict]:
    text = sheets.get(sheet)
    if not text:
        raise TableauError(
            f"worksheet {sheet!r} is absent or empty. Present: {sorted(sheets)}")
    return list(csv.DictReader(io.StringIO(text)))


@dataclass
class Extract:
    """One /allData response: every worksheet, plus where it came from.

    Kept separate from parsing because a single call returns all seven
    worksheets. Switching measure family is then a reparse of bytes already in
    hand rather than another round trip to Tableau.
    """
    sheets: dict[str, str]
    source_as_of_utc: str | None
    retrieved_at_utc: str | None
    origin: str                      # "live" | "cache"
    cache_file: str | None = None
    filters: dict[str, str] | None = None

    @property
    def worksheets(self) -> tuple[str, ...]:
        return tuple(sorted(self.sheets))


@dataclass
class Matrices:
    """Both matrices plus provenance.

    `t` and `t_plus` are {(cohort, mob): record}. A record always carries
    `bounce_pct` (float or None) and `is_observed_zero`. A missing key means
    the cell was blank -- which is NOT the same as 0.00%, and must never be
    coerced to it.
    """
    t: dict[tuple[str, int], dict]
    t_plus: dict[tuple[str, int], dict]
    source_as_of_utc: str | None
    retrieved_at_utc: str | None
    origin: str                      # "live" | "cache"
    cache_file: str | None = None
    worksheets: tuple[str, ...] = ()
    measure: str = ""
    measures_available: tuple[dict, ...] = ()
    filters: dict[str, str] | None = None

    @property
    def cohorts(self) -> list[str]:
        return sorted({c for c, _ in self.t}, key=cohort_key)

    @property
    def mobs(self) -> list[int]:
        return sorted({m for _, m in self.t})


def parse_matrices(sheets: dict[str, str], cfg: Config
                   ) -> tuple[dict, dict]:
    """Build the T and T+ cell dictionaries from the raw worksheet CSVs.

    The T pass runs first because it owns the shared POS denominator that the
    T+ worksheet does not carry.
    """
    t_cells: dict[tuple[str, int], dict] = {}
    base_by_cell: dict[tuple[str, int], float | None] = {}

    for row in _rows(sheets, cfg.sheet_t):
        key = _cell_key(row, cfg)
        if key is None:
            continue
        display = (_pick(row, COL_PCT_T) or "").strip()
        pct = to_float(display)
        base_m = to_millions(_pick(row, COL_DENOM))
        base_by_cell[key] = base_m
        t_cells[key] = {
            "cohort": key[0], "mob": key[1],
            "bounce_pct": pct,
            "bounce_pct_display": display,
            "bounced_m": to_millions(_pick(row, COL_NUM_T)),
            "base_m": base_m,
            "is_observed_zero": pct == 0.0,
            "partner": _pick(row, COL_PARTNER),
            "wt_avg_tenor": to_float(_pick(row, COL_TENOR)),
            "wt_avg_roi": to_float(_pick(row, COL_ROI)),
            "sanction_m": to_millions(_pick(row, COL_SANCTION)),
            # Source emits this as a fraction (0.0077); present as a percent.
            "rem_pos_pct": _as_percent(to_float(_pick(row, COL_REM_POS))),
        }

    tp_cells: dict[tuple[str, int], dict] = {}
    for row in _rows(sheets, cfg.sheet_t_plus):
        key = _cell_key(row, cfg)
        if key is None:
            continue
        display = (_pick(row, COL_PCT_T_PLUS, COL_PCT_T) or "").strip()
        pct = to_float(display)
        tp_cells[key] = {
            "cohort": key[0], "mob": key[1],
            "bounce_pct": pct,
            "bounce_pct_display": display,
            "bounced_m": to_millions(_pick(row, COL_NUM_T_PLUS)),
            # Denominator borrowed from the T worksheet: same POS base.
            "base_m": base_by_cell.get(key),
            "is_observed_zero": pct == 0.0,
            "partner": _pick(row, COL_PARTNER),
            "wt_avg_tenor": to_float(_pick(row, COL_TENOR)),
            "wt_avg_roi": to_float(_pick(row, COL_ROI)),
        }
    return t_cells, tp_cells


def _as_percent(fraction: float | None) -> float | None:
    return None if fraction is None else round(fraction * 100, 4)


def _cell_key(row: dict, cfg: Config) -> tuple[str, int] | None:
    cohort = (_pick(row, COL_COHORT) or "").strip()
    mob_raw = _pick(row, COL_MOB)
    if not cohort or mob_raw in (None, "") or not in_scope(cohort, cfg):
        return None
    try:
        return cohort, int(str(mob_raw).strip())
    except ValueError:
        return None


# -------------------------------------------------------------------- cache
def _cache_sort_key(path: Path) -> tuple[float, str]:
    """Order cached extracts oldest to newest.

    Modification time is the primary key because it is the one signal that
    does not depend on which tool wrote the file. Two earlier approaches both
    got this wrong:

      * sorting the whole filename is not chronological once tag prefixes
        differ, so `trendplot_...` beat a newer `nb_...` alphabetically;
      * sorting the timestamp embedded in the filename is not chronological
        either, because the research scripts stamp LOCAL time while this
        module stamps UTC. A 11:45 IST file would beat a 09:27 UTC one that is
        actually three hours newer.

    The embedded timestamp is kept only as a tiebreaker for files that share an
    mtime, which happens after a copy or a checkout.
    """
    m = _TS_IN_NAME.search(path.name)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (mtime, m.group(1) if m else "")


def cached_bodies(cfg: Config) -> list[Path]:
    """All saved /allData bodies, newest last."""
    found: list[Path] = []
    for directory in cfg.seed_cache_dirs:
        if directory.is_dir():
            found.extend(p for p in directory.glob("*.multipart") if p.is_file())
    return sorted(found, key=_cache_sort_key)


def load_cached(cfg: Config) -> tuple[dict[str, str], Path]:
    paths = cached_bodies(cfg)
    if not paths:
        searched = ", ".join(str(d) for d in cfg.seed_cache_dirs)
        raise NoDataAvailable(
            "No cached Tableau response found and the live fetch did not "
            f"succeed. Searched: {searched}. Run once while connected to the "
            "network that can reach Tableau.")
    newest = paths[-1]
    return split_multipart(newest.read_bytes()), newest


def _row_count(text: str | None) -> int:
    """Data rows in a worksheet CSV, header excluded."""
    if not text:
        return 0
    return max(0, sum(1 for line in text.splitlines() if line.strip()) - 1)


def discover_measures(sheets: dict[str, str], cfg: Config) -> list[dict]:
    """Which measure families the response actually carries.

    The view publishes a worksheet per family and per flag. Today only POS has
    rows; Count and SA arrive empty. Reporting what is present, rather than a
    hardcoded list, means a family starts working the moment Tableau begins
    populating it, with no code change.
    """
    names = {name.strip(): text for name, text in sheets.items()}
    found: list[dict] = []
    seen: set[str] = set()

    # A family is any worksheet whose name matches the template with flag "T".
    prefix, _, suffix = cfg.sheet_template.partition("{measure}")
    suffix = suffix.replace("{flag}", "")
    for name in names:
        if not (name.startswith(prefix.strip()) and name.endswith("T")):
            continue
        middle = name[len(prefix.strip()):].strip()
        if not middle.endswith("T"):
            continue
        measure = middle[:-1].strip() or middle
        if not measure or measure in seen:
            continue
        seen.add(measure)
        t_rows = _row_count(names.get(cfg.sheet_name(measure, "T")))
        tp_rows = _row_count(names.get(cfg.sheet_name(measure, "T+")))
        found.append({
            "id": measure,
            "label": measure,
            "t_rows": t_rows,
            "t_plus_rows": tp_rows,
            "available": t_rows > 0 and tp_rows > 0,
        })
    found.sort(key=lambda m: (not m["available"], m["id"]))
    return found


def fetch_extract(cfg: Config, prefer_live: bool | None = None) -> Extract:
    """One /allData response, preferring live and falling back to the cache.

    `origin` is reported so the UI can show a staleness banner instead of
    passing stale numbers off as current.
    """
    want_live = cfg.prefer_live if prefer_live is None else prefer_live
    selected = cfg.filters
    if want_live:
        try:
            with Session(cfg) as session:
                fresh = session.freshness()
                sheets = session.fetch_all_data(save_to=cfg.cache_dir,
                                                filters=selected)
            log.info("live fetch ok: %d worksheets, filters=%s",
                     len(sheets), signature(selected))
            return Extract(sheets=sheets,
                           source_as_of_utc=fresh["source_as_of_utc"],
                           retrieved_at_utc=fresh["retrieved_at_utc"],
                           origin="live", filters=dict(selected))
        except (TableauError, OSError, ValueError, KeyError) as e:
            log.warning("live fetch failed (%s); falling back to cache",
                        str(e)[:200])

    if selected:
        # The cache only ever holds the unfiltered portfolio. Serving it for a
        # filtered request would present one zone's or partner's numbers as
        # the whole book, which is worse than refusing.
        raise NoDataAvailable(
            f"Cannot apply filters ({signature(selected)}) without a live "
            f"connection: filtering happens on the Tableau server, and the "
            f"local cache holds only the unfiltered extract. Clear the "
            f"filters to work offline.")

    sheets, path = load_cached(cfg)
    # When reading a cache we know when the file was written, not when Tableau
    # last refreshed the datasource. Those are different claims, so the second
    # one is left empty rather than approximated.
    #
    # Modification time is used rather than the filename stamp because only
    # files this module wrote are known to be UTC; see _cache_sort_key.
    written = (dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
                 .replace(microsecond=0).isoformat())
    return Extract(sheets=sheets, source_as_of_utc=None,
                   retrieved_at_utc=written, origin="cache",
                   cache_file=path.name, filters={})


def matrices_from(extract: Extract, cfg: Config) -> Matrices:
    """Parse one measure family out of an extract already in hand."""
    measures = discover_measures(extract.sheets, cfg)
    known = {m["id"]: m for m in measures}

    # Skipped when worksheet names are pinned explicitly, because then the
    # measure label is decorative and need not match a discovered family.
    pinned = bool(cfg.sheet_t_override or cfg.sheet_t_plus_override)
    if not pinned:
        chosen = known.get(cfg.measure)
        if chosen is None:
            raise MeasureUnavailable(
                f"unknown measure {cfg.measure!r}. This view publishes: "
                f"{', '.join(sorted(known)) or 'none'}.")
        if not chosen["available"]:
            # An active filter that matched nothing empties every worksheet,
            # which looks identical to an unpopulated measure. Distinguish
            # them, or browsing partners reports the wrong cause.
            selected = extract.filters or {}
            if selected:
                raise FilterYieldsNoData(
                    f"No cohort history for {signature(selected)}. The filter "
                    f"is valid but this slice of the book is empty.")
            raise MeasureUnavailable(
                f"measure {cfg.measure!r} has no data in this extract "
                f"({cfg.sheet_t!r} has {chosen['t_rows']} rows, "
                f"{cfg.sheet_t_plus!r} has {chosen['t_plus_rows']}). "
                f"Tableau publishes the worksheet but has not populated it.")

    t_cells, tp_cells = parse_matrices(extract.sheets, cfg)
    return Matrices(
        t=t_cells, t_plus=tp_cells,
        source_as_of_utc=extract.source_as_of_utc,
        retrieved_at_utc=extract.retrieved_at_utc,
        origin=extract.origin, cache_file=extract.cache_file,
        worksheets=extract.worksheets,
        measure=cfg.measure,
        measures_available=tuple(measures),
        filters=dict(extract.filters or {}))


def load_matrices(cfg: Config, prefer_live: bool | None = None) -> Matrices:
    """Fetch and parse in one step. Convenience for scripts and the CLI."""
    return matrices_from(fetch_extract(cfg, prefer_live=prefer_live), cfg)
