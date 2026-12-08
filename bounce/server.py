"""
Local HTTP server for the cohort bounce dashboard.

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
from urllib.parse import urlparse

from .analysis import build_payload
from .config import Config
from .tableau import NoDataAvailable, TableauError, load_matrices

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
    """Caches the computed payload and serialises concurrent rebuilds.

    A live Tableau fetch takes several seconds, so without this every browser
    tab would trigger its own fetch. The lock means a burst of requests waits
    on one rebuild instead of stampeding the API.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._payload: dict | None = None
        self._built_at: float = 0.0
        self._error: str | None = None

    @property
    def age_seconds(self) -> float:
        return 0.0 if not self._built_at else time.time() - self._built_at

    def get(self, force: bool = False, prefer_live: bool | None = None) -> dict:
        with self._lock:
            fresh_enough = (self._payload is not None
                            and self.age_seconds < self.cfg.payload_ttl_seconds)
            if fresh_enough and not force:
                return self._payload
            return self._rebuild(prefer_live=prefer_live)

    def _rebuild(self, prefer_live: bool | None = None) -> dict:
        started = time.time()
        matrices = load_matrices(self.cfg, prefer_live=prefer_live)
        payload = build_payload(matrices, self.cfg)
        payload["meta"]["build_seconds"] = round(time.time() - started, 2)
        self._payload, self._built_at, self._error = payload, time.time(), None
        log.info("payload rebuilt in %.2fs (origin=%s, %d T findings)",
                 payload["meta"]["build_seconds"], matrices.origin,
                 payload["meta"]["counts"]["findings_t"])
        return payload

    def health(self) -> dict:
        payload = self._payload
        return {
            "status": "ok" if payload else "no-data",
            "payload_age_seconds": round(self.age_seconds, 1),
            "payload_ttl_seconds": self.cfg.payload_ttl_seconds,
            "origin": payload["meta"]["origin"] if payload else None,
            "source_as_of_utc": (payload["meta"]["source_as_of_utc"]
                                 if payload else None),
            "last_error": self._error,
        }

    def note_error(self, message: str) -> None:
        self._error = message


class Handler(BaseHTTPRequestHandler):
    server_version = "BounceDashboard/1.0"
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
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self._api_get(path)
        else:
            self._static(path)

    def do_HEAD(self) -> None:                                  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:                                  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/refresh":
            self._with_payload(force=True, prefer_live=True)
        else:
            self._error(HTTPStatus.NOT_FOUND, f"no POST route for {path}")

    def _api_get(self, path: str) -> None:
        if path in ("/api/dashboard", "/api/payload.json"):
            self._with_payload(force=False)
        elif path == "/api/health":
            self._json(HTTPStatus.OK, self.store.health())
        else:
            self._error(HTTPStatus.NOT_FOUND, f"no route for {path}")

    def _with_payload(self, force: bool, prefer_live: bool | None = None) -> None:
        try:
            payload = self.store.get(force=force, prefer_live=prefer_live)
        except NoDataAvailable as e:
            self.store.note_error(str(e))
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(e),
                        "Connect to the network that can reach Tableau, or "
                        "point BOUNCE_SEED_CACHE_DIRS at a directory holding "
                        "a saved .multipart response.")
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
