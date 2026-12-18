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
from .attribution import attribute, available_dimensions
from .config import Config
from . import viability
from .filters import FILTERS, FILTERS_BY_ID, signature
from .viability import annotate
from .tableau import (FilterYieldsNoData, MeasureUnavailable, NoDataAvailable,
                      Session, TableauError, fetch_extract, matrices_from)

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
        # Keyed by filter signature: a filtered slice is a different fetch,
        # and must never be served from the unfiltered extract.
        self._extracts: dict[str, tuple[float, object]] = {}
        self._payloads: dict[tuple[str, str], dict] = {}
        self._members: dict[str, list[str]] = {}
        self._built_at: float = 0.0
        self._error: str | None = None

    @property
    def age_seconds(self) -> float:
        return 0.0 if not self._built_at else time.time() - self._built_at

    def get(self, measure: str | None = None, force: bool = False,
            prefer_live: bool | None = None,
            selected: dict[str, str] | None = None) -> dict:
        cfg = self.cfg.with_filters(selected or {})
        sig = signature(cfg.filters)
        key = (sig, measure or cfg.measure)
        with self._lock:
            cached = self._extracts.get(sig)
            stale = not cached or (time.time() - cached[0]
                                   >= self.cfg.payload_ttl_seconds)
            if force or stale:
                extract = fetch_extract(cfg, prefer_live=prefer_live)
                self._extracts[sig] = (time.time(), extract)
                for existing in [k for k in self._payloads if k[0] == sig]:
                    del self._payloads[existing]
                self._built_at = time.time()
                self._error = None
            if key not in self._payloads:
                self._payloads[key] = self._build(cfg, key[1], sig)
            return self._payloads[key]

    def _build(self, cfg: Config, measure: str, sig: str) -> dict:
        started = time.time()
        scoped = cfg.for_measure(measure)
        matrices = matrices_from(self._extracts[sig][1], scoped)
        payload = build_payload(matrices, scoped)
        payload["meta"]["build_seconds"] = round(time.time() - started, 2)
        log.info("payload built: measure=%s filters=%s in %.2fs "
                 "(origin=%s, %d T findings)",
                 measure, sig, payload["meta"]["build_seconds"],
                 matrices.origin, payload["meta"]["counts"]["findings_t"])
        return payload

    def filter_options(self, prefer_live: bool | None = None) -> dict:
        """Selectable values per filter, discovered from sibling views.

        A successful lookup is cached for the process lifetime: dimension
        members change far more slowly than the numbers and each one costs a
        fetch. A FAILED lookup is not cached, so a hiccup during startup does
        not leave the filter permanently empty.
        """
        with self._lock:
            out = []
            for spec in FILTERS:
                # `not ... get()` rather than `not in`: an empty list means the
                # last attempt failed, and that has to be retried. Treating it
                # as cached left every dimension reading "0 renders" for the
                # life of the process after one bad fetch, with the UI
                # disabling the controls and offering no reason.
                if not self._members.get(spec.id):
                    self._members[spec.id] = self._lookup_members(spec)
                out.append({
                    "id": spec.id,
                    "label": spec.label,
                    "help": spec.help,
                    "values_complete": spec.values_complete,
                    "values": self._members[spec.id],
                })
            return {"filters": annotate(out, viability.load(self.cfg))}

    def _lookup_members(self, spec) -> list[str]:
        """Members for one filter, authenticating only when it is needed.

        A dimension whose members are hardcoded needs no network at all, so it
        must not be taken down by a credential failure that only concerns the
        ones read from a sibling view. Bureau Score Band and DP Band are
        exactly that case, and they are the two the drill-down most needs to
        stay available.
        """
        if not spec.source_view:
            return list(spec.fixed_values)
        try:
            with Session(self.cfg) as session:
                return session.fetch_filter_members(spec)
        except (TableauError, OSError, ValueError) as e:
            log.warning("could not list %s members: %s", spec.id, str(e)[:160])
            return []

    def members(self, prefer_live: bool | None = None) -> dict[str, list[str]]:
        """Candidate values per filter, for the viability probe."""
        self.filter_options(prefer_live=prefer_live)
        return dict(self._members)

    def warm(self, slices: list[dict[str, str]]) -> None:
        """Pre-build payloads so the first click on a filter is instant.

        Each filtered slice is a separate Tableau render of several seconds,
        so without this the UI stalls on every selection. Failures are logged
        and skipped: a slice with no history is an ordinary outcome and must
        not stop the rest.
        """
        for selected in slices:
            try:
                self.get(selected=selected)
            except (TableauError, NoDataAvailable) as e:
                log.info("warm %s skipped: %s",
                         signature(selected), str(e)[:100])

    def health(self) -> dict:
        newest = max((t for t, _ in self._extracts.values()), default=0.0)
        extract = next((e for t, e in self._extracts.values()
                        if t == newest), None)
        return {
            "status": "ok" if self._payloads else "no-data",
            "payload_age_seconds": round(self.age_seconds, 1),
            "payload_ttl_seconds": self.cfg.payload_ttl_seconds,
            "slices_cached": sorted({k[0] for k in self._payloads}),
            "measures_built": sorted({k[1] for k in self._payloads}),
            "origin": getattr(extract, "origin", None),
            "source_as_of_utc": getattr(extract, "source_as_of_utc", None),
            "last_error": self._error,
        }

    def note_error(self, message: str) -> None:
        self._error = message


class AttributionJobs:
    """Background cell attributions, because each one is many Tableau renders.

    A single attribution is one render per dimension member: 4 for Zone, 8 for
    DPD Bucket, measured at 2.6-6.5s each. That cannot sit inside a request, so
    it runs on a worker thread and the browser polls.

    Only one job executes at a time. The renders within a job are already
    serial, so letting two jobs overlap would double the load on a Tableau
    instance that is shared with real users for no gain in wall-clock time.
    Queued jobs report their position rather than pretending to be running.

    Results are keyed by scope + cell + dimensions and kept for the payload
    TTL, so re-opening a cell the reader already looked at is instant.
    """

    def __init__(self, cfg: Config, store: "PayloadStore"):
        self.cfg = cfg
        self.store = store
        self._lock = threading.Lock()
        self._worker = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._queue: list[str] = []

    @staticmethod
    def key(sig: str, measure: str, cohort: str, mob: int,
            dims: list[str]) -> str:
        return f"{sig}|{measure}|{cohort}|{mob}|{','.join(sorted(dims))}"

    def start(self, cohort: str, mob: int, dims: list[str],
              selected: dict[str, str] | None = None,
              measure: str | None = None) -> dict:
        cfg = self.cfg.with_filters(selected or {})
        if measure:
            cfg = cfg.for_measure(measure)
        if not cfg.prefer_live:
            # Filtering happens on the Tableau server and the local cache only
            # holds the unfiltered portfolio, so there is nothing to slice.
            raise NoDataAvailable(
                "Attribution needs a live Tableau connection: each slice is a "
                "server-side filtered render, and the local cache holds only "
                "the unfiltered extract. Restart without --offline.")

        job_id = self.key(signature(cfg.filters), cfg.measure, cohort, mob, dims)
        with self._lock:
            existing = self._jobs.get(job_id)
            if existing and existing["state"] in ("queued", "running", "done"):
                fresh = (existing["state"] != "done"
                         or time.time() - existing["finished_at"]
                         < self.cfg.payload_ttl_seconds)
                if fresh:
                    return self._public(job_id, existing)
            self._jobs[job_id] = {
                "state": "queued",
                "cohort": cohort, "mob": mob, "dims": dims,
                "done": 0, "total": 0, "label": "",
                "started_at": time.time(), "finished_at": 0.0,
                "result": None, "error": None,
            }
            self._queue.append(job_id)
            position = len(self._queue)
            self._jobs[job_id]["label"] = (
                "waiting for the running analysis to finish"
                if position > 1 else "starting")
            thread = threading.Thread(target=self._run, args=(job_id, cfg),
                                      daemon=True)
            thread.start()
            return self._public(job_id, self._jobs[job_id])

    def _run(self, job_id: str, cfg: Config) -> None:
        # Serialises jobs. The wait happens outside the state lock so status
        # polling keeps working while this thread blocks.
        with self._worker:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None:
                    return
                if job_id in self._queue:
                    self._queue.remove(job_id)
                job["state"] = "running"
                job["label"] = "starting"

            def progress(done: int, total: int, label: str) -> None:
                with self._lock:
                    job["done"] = done
                    job["total"] = total
                    job["label"] = label

            try:
                members = self.store.members()
                result = attribute(cfg, job["cohort"], job["mob"],
                                   dimension_ids=job["dims"], members=members,
                                   progress=progress)
            except (TableauError, NoDataAvailable, OSError, ValueError) as e:
                with self._lock:
                    job["state"] = "error"
                    job["error"] = f"{type(e).__name__}: {e}"
                    job["finished_at"] = time.time()
                log.warning("attribution %s failed: %s", job_id, str(e)[:200])
                return
            except Exception as e:                              # noqa: BLE001
                log.exception("attribution crashed")
                with self._lock:
                    job["state"] = "error"
                    job["error"] = f"{type(e).__name__}: {e}"
                    job["finished_at"] = time.time()
                return

            with self._lock:
                job["state"] = "done"
                job["result"] = result
                job["done"] = job["total"]
                job["label"] = "complete"
                job["finished_at"] = time.time()
            log.info("attribution %s done in %ss (%d renders)", job_id,
                     result["build_seconds"], result["renders"])

    def status(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return None if job is None else self._public(job_id, job)

    def _public(self, job_id: str, job: dict) -> dict:
        out = {
            "job": job_id,
            "state": job["state"],
            "cohort": job["cohort"], "mob": job["mob"], "dims": job["dims"],
            "done": job["done"], "total": job["total"],
            "label": job["label"],
            "elapsed_seconds": round(
                (job["finished_at"] or time.time()) - job["started_at"], 1),
        }
        if job["state"] == "done":
            out["result"] = job["result"]
        if job["state"] == "error":
            out["error"] = job["error"]
        return out


def _measure_of(query: dict) -> str | None:
    """Read ?measure= from a query string.

    Values are not validated here: an unknown or empty family is rejected by
    matrices_from with a message naming the worksheets it looked for, which is
    more useful than a generic 400.
    """
    values = query.get("measure") or []
    first = values[0].strip() if values else ""
    return first or None


def _filters_of(query: dict) -> dict[str, str]:
    """Read dimension filters from a query string.

    Each filterable field is its own parameter, e.g.
    ?Zone=North&Partner+Name=Vivo. Unknown parameters are ignored rather than
    rejected so that adding a UI control never 400s an older server.
    """
    out: dict[str, str] = {}
    for field in FILTERS_BY_ID:
        values = query.get(field) or []
        first = values[0].strip() if values else ""
        if first:
            out[field] = first
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "TableauAnalytics/1.0"
    store: PayloadStore
    jobs: AttributionJobs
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
        query = parse_qs(parsed.query)
        if parsed.path == "/api/attribution":
            self._start_attribution(query)
        elif parsed.path == "/api/refresh":
            self._with_payload(force=True, prefer_live=True,
                               measure=_measure_of(query),
                               selected=_filters_of(query))
        else:
            self._error(HTTPStatus.NOT_FOUND,
                        f"no POST route for {parsed.path}")

    def _api_get(self, path: str, query: dict) -> None:
        if path in ("/api/dashboard", "/api/payload.json"):
            self._with_payload(force=False, measure=_measure_of(query),
                               selected=_filters_of(query))
        elif path == "/api/filters":
            try:
                self._json(HTTPStatus.OK, self.store.filter_options())
            except Exception as e:                             # noqa: BLE001
                self._error(HTTPStatus.BAD_GATEWAY, f"{type(e).__name__}: {e}")
        elif path == "/api/attribution":
            job_id = (query.get("job") or [""])[0]
            status = self.jobs.status(job_id) if job_id else None
            if status is None:
                self._error(HTTPStatus.NOT_FOUND,
                            f"no attribution job {job_id!r}",
                            "Start one with POST /api/attribution"
                            "?cohort=&mob=&dims=")
            else:
                self._json(HTTPStatus.OK, status)
        elif path == "/api/attribution/dimensions":
            cfg = self.store.cfg.with_filters(_filters_of(query))
            try:
                members = self.store.members()
            except (TableauError, OSError) as e:
                members = {}
                log.warning("dimension members unavailable: %s", str(e)[:160])
            dims = []
            for spec in available_dimensions(cfg):
                values = members.get(spec["id"], [])
                dims.append({**spec, "values": values,
                             "renders": len(values)})
            self._json(HTTPStatus.OK, {
                "dimensions": dims,
                "live": cfg.prefer_live,
                "filters": dict(cfg.filters),
            })
        elif path == "/api/health":
            self._json(HTTPStatus.OK, self.store.health())
        else:
            self._error(HTTPStatus.NOT_FOUND, f"no route for {path}")

    def _start_attribution(self, query: dict) -> None:
        cohort = (query.get("cohort") or [""])[0].strip()
        raw_mob = (query.get("mob") or [""])[0].strip()
        dims = [d for d in (query.get("dims") or [""])[0].split(",") if d]
        if not cohort or not raw_mob:
            self._error(HTTPStatus.BAD_REQUEST,
                        "cohort and mob are required",
                        "e.g. /api/attribution?cohort=01-2026&mob=4&dims=Zone")
            return
        try:
            mob = int(raw_mob)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, f"mob {raw_mob!r} is not a number")
            return
        try:
            status = self.jobs.start(cohort, mob, dims,
                                     selected=_filters_of(query),
                                     measure=_measure_of(query))
        except NoDataAvailable as e:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(e),
                        "Attribution is a live-only feature.")
        except Exception as e:                                  # noqa: BLE001
            log.exception("could not start attribution")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"{type(e).__name__}: {e}")
        else:
            self._json(HTTPStatus.ACCEPTED, status)

    def _with_payload(self, force: bool, prefer_live: bool | None = None,
                      measure: str | None = None,
                      selected: dict[str, str] | None = None) -> None:
        try:
            payload = self.store.get(measure=measure, force=force,
                                     prefer_live=prefer_live,
                                     selected=selected)
        except NoDataAvailable as e:
            self.store.note_error(str(e))
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(e),
                        "Connect to the network that can reach Tableau, or "
                        "point BOUNCE_SEED_CACHE_DIRS at a directory holding "
                        "a saved .multipart response.")
        except FilterYieldsNoData as e:
            # Ordinary browsing outcome, not a fault: most partners have no
            # cohort history. 404 so the UI can keep the previous view.
            self._error(HTTPStatus.NOT_FOUND, str(e),
                        "Pick a different combination. Clearing one filter at "
                        "a time shows which one empties the slice.")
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
                   {"store": store, "jobs": AttributionJobs(cfg, store),
                    "web_dir": cfg.web_dir})
    server = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    server.daemon_threads = True
    return server
