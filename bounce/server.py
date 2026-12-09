"""
Local HTTP server for Tableau Analytics.

Standard library only. The research code in this repository depends on nothing
but the standard library plus matplotlib, and keeping that property means this
dashboard runs after `git clone` with no pip install, no npm install and no CDN
reachable. That matters on a corporate network where the Tableau endpoint is
already behind a VPN and a TLS-inspecting proxy.

Bound to 127.0.0.1 by default. The payload contains real portfolio figures, so
binding to all interfaces is an explicit choice (`--host 0.0.0.0`) and the
startup banner says what was bound.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .analysis import build_payload
from .config import Config
from .tableau import (MeasureUnavailable, NoDataAvailable, TableauError,
                      fetch_extract, matrices_from)

log = logging.getLogger(__name__)

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".woff2": "font/woff2",
}


class PayloadStore:
    """Caches the extract and one payload per measure family.

    A live Tableau fetch takes several seconds, so without this every browser
    tab would trigger its own. The lock means a burst of requests waits on one
    rebuild instead of stampeding the API.

    The extract is cached separately from the payloads because a single
    /allData response carries every worksheet. Switching measure family is
    then a reparse of bytes already held, with no network call.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._extract = None
        self._payloads: dict[str, dict] = {}
        self._built_at: float = 0.0
        self._error: str | None = None

    @property
    def age_seconds(self) -> float:
        return 0.0 if not self._built_at else time.time() - self._built_at

    def get(self, measure: str | None = None, force: bool = False,
            prefer_live: bool | None = None) -> dict:
        key = measure or self.cfg.measure
        with self._lock:
            stale = self.age_seconds >= self.cfg.payload_ttl_seconds
            if force or stale or self._extract is None:
                self._refetch(prefer_live=prefer_live)
            if key not in self._payloads:
                self._payloads[key] = self._build(key)
            return self._payloads[key]

    def _refetch(self, prefer_live: bool | None = None) -> None:
        self._extract = fetch_extract(self.cfg, prefer_live=prefer_live)
        self._payloads.clear()
        self._built_at = time.time()
        self._error = None

    def _build(self, measure: str) -> dict:
        started = time.time()
        cfg = self.cfg.for_measure(measure)
        matrices = matrices_from(self._extract, cfg)
        payload = build_payload(matrices, cfg)
        payload["meta"]["build_seconds"] = round(time.time() - started, 2)
        log.info("payload built for %s in %.2fs (origin=%s, %d T findings)",
                 measure, payload["meta"]["build_seconds"], matrices.origin,
                 payload["meta"]["counts"]["findings_t"])
        return payload

    def health(self) -> dict:
        extract = self._extract
        return {
            "status": "ok" if self._payloads else "no-data",
            "payload_age_seconds": round(self.age_seconds, 1),
            "payload_ttl_seconds": self.cfg.payload_ttl_seconds,
            "measures_built": sorted(self._payloads),
            "origin": extract.origin if extract else None,
            "source_as_of_utc": extract.source_as_of_utc if extract else None,
            "last_error": self._error,
        }

    def note_error(self, message: str) -> None:
        self._error = message


def _measure_of(query: dict) -> str | None:
    """Read ?measure= from a query string.

    Values are not validated here: an unknown or empty family is rejected by
    matrices_from with a message naming the worksheets it looked for, which is
    more useful than a generic 400.
    """
    values = query.get("measure") or []
    first = values[0].strip() if values else ""
    return first or None


class Handler(BaseHTTPRequestHandler):
    server_version = "TableauAnalytics/1.0"
    store: PayloadStore
    web_dir: Path

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, content_type: str,
              extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Numbers change under the browser; never let a proxy or the browser
        # serve a stale matrix.
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        body = json.dumps(data, allow_nan=False, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str, hint: str = "") -> None:
        self._json(status, {"error": message, "hint": hint})

    # -------------------------------------------------------------- routing
    def do_GET(self) -> None:                                   # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self._api_get(parsed.path, parse_qs(parsed.query))
        else:
            self._static(parsed.path)

    def do_HEAD(self) -> None:                                  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:                                  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/refresh":
            self._with_payload(force=True, prefer_live=True,
                               measure=_measure_of(parse_qs(parsed.query)))
        else:
            self._error(HTTPStatus.NOT_FOUND,
                        f"no POST route for {parsed.path}")

    def _api_get(self, path: str, query: dict) -> None:
        if path in ("/api/dashboard", "/api/payload.json"):
            self._with_payload(force=False, measure=_measure_of(query))
        elif path == "/api/health":
            self._json(HTTPStatus.OK, self.store.health())
        else:
            self._error(HTTPStatus.NOT_FOUND, f"no route for {path}")

    def _with_payload(self, force: bool, prefer_live: bool | None = None,
                      measure: str | None = None) -> None:
        try:
            payload = self.store.get(measure=measure, force=force,
                                     prefer_live=prefer_live)
        except NoDataAvailable as e:
            self.store.note_error(str(e))
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(e),
                        "Connect to the network that can reach Tableau, or "
                        "point BOUNCE_SEED_CACHE_DIRS at a directory holding "
                        "a saved .multipart response.")
        except MeasureUnavailable as e:
            # A request problem, not a connection or credential problem.
            self._error(HTTPStatus.BAD_REQUEST, str(e),
                        "Pick a measure the page lists as available. Empty "
                        "families are published by the view but not yet "
                        "populated by Tableau, and nothing here can fill them.")
        except TableauError as e:
            self.store.note_error(str(e))
            self._error(HTTPStatus.BAD_GATEWAY, str(e),
                        "Check the PAT name and secret. A Tableau Cloud PAT "
                        "expires after 15 consecutive unused days.")
        except Exception as e:                                  # noqa: BLE001
            log.exception("payload build failed")
            self.store.note_error(str(e))
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR,
                        f"{type(e).__name__}: {e}")
        else:
            self._json(HTTPStatus.OK, payload)

    # --------------------------------------------------------------- static
    def _static(self, path: str) -> None:
        relative = "index.html" if path in ("", "/") else path.lstrip("/")
        try:
            target = (self.web_dir / relative).resolve()
            target.relative_to(self.web_dir.resolve())
        except (ValueError, OSError):
            # Anything that escapes the web directory is refused outright.
            self._error(HTTPStatus.FORBIDDEN, "path outside the web root")
            return
        if not target.is_file():
            self._error(HTTPStatus.NOT_FOUND, f"not found: {relative}")
            return
        content_type = CONTENT_TYPES.get(target.suffix.lower(),
                                         "application/octet-stream")
        self._send(HTTPStatus.OK, target.read_bytes(), content_type)


def build_server(cfg: Config, store: PayloadStore) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,),
                   {"store": store, "web_dir": cfg.web_dir})
    server = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    server.daemon_threads = True
    return server
