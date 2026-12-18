"""
Configuration for Tableau Analytics.

Every value is overridable by environment variable, so the same code runs on a
laptop against the saved Tableau view and in a container against a different
site without editing source. No secret is ever stored in this file: credentials
are read at call time by `tableau.Credentials`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent        # dashboard/bounce
APP_DIR = PKG_DIR.parent                         # dashboard
WORKSPACE = APP_DIR.parent                       # repo root


def _str(key: str, default: str) -> str:
    v = os.environ.get(key)
    return v if v not in (None, "") else default


def _int(key: str, default: int) -> int:
    try:
        return int(os.environ[key])
    except (KeyError, ValueError):
        return default


def _float(key: str, default: float) -> float:
    try:
        return float(os.environ[key])
    except (KeyError, ValueError):
        return default


def _bool(key: str, default: bool) -> bool:
    v = os.environ.get(key)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


# The detection thresholds are defaults chosen to be defensible. They have NOT
# been signed off by credit risk. The UI repeats this warning; do not remove it.
RULE_VERSION = "vertical-mad-0.2-UNAPPROVED"


@dataclass(frozen=True)
class Config:
    """Immutable run configuration."""

    # ---------------------------------------------------------- Tableau
    server: str = field(default_factory=lambda: _str(
        "TABLEAU_SERVER", "https://reports.dmifinance.in"))
    site: str = field(default_factory=lambda: _str("TABLEAU_SITE", "dmi"))
    api_version: str = field(default_factory=lambda: _str(
        "TABLEAU_API_VERSION", "3.30"))
    view_id: str = field(default_factory=lambda: _str(
        "TABLEAU_VIEW_ID", "5189a1d3-b8ce-4b91-8abb-b114a711b2b7"))
    datasource_luid: str = field(default_factory=lambda: _str(
        "TABLEAU_DATASOURCE_LUID", "b7ed3aca-b9d9-474f-bc53-2e1e988be211"))
    # Which measure family to read. The view publishes one worksheet pair per
    # family and today only POS carries rows, but the others are already in
    # the response, so the selector is driven by what the data contains rather
    # than by a hardcoded list.
    measure: str = field(default_factory=lambda: _str("BOUNCE_MEASURE", "POS"))
    sheet_template: str = field(default_factory=lambda: _str(
        "BOUNCE_SHEET_TEMPLATE", "Cohortwise {measure} {flag}"))
    # Explicit overrides win over the template, for a view that names its
    # worksheets differently.
    sheet_t_override: str = field(default_factory=lambda: _str(
        "BOUNCE_SHEET_T", ""))
    sheet_t_plus_override: str = field(default_factory=lambda: _str(
        "BOUNCE_SHEET_T_PLUS", ""))

    # ------------------------------------------------------------ scope
    # The saved view state this data reflects. These two are descriptive
    # labels, but not for the reason this comment used to give: it claimed
    # vf_ filters never propagate into the inner worksheets, and that is
    # wrong (see bounce.filters). They are descriptive because `vf_Cohort`
    # specifically IS one of the fields Tableau drops, so the cohort window
    # is applied locally in tableau.in_scope after the rows arrive.
    cohort_first: str = field(default_factory=lambda: _str(
        "BOUNCE_COHORT_FIRST", "04-2025"))
    cohort_last: str = field(default_factory=lambda: _str(
        "BOUNCE_COHORT_LAST", "10-2026"))
    partner_label: str = field(default_factory=lambda: _str(
        "BOUNCE_PARTNER_LABEL", "Samsung Mobility"))
    # Dimension filter selection, as (field, value) pairs. A tuple rather than
    # a dict so the config stays hashable and usable as a cache key.
    filter_pairs: tuple[tuple[str, str], ...] = ()

    # -------------------------------------------------------- detection
    min_history: int = field(default_factory=lambda: _int(
        "BOUNCE_MIN_HISTORY", 5))
    materiality_pp: float = field(default_factory=lambda: _float(
        "BOUNCE_MATERIALITY_PP", 2.0))
    z_threshold: float = field(default_factory=lambda: _float(
        "BOUNCE_Z_THRESHOLD", 3.5))
    local_window: int = field(default_factory=lambda: _int(
        "BOUNCE_LOCAL_WINDOW", 6))

    # ---------------------------------------------------------- runtime
    # 240s (the value the research scripts used) would hang a web worker.
    http_timeout: float = field(default_factory=lambda: _float(
        "BOUNCE_HTTP_TIMEOUT", 90.0))
    payload_ttl_seconds: int = field(default_factory=lambda: _int(
        "BOUNCE_PAYLOAD_TTL", 900))
    prefer_live: bool = field(default_factory=lambda: _bool(
        "BOUNCE_PREFER_LIVE", True))

    host: str = field(default_factory=lambda: _str("BOUNCE_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _int("BOUNCE_PORT", 8787))

    # ------------------------------------------------------------ paths
    cache_dir: Path = field(default_factory=lambda: Path(_str(
        "BOUNCE_CACHE_DIR", str(APP_DIR / "cache"))).expanduser())
    web_dir: Path = field(default_factory=lambda: Path(_str(
        "BOUNCE_WEB_DIR", str(APP_DIR / "web"))).expanduser())
    env_file: Path = field(default_factory=lambda: Path(_str(
        "BOUNCE_ENV_FILE", str(WORKSPACE / ".env"))).expanduser())

    def __post_init__(self) -> None:
        if self.min_history < 2:
            raise ValueError("min_history must be >= 2 for a median+MAD rule")
        if self.local_window < self.min_history:
            raise ValueError(
                f"local_window ({self.local_window}) < min_history "
                f"({self.min_history}): the LOCAL detector could never fire")

    # ------------------------------------------------------------ derived
    @property
    def api_base(self) -> str:
        return f"{self.server}/api/{self.api_version}"

    @property
    def mode_label(self) -> str:
        """Display label for the measure family, e.g. POS, Count, SA."""
        return self.measure

    @property
    def sheet_t(self) -> str:
        return self.sheet_t_override or self.sheet_name(self.measure, "T")

    @property
    def sheet_t_plus(self) -> str:
        return self.sheet_t_plus_override or self.sheet_name(self.measure, "T+")

    def sheet_name(self, measure: str, flag: str) -> str:
        return self.sheet_template.format(measure=measure, flag=flag)

    def with_filters(self, selected: dict[str, str]) -> "Config":
        """A copy carrying a dimension filter selection.

        Stored as a sorted tuple of pairs so the config stays hashable and the
        cache key is order-independent.
        """
        from .filters import normalise
        clean = normalise(selected)
        return replace(self, filter_pairs=tuple(sorted(clean.items())))

    @property
    def filters(self) -> dict[str, str]:
        return dict(self.filter_pairs)

    def for_measure(self, measure: str) -> "Config":
        """A copy reading a different measure family.

        Overrides are dropped, because an explicit sheet name pins one family
        and would silently ignore the switch.
        """
        if measure == self.measure:
            return self
        return replace(self, measure=measure,
                       sheet_t_override="", sheet_t_plus_override="")

    @property
    def seed_cache_dirs(self) -> tuple[Path, ...]:
        """Read-only directories searched for a previously saved /allData body.

        The research folder's `data/` is included so a laptop that already
        pulled data can run the dashboard offline immediately. Both are
        gitignored, so on a fresh clone neither exists and the dashboard
        reports "no data" rather than inventing numbers.
        """
        extra = os.environ.get("BOUNCE_SEED_CACHE_DIRS", "")
        dirs = [self.cache_dir, WORKSPACE / "cohort_bounce_T_POS" / "data"]
        dirs += [Path(p).expanduser() for p in extra.split(os.pathsep) if p]
        seen, out = set(), []
        for d in dirs:
            if d not in seen:
                seen.add(d)
                out.append(d)
        return tuple(out)

    @property
    def rule_version(self) -> str:
        return RULE_VERSION

    def rule_settings(self) -> dict:
        return {
            "version": RULE_VERSION,
            "min_history": self.min_history,
            "materiality_pp": self.materiality_pp,
            "z_threshold": self.z_threshold,
            "local_window": self.local_window,
        }

    def scope(self) -> dict:
        return {
            "cohort_first": self.cohort_first,
            "cohort_last": self.cohort_last,
            "measure": self.measure,
            "sheet_t": self.sheet_t,
            "sheet_t_plus": self.sheet_t_plus,
            "view_id": self.view_id,
            "server": self.server,
            "site": self.site,
            "partner": self.partner_label,
            "mode": self.mode_label,
        }
