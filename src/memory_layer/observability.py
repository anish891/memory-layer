"""Logs, request ids and metrics.

- Logging: one handler on the root logger, text or JSON lines (MEMORY_LAYER_LOG_FORMAT),
  at MEMORY_LAYER_LOG_LEVEL, each line carrying the request's id.
- Request ids: each request gets one (or keeps the caller's X-Request-ID, if it looks
  like an id), returned in the X-Request-ID response header and put on every log line
  written while the request runs, so a 500 a client reports can be found in the logs.
- Access log: one line per request with the route as declared
  (/scopes/{user_id}/forget), never the path as sent, which carries user ids; logs
  outlive a forget. The image turns uvicorn's own access log off for this reason.
- Metrics: counters kept in this process, served in Prometheus' text format at
  GET /metrics (admin keys): requests by route and status, their durations, LLM calls
  by outcome and their durations, facts not written. With several processes, each
  counts its own; scrape them all.
"""

import json
import logging
import re
import sys
import threading
import time
import uuid
from collections import defaultdict
from contextvars import ContextVar
from typing import Any, Literal

from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

_ACCESS = logging.getLogger("memory_layer.access")
_ERRORS = logging.getLogger("memory_layer.errors")
_HANDLER_NAME = "memory_layer"
# A caller's request id is kept only if it looks like one: no spaces or control
# characters that could forge log lines, and short.
_GIVEN_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


# --- Logging ------------------------------------------------------------------------------


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get() or "-"
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        for key in ("method", "route", "status", "duration_ms"):
            if hasattr(record, key):
                line[key] = getattr(record, key)
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False)


def configure_logging(level: str = "INFO", fmt: Literal["text", "json"] = "text") -> None:
    """Send every logger's records (memory_layer's and the libraries') to stderr, once,
    however many apps are created in the process."""
    root = logging.getLogger()
    for handler in [h for h in root.handlers if h.get_name() == _HANDLER_NAME]:
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.addFilter(_RequestIdFilter())
    if fmt == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s")
        )
    root.addHandler(handler)
    root.setLevel(level.upper())
    # Their per-request lines would repeat ours, with the raw path.
    logging.getLogger("httpx").setLevel(max(logging.WARNING, root.level))


def user_ref(user_id: str | None) -> str:
    """A user id as logs may name it: a short hash, never the id itself (logs outlive a
    forget)."""
    import hashlib

    if not user_id:
        return "-"
    return "u:" + hashlib.sha256(user_id.encode()).hexdigest()[:12]


# --- Metrics ------------------------------------------------------------------------------


class Metrics:
    """Counters and sums, per process, with Prometheus' text exposition."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._help: dict[str, tuple[str, str]] = {}

    def _add(self, name: str, kind: str, help_: str, value: float, labels: dict[str, str]):
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._help.setdefault(name, (kind, help_))
            self._counters[key] += value

    def request(self, method: str, route: str, status: int, seconds: float) -> None:
        labels = {"method": method, "route": route, "status": str(status)}
        self._add("memory_layer_http_requests_total", "counter", "HTTP requests", 1, labels)
        timing = {"method": method, "route": route}
        help_ = "Time spent answering HTTP requests"
        self._add("memory_layer_http_request_seconds_sum", "counter", help_, seconds, timing)
        self._add("memory_layer_http_request_seconds_count", "counter", help_, 1, timing)

    def llm_call(self, outcome: str, seconds: float) -> None:
        help_ = "LLM calls by outcome (ok, error, budget)"
        self._add("memory_layer_llm_calls_total", "counter", help_, 1, {"outcome": outcome})
        help_ = "Time spent in LLM calls"
        self._add("memory_layer_llm_call_seconds_sum", "counter", help_, seconds, {})
        self._add("memory_layer_llm_call_seconds_count", "counter", help_, 1, {})

    def facts_failed(self, count: int) -> None:
        if count:
            help_ = "Facts extracted but not written (LLM or storage failures)"
            self._add("memory_layer_facts_failed_total", "counter", help_, count, {})

    def render(self, gauges: dict[str, tuple[str, float]] | None = None) -> str:
        lines: list[str] = []
        with self._lock:
            items = sorted(self._counters.items())
            helps = dict(self._help)
        done: set[str] = set()
        for (name, labels), value in items:
            family = name.removesuffix("_sum").removesuffix("_count")
            if family not in done:
                kind, help_ = helps[name]
                lines += [f"# HELP {family} {help_}", f"# TYPE {family} {_type(name, kind)}"]
                done.add(family)
            lines.append(f"{name}{_labels(labels)} {_number(value)}")
        for name, (help_, value) in (gauges or {}).items():
            lines += [f"# HELP {name} {help_}", f"# TYPE {name} gauge", f"{name} {_number(value)}"]
        return "\n".join(lines) + "\n"


def _type(name: str, kind: str) -> str:
    return "summary" if name.endswith(("_sum", "_count")) else kind


def _labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    escaped = (
        f'{key}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
        for key, value in labels
    )
    return "{" + ",".join(escaped) + "}"


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.6f}"


metrics = Metrics()


# --- The middleware -----------------------------------------------------------------------


class RequestContext:
    """Gives each request an id, logs one access line per request with its route
    template, and counts it. Outermost of memory_layer's middleware, so its id is on every
    other log line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = given if _GIVEN_ID.fullmatch(given) else uuid.uuid4().hex
        token = request_id.set(rid)
        started = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", rid.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            _ERRORS.exception("unhandled error on %s %s", scope["method"], _route(scope))
            raise
        finally:
            seconds = time.perf_counter() - started
            route = _route(scope)
            metrics.request(scope["method"], route, status, seconds)
            if route not in _QUIET:
                _ACCESS.info(
                    "%s %s %d %.0fms",
                    scope["method"],
                    route,
                    status,
                    seconds * 1000,
                    extra={
                        "method": scope["method"],
                        "route": route,
                        "status": status,
                        "duration_ms": round(seconds * 1000),
                    },
                )
            request_id.reset(token)


# Probes every few seconds: counted, not logged.
_QUIET = {"/health", "/health/ready", "/metrics"}


def _route(scope: Scope) -> str:
    """The route as declared ({user_id} stays a placeholder), or "unmatched"."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    if not path:
        return "unmatched"
    return re.sub(r"\{(\w+):\w+\}", r"{\1}", path)  # {user_id:path} -> {user_id}
