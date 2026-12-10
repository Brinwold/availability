"""The HTTP face: a thin, honest wrapper around ``availability.check_name``.

There is no second implementation of anything here. This module parses a
request, refuses it if it is nonsense or too expensive, calls the engine under
a concurrency cap, and serialises whatever the engine said. Every verdict rule
(``free`` only from a registry 404, controls inside the document, errors never
cached) lives in ``availability/`` and stays there.

Status code contract, which the plan pins:

===== ==============================================================
200   an honest document -- including documents whose controls failed
400   the caller's request was unusable (name, TLDs, body); on the
      HTML route that is a 400 page with the form and the alert
404   no such route or static file
405   right route, wrong method (``Allow`` header included)
413   body over the 64 KiB cap
429   rate-limited (``Retry-After`` means seconds); the HTML route
      answers the §5.4 banner page at this status, not 200
500   a bug in this process; never a verdict
===== ==============================================================

Every error body is ``{"error": {"code": ..., "message": ...}}``. There is no
CORS in v1: the page is same-origin and a public API that any web page can
drive through a visitor's IP is a decision, not a convenience.

``GET /`` is dual-mode (§8 ruling A): no ``name`` parameter is the bare form,
exempt from the rate limit like any other static file; a ``name`` parameter is
the server-rendered, streamed result page from §6A, charged one token per name
from the same bucket as ``/check``.
"""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from availability import (__version__, check_name, iter_checks, normalise,
                          source_keys)

from . import page
from .limits import RateLimiter

#: A 10-name JSON body is under 1 KiB; 64 KiB is already absurd.
MAX_BODY = 64 * 1024

#: Plan: POST accepts at most ten names.
MAX_BATCH = 10

#: The plan prices a check at one token per *name*; a TLD list is free. Left
#: uncapped, `?name=x&tlds=<a thousand>` would be one token and a thousand
#: registry probes, which is the ban we are trying to avoid. Ten is generous
#: for a person comparing a name across the TLDs they would actually register.
MAX_TLDS = 10

#: Plan: a handler may not sit on a socket longer than this.
SOCKET_TIMEOUT = 30.0

#: §6A: the page owns the last word. With the engine's 3s per-probe timeout an
#: in-flight source becomes an honest `error` verdict before this closes, so a
#: late row is never fabricated -- but a row is never silently missing either.
PAGE_BUDGET = 4.0

STATIC_DIR = Path(__file__).resolve().parent / "static"

ERROR_CODES = {
    400: "bad_request",
    404: "not_found",
    405: "method_not_allowed",
    413: "body_too_large",
    429: "rate_limited",
    500: "internal_error",
}


def error_body(code, message):
    return {"error": {"code": code, "message": message}}


class HttpError(Exception):
    """Raised inside a handler to answer with an error document."""

    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


# ---------------------------------------------------------------------------
# Configuration


class Settings:
    """Env-backed knobs, all optional, all documented in .env.example."""

    def __init__(self, port=8080, host="0.0.0.0", capacity=20, refill_per_min=10,
                 max_concurrent_checks=8):
        self.port = int(port)
        self.host = host
        self.capacity = int(capacity)
        self.refill_per_min = int(refill_per_min)
        self.max_concurrent_checks = max(1, int(max_concurrent_checks))

    @classmethod
    def from_env(cls, environ=None):
        environ = os.environ if environ is None else environ
        return cls(
            port=_env_int(environ, "PORT", 8080),
            host=environ.get("AVAIL_HOST") or "0.0.0.0",
            capacity=_env_int(environ, "AVAIL_RATE_CAPACITY", 20),
            refill_per_min=_env_int(environ, "AVAIL_RATE_REFILL_PER_MIN", 10),
            max_concurrent_checks=_env_int(environ, "AVAIL_MAX_CONCURRENT_CHECKS", 8),
        )


def _env_int(environ, name, default):
    raw = environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        print(f"webapp: ignoring non-numeric {name}={raw!r}, using {default}",
              file=sys.stderr)
        return default


# ---------------------------------------------------------------------------
# The application object


class App:
    """Everything a request needs, built once: engine, cache, limits, pool."""

    def __init__(self, settings=None, engine=None, cache=None, limiter=None,
                 iterator=None, clock=time.monotonic):
        from availability import results as results_module

        self.settings = settings or Settings.from_env()
        self.engine = engine if engine is not None else check_name
        # The page's row-by-row seam. It is the same engine: `iter_checks`
        # yields the very per-source documents `check_name` puts in a document.
        self.iterator = iterator if iterator is not None else iter_checks
        self.cache = cache if cache is not None else results_module.memory_cache()
        self.limiter = limiter if limiter is not None else RateLimiter(
            capacity=self.settings.capacity,
            refill_per_min=self.settings.refill_per_min,
            clock=clock,
        )
        # Guards *engine calls*, not requests: a request may fan a batch into
        # the pool without ever holding a slot itself, so a slot is never
        # waited on while held (that is the deadlock this shape avoids).
        self.semaphore = threading.BoundedSemaphore(self.settings.max_concurrent_checks)
        self._pool = ThreadPoolExecutor(
            max_workers=self.settings.max_concurrent_checks,
            thread_name_prefix="availability-check",
        )

    def check_one(self, label, tlds):
        """One engine call, one semaphore slot."""
        with self.semaphore:
            return self.engine(label, tuple(tlds), cache=self.cache)

    def check_many(self, labels, tlds):
        """Fan the batch into the pool; the caller holds no slot while waiting."""
        if not labels:
            return []
        futures = [self._pool.submit(self.check_one, label, tlds) for label in labels]
        return [future.result() for future in futures]

    def stream(self, label, tlds):
        """Row-by-row verdicts for the page, under one semaphore slot.

        The slot is held for the whole fan-out, which is one engine call, not
        one per row: the page never acquires a second slot while holding this
        one.
        """
        with self.semaphore:
            yield from self.iterator(label, tuple(tlds), cache=self.cache)

    def close(self):
        self._pool.shutdown(wait=False)


# ---------------------------------------------------------------------------
# The handler


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "availability"
    sys_version = ""

    app = None  # set by make_handler / make_server

    # -- plumbing ----------------------------------------------------------

    def setup(self):
        super().setup()
        # A slow client gets 30 s per socket operation, then the connection dies.
        self.connection.settimeout(SOCKET_TIMEOUT)

    def log_message(self, format, *args):
        sys.stderr.write("webapp %s - %s\n" % (self.address_string(), format % args))

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")

    def _dispatch(self, method):
        self._body_consumed = False
        self._streaming = False
        try:
            self._route(method)
        except HttpError as exc:
            headers = dict(exc.headers)
            if self.command in ("POST", "PUT", "PATCH") and not self._body_consumed:
                # We are answering without draining the body, so this
                # connection cannot be reused: say so instead of leaving the
                # next request line to be parsed out of the leftover bytes.
                self.close_connection = True
                headers.setdefault("Connection", "close")
            if exc.status == 404 and self._wants_html():
                # A browser asked for a page we do not have: §5.4's 404 page,
                # not a JSON body in the tab. /check and /healthz stay JSON.
                return self._send_html(404, page.missing_page())
            self._send_json(exc.status, error_body(exc.code, exc.message), headers)
            return
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception:  # a bug here, never a verdict about a name
            traceback.print_exc(file=sys.stderr)
            if self._streaming:
                # The status line and part of the body are already on the
                # wire: there is no honest 500 left to send, only a close.
                self.close_connection = True
                return
            if self._wants_html():
                return self._send_html(500, page.broken_page())
            self._send_json(500, error_body("internal_error",
                                            "the service hit an internal error"))

    def _route(self, method):
        parts = urllib.parse.urlsplit(self.path)
        route = urllib.parse.unquote(parts.path)
        query = parts.query

        if route == "/healthz":
            return self._require(method, "GET", self._healthz)
        if route == "/check":
            if method == "GET":
                return self._get_check(query)
            if method == "POST":
                return self._post_check()
            return self._method_not_allowed("GET, POST")
        if route == "/" and _has_name(query):
            # §8 ruling A: the front page is dual-mode, not a third route.
            return self._require(method, "GET", lambda: self._page(query))
        if method == "GET":
            return self._static(route)
        if _static_target(route)[1] is not None:
            return self._method_not_allowed("GET")
        return self._missing_route()

    # -- routes ------------------------------------------------------------

    def _healthz(self):
        self._send_json(200, {"status": "ok", "version": __version__})

    def _get_check(self, query):
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        names = params.get("name", [])
        if len(names) != 1 or not names[0].strip():
            raise HttpError(400, "missing_name",
                            "GET /check needs exactly one ?name=<label>")
        tlds = _split_tlds(",".join(params.get("tlds", ["com"])))
        _check_tld_count(tlds)
        label, clean_tlds = self._validate(names[0], tlds)

        self._charge(self._client_ip(), 1)
        document = self._run(lambda: self.app.check_one(label, clean_tlds))
        self._send_json(200, document)

    def _post_check(self):
        payload = self._read_json()
        if not isinstance(payload, dict):
            raise HttpError(400, "malformed_body", "the body must be a JSON object")

        names = payload.get("names")
        if not isinstance(names, list) or not names:
            raise HttpError(400, "missing_name",
                            'the body needs "names": a non-empty list of labels')
        if any(not isinstance(name, str) for name in names):
            raise HttpError(400, "invalid_name", "every name must be a string")

        tlds = payload.get("tlds", ["com"])
        if isinstance(tlds, str):
            tlds = _split_tlds(tlds)
        if not isinstance(tlds, list) or not all(isinstance(t, str) for t in tlds):
            raise HttpError(400, "invalid_tld", '"tlds" must be a list of TLD strings')
        _check_tld_count(tlds)

        labels, clean_tlds = [], None
        for name in names:
            label, clean = self._validate(name, tlds)
            if clean_tlds is None:
                clean_tlds = clean
            elif clean != clean_tlds:
                # normalise() is deterministic; this cannot happen, but a
                # batch is one question, so it is asserted rather than assumed.
                raise HttpError(400, "invalid_tld", "the batch must share one TLD list")
            if label not in labels:  # duplicates collapse, order is preserved
                labels.append(label)
        if len(labels) > MAX_BATCH:
            raise HttpError(400, "batch_too_large",
                            f"at most {MAX_BATCH} distinct names per request")

        self._charge(self._client_ip(), len(labels))
        documents = self._run(lambda: self.app.check_many(labels, clean_tlds))
        self._send_json(200, {"results": documents})

    # -- the page: §6A, streamed, zero JS --------------------------------

    def _page(self, query):
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        raw_name = params.get("name", [""])[0]
        tlds = _split_tlds(",".join(params.get("tlds", ["com"])))
        try:
            _check_tld_count(tlds)
            label, clean_tlds = normalise(raw_name, tlds)
        except HttpError as exc:  # too many TLDs: still a page, not JSON
            return self._page_notice(400, f"Not a TLD we can check: {exc.message}",
                                     raw_name)
        except ValueError as exc:  # §5.4: the page owns this copy
            message = str(exc)
            if message.startswith("no TLDs"):
                return self._page_notice(400, page.ALERT_NO_TLDS, raw_name)
            if message.startswith("invalid TLD"):
                # No §5.4 row for a malformed TLD: keep the engine's detail
                # behind the page's own prefix rather than inventing copy.
                return self._page_notice(400, f"Not a TLD we can check: {message}",
                                         raw_name)
            return self._page_notice(400, page.name_alert(raw_name), raw_name)

        # One token per name from the same bucket as /check: the HTML route is
        # not a way around the limit.
        retry = self.app.limiter.take(self._client_ip(), 1)
        if retry is not None:
            return self._page_limited(label, retry)
        self._stream_result(label, clean_tlds)

    def _page_notice(self, status, alert, name=""):
        self._send_html(status, page.notice_page(alert, name=name))

    def _page_limited(self, label, retry):
        retry = max(1, int(retry))
        self._send_html(429, page.limited_page(label, retry),
                        extra={"Retry-After": str(retry)})

    def _stream_result(self, label, clean_tlds):
        """Send the shell, one row per source as it resolves, then the counts."""
        keys = source_keys(clean_tlds)
        started = time.monotonic()
        seen, verdicts, failure = [], [], None

        self._begin_stream()
        self._chunk(page.head(f"{label} — Brinwold"))
        # The form goes out with the shell: the reader can see where they are
        # before the first registry answers.
        self._chunk(page.form_html(name=label, tlds=",".join(clean_tlds)))
        self._chunk(page.table_open(label, len(keys)))
        try:
            for key, verdict in _rows_in_budget(self.app.stream(label, clean_tlds),
                                                PAGE_BUDGET):
                seen.append(key)
                verdicts.append(verdict)
                self._chunk(page.row_html(key, verdict))
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            raise  # the reader left; _dispatch closes the connection
        except Exception:
            # A bug mid-stream: the rows already sent are real answers, and the
            # rest are honestly unresolved rather than silently missing.
            traceback.print_exc(file=sys.stderr)
            failure = "we could not finish this check"
        for key in keys:
            if key not in seen:
                self._chunk(page.unresolved_row(key, failure or page.TIMEOUT_NOTE))
        self._chunk(page.table_close(verdicts, time.monotonic() - started, len(keys)))
        self._chunk(page.tail())
        self._end_stream()

    # -- helpers -----------------------------------------------------------

    def _validate(self, name, tlds):
        try:
            return normalise(name, tlds)
        except ValueError as exc:
            message = str(exc)
            code = ("invalid_tld" if message.startswith(("invalid TLD", "no TLDs"))
                    else "invalid_name")
            raise HttpError(400, code, message) from None

    def _client_ip(self):
        return self.client_address[0]

    def _charge(self, key, cost):
        retry = self.app.limiter.take(key, cost)
        if retry is not None:
            raise HttpError(
                429, "rate_limited",
                f"this request costs {cost} token(s) and your bucket has too few; "
                f"retry in {retry}s (limit: {self.app.settings.capacity} burst, "
                f"{self.app.settings.refill_per_min}/min refill, per IP)",
                headers={"Retry-After": str(retry)},
            )

    def _run(self, call):
        """Run an engine call, translating engine bugs into our own error."""
        try:
            return call()
        except ValueError as exc:  # normalise() again: still the caller's fault
            raise HttpError(400, "invalid_name", str(exc)) from None

    def _read_json(self):
        raw = self.headers.get("Content-Length")
        if raw is None:
            self.close_connection = True
            raise HttpError(400, "length_required",
                            "a Content-Length header is required for POST",
                            headers={"Connection": "close"})
        try:
            length = int(raw)
        except ValueError:
            self.close_connection = True
            raise HttpError(400, "malformed_body", "Content-Length is not a number",
                            headers={"Connection": "close"}) from None
        if length < 0:
            self.close_connection = True
            raise HttpError(400, "malformed_body", "Content-Length is negative",
                            headers={"Connection": "close"})
        if length > MAX_BODY:
            self.close_connection = True
            raise HttpError(413, "body_too_large",
                            f"request bodies are capped at {MAX_BODY} bytes",
                            headers={"Connection": "close"})
        try:
            data = self.rfile.read(length)
        except (socket.timeout, ConnectionError):
            self.close_connection = True
            raise HttpError(400, "malformed_body", "the body did not arrive in time",
                            headers={"Connection": "close"}) from None
        if len(data) != length:
            self.close_connection = True
            raise HttpError(400, "malformed_body", "the body was truncated",
                            headers={"Connection": "close"})
        self._body_consumed = True
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise HttpError(400, "malformed_body", "the body is not valid JSON") from None

    def _begin_stream(self):
        """Start a chunked HTML response: no length known in advance, by design."""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._streaming = True

    def _chunk(self, text):
        data = text.encode("utf-8")
        if not data:
            return
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def _end_stream(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self._streaming = False

    def _send_html(self, status, text, extra=None):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _wants_html(self):
        """True when a browser is looking at a URL that is not the API.

        Only an explicit ``Accept: text/html`` counts, so ``curl`` and
        ``urllib`` (no Accept, or ``*/*``) still get the JSON error document
        the status-code contract pins. ``/check`` and ``/healthz`` never
        answer HTML: their errors are the API's, whatever the client claims.
        """
        route = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if route in ("/check", "/healthz") or route.startswith("/check/"):
            return False
        accept = (self.headers.get("Accept") or "").lower()
        return "text/html" in accept

    def _method_not_allowed(self, allow):
        raise HttpError(405, "method_not_allowed",
                        f"{self.command} is not allowed here; use {allow}",
                        headers={"Allow": allow})

    def _missing_route(self):
        raise HttpError(404, "not_found",
                        f"no route for {self.command} {self.path}")

    def _require(self, method, allowed, handler):
        if method != allowed:
            self._method_not_allowed(allowed)
        return handler()

    def _static(self, route):
        _, target = _static_target(route)
        if target is None:
            raise HttpError(404, "not_found", "no such file")
        try:
            body = target.read_bytes()
        except OSError:
            raise HttpError(404, "not_found", "no such file") from None
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, payload, headers=None):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def _split_tlds(raw):
    tlds = [part.strip() for part in str(raw or "").split(",")]
    return [tld for tld in tlds if tld]


def _check_tld_count(tlds):
    distinct = {str(tld).lower().lstrip(".") for tld in tlds}
    if len(distinct) > MAX_TLDS:
        raise HttpError(400, "too_many_tlds",
                        f"at most {MAX_TLDS} distinct TLDs per request "
                        f"(got {len(distinct)})")


def _has_name(query):
    """`GET /` is dual-mode: the presence of `name` makes it the result page."""
    return "name" in urllib.parse.parse_qs(query, keep_blank_values=True)


def _rows_in_budget(iterator, budget):
    """Yield the engine's rows as they resolve, and stop when the budget is up.

    The iterator runs in its own thread so a stuck source cannot hold the
    response open past the page budget: the caller closes the table with
    honest unresolved rows instead of a silently missing one.
    """
    box = queue.Queue()
    done = object()

    def produce():
        try:
            for row in iterator:
                box.put(row)
        except BaseException as exc:  # surfaced in the requesting thread
            box.put((None, exc))
        finally:
            box.put(done)

    threading.Thread(target=produce, name="availability-page", daemon=True).start()
    deadline = time.monotonic() + budget
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            item = box.get(timeout=remaining)
        except queue.Empty:
            return
        if item is done:
            return
        key, value = item
        if key is None:
            raise value
        yield key, value


def _static_target(route):
    """``(relative, path)`` for a URL path inside ``static/``, or ``(relative, None)``."""
    if route in ("/", "/index.html"):
        relative = "index.html"
    elif route.startswith("/static/"):
        relative = route[len("/static/"):]
    else:
        relative = route.lstrip("/")
    return relative, _safe_static_path(relative)


def _safe_static_path(relative):
    """Resolve inside ``static/`` or return None: no traversal, no symlinks out."""
    if not relative or "\x00" in relative:
        return None
    root = STATIC_DIR.resolve()
    try:
        target = (root / relative).resolve()
    except (OSError, ValueError):
        return None
    if target != root and root not in target.parents:
        return None
    return target if target.is_file() else None


# ---------------------------------------------------------------------------
# Wiring


def make_handler(app):
    """A handler class bound to one App (http.server wants a class, not an instance)."""
    return type("BoundHandler", (Handler,), {"app": app})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, app):
        self.app = app
        super().__init__(address, make_handler(app))

    def handle_error(self, request, client_address):
        """A client that hangs up mid-response is not an incident."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, socket.timeout)):
            return
        super().handle_error(request, client_address)


def make_server(app, host=None, port=None):
    settings = app.settings
    return Server((host or settings.host, settings.port if port is None else port), app)
