#!/usr/bin/env python3
"""
Start Tableau Analytics on localhost.

    python run.py                      # live Tableau, fall back to cache
    python run.py --offline            # cached extract only, no network
    python run.py --port 9000
    python run.py --export payload.json   # build the payload and exit

Requires Python 3.11 or newer. No third-party packages.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bounce.analysis import build_payload                       # noqa: E402
from bounce.config import Config                                # noqa: E402
from bounce.server import PayloadStore, build_server            # noqa: E402
from bounce.tableau import NoDataAvailable, TableauError, load_matrices  # noqa: E402

BANNER = """
  Tableau Analytics \u2014 cohort bounce, T vs T+1
  ------------------------------------------
  url         http://{host}:{port}
  data        {origin}{detail}
  source      as-of {as_of} (UTC)
  scope       {partner} / {mode} / cohorts {first}..{last}
  measures    {measures}
  matrix      {cohorts} cohorts x {mobs} loan ages, {reported} reported cells
  findings    {findings} on T, {findings_tp} on T+1, {findings_res} on resolution
  rule        {rule}

  Thresholds are NOT risk-approved. Tune them with credit risk.
  Press Ctrl+C to stop.
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="Tableau Analytics",
        description="Serve the cohort bounce T / T+1 analysis locally.")
    p.add_argument("--host", help="interface to bind (default 127.0.0.1)")
    p.add_argument("--port", type=int, help="port to bind (default 8787)")
    p.add_argument("--measure", metavar="NAME",
                   help="measure family to open with (POS, Count, SA). "
                        "Only families Tableau has populated can be read; the "
                        "page lists the rest as unavailable.")
    p.add_argument("--offline", action="store_true",
                   help="skip the live fetch and use the newest cached "
                        "extract")
    p.add_argument("--no-browser", action="store_true",
                   help="do not open a browser window")
    p.add_argument("--export", metavar="PATH",
                   help="write the payload as JSON and exit without serving")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="debug logging")
    return p.parse_args(argv)


def make_config(args: argparse.Namespace) -> Config:
    overrides = {}
    if args.host:
        overrides["host"] = args.host
    if args.port:
        overrides["port"] = args.port
    if args.offline:
        overrides["prefer_live"] = False
    if args.measure:
        # An explicit sheet override would pin one family and silently ignore
        # the flag, so drop it.
        overrides["measure"] = args.measure
        overrides["sheet_t_override"] = ""
        overrides["sheet_t_plus_override"] = ""
    return Config(**overrides)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S")
    cfg = make_config(args)

    if args.export:
        return _export(cfg, Path(args.export))

    store = PayloadStore(cfg)
    try:
        payload = store.get(force=True)
    except (NoDataAvailable, TableauError) as e:
        # Serve anyway: the UI renders the error and the Refresh button can
        # retry once the VPN is up, which beats dying at startup.
        logging.error("%s", e)
        payload = None

    try:
        server = build_server(cfg, store)
    except OSError as e:
        logging.error("cannot bind %s:%s - %s", cfg.host, cfg.port, e)
        logging.error("another process may already hold the port; try --port")
        return 1

    url = f"http://{cfg.host}:{cfg.port}"
    print(_banner(cfg, payload, url))
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:                                       # noqa: BLE001
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopping")
    finally:
        server.shutdown()
        server.server_close()
    return 0


def _banner(cfg: Config, payload: dict | None, url: str) -> str:
    if payload is None:
        return (f"\n  Tableau Analytics \u2014 cohort bounce, T vs T+1\n"
                f"  ------------------------------------------\n"
                f"  url    {url}\n"
                f"  data   UNAVAILABLE - no live fetch and no cached extract\n"
                f"         The page will show the error and let you retry.\n")
    meta = payload["meta"]
    counts = meta["counts"]
    scope = meta["scope"]
    detail = (f" ({meta['cache_file']})"
              if meta["origin"] == "cache" and meta["cache_file"] else "")
    measures = ", ".join(
        f"{m['id']} ({m['t_rows']} rows)" if m["available"]
        else f"{m['id']} (no data)"
        for m in meta.get("measures", [])) or "unknown"
    return BANNER.format(
        host=cfg.host, port=cfg.port,
        origin=meta["origin"], detail=detail,
        as_of=meta["source_as_of_utc"] or "unknown",
        partner=scope["partner"], mode=scope["mode"], measures=measures,
        first=scope["cohort_first"], last=scope["cohort_last"],
        cohorts=counts["cohorts"], mobs=counts["mobs"],
        reported=counts["cells_reported"],
        findings=counts["findings_t"],
        findings_tp=counts["findings_t_plus"],
        findings_res=counts["findings_resolved"],
        rule=meta["rule"]["version"])


def _export(cfg: Config, target: Path) -> int:
    try:
        payload = build_payload(load_matrices(cfg), cfg)
    except (NoDataAvailable, TableauError) as e:
        logging.error("%s", e)
        return 2
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, allow_nan=False,
                                 default=str), encoding="utf-8")
    counts = payload["meta"]["counts"]
    print(f"wrote {target} "
          f"({target.stat().st_size / 1024:.0f} KB, "
          f"{counts['cells_reported']} cells, "
          f"{counts['findings_t']} T findings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
