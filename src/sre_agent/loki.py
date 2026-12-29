"""Loki as a source of application errors. LogQL and label names stay in this file (ADR-0008)."""

import http.client
import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sre_agent.infra import SOURCE_TIMEOUT_S, LogRead
from sre_agent.masking import excerpt, mask
from sre_agent.report import LogEvent, LogEventKind

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_LINES = 1000  # the newest; Loki itself refuses more than 5000 by default
MAX_RESPONSE_BYTES = 32_000_000
REACH = timedelta(hours=24)  # how far before the start a line is looked for that proves the log reaches back that far
STILL_ARRIVING = timedelta(minutes=1)
ONE_ERROR = timedelta(seconds=1)  # error lines closer than this are one error: a crash logs itself and then its traceback

_LABEL_VALUE = re.compile(r"[A-Za-z0-9][\w./-]*", re.ASCII)
# Each form of error below has one of these words, so Loki sends the few lines that can matter.
_MAYBE_ERROR = "|~ `(?i)err|crit|fatal|severe|panic|emerg|alert|traceback|exception|unhandled`"
_ERROR_LEVELS = {"error", "err", "critical", "crit", "fatal", "severe", "panic", "emergency", "emerg", "alert"}
_OTHER_LEVELS = {"trace", "debug", "info", "notice", "warn", "warning"}
_LEVEL = re.compile(r'(?<![?&=/])\b(?:level|lvl|severity)"?\s*[=:]\s*"?(\w+)', re.IGNORECASE)  # key=value, or JSON that was cut off
# Not inside a path, a query or a count.
_LEVEL_WORD = re.compile(r".{0,100}?(?<![\w/.?&=+%-])(TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|CRITICAL|FATAL|SEVERE|PANIC)(?![\w/=-])")
_REQUEST = re.compile(r'"(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS) ')  # from here an access log repeats what a client sent
_CRASH = re.compile(r"Traceback \(most recent call last\)|panic: |fatal error: |Exception in thread |Unhandled ")


def _loki_fetch(base_url: str) -> Callable[[dict[str, Any]], Any]:
    def fetch(params: dict[str, Any]) -> Any:
        url = f"{base_url}/loki/api/v1/query_range?" + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(url, timeout=SOURCE_TIMEOUT_S) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
        except http.client.HTTPException as e:  # e.g. a truncated body; not an OSError
            raise ValueError(f"Loki response could not be read: {e!r}") from e
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError(f"Loki response is larger than {MAX_RESPONSE_BYTES} bytes")
        return json.loads(body)

    return fetch


@dataclass
class LokiSource:
    """services maps a configured service name to the value of its `service` label in Loki.

    An error is recognised by what the line itself says: the detected_level label calls lines of a traceback "info" and
    "unknown", and ordinary code in it "error".
    shortcut: levels in words (JSON, key=value or in capitals) and the usual first lines of a crash; an application that
    writes its levels as numbers needs them added here.
    A service that is down and a log collector that is down are both silent; only another service's lines tell them apart."""

    base_url: str
    services: dict[str, str]
    fetch: Callable[[dict[str, Any]], Any] | None = None
    covers: frozenset[LogEventKind] = frozenset({"app_error"})
    specialist: Literal["infra"] = "infra"

    def __post_init__(self):
        for value in self.services.values():  # it becomes part of a query
            if not _LABEL_VALUE.fullmatch(value):
                raise ValueError(f"Loki: {value!r} is not a valid value of the service label")

    def log_events(self, service: str, start: datetime, end: datetime) -> LogRead:
        stream = f'{{service="{self.services[service]}"}}'
        lines = self._lines(f"{stream} {_MAYBE_ERROR}", start, end, MAX_LINES)
        events: list[LogEvent] = []
        raw = []
        last: datetime | None = None
        for at, line in lines:
            if not start <= at <= end or (said := _error(line)) is None:
                continue
            if last is None or at - last > ONE_ERROR:
                events.append(LogEvent(kind="app_error", at=at, detail=excerpt(said)))
            last = at
            raw.append({"at": at.isoformat(), "line": mask(line)})
        return LogRead(events, self._complete_since(stream, lines, start, end), raw)

    def _complete_since(self, stream: str, errors: list[tuple[datetime, str]], start: datetime, end: datetime) -> datetime | None:
        """None when Loki has no line of the service at all: a wrong label value looks the same as a service without errors.
        Also when no service's line arrived just before the end: the log collector may be down. Quiet services look the same."""
        if not self._lines('{service=~".+"}', end - STILL_ARRIVING, end, 1):
            return None
        if self._lines(stream, start - REACH, start, 1):
            since = start
        elif first := self._lines(stream, start, end, 1, "forward"):
            since = first[0][0]
        else:
            return None
        return max(since, errors[0][0]) if len(errors) >= MAX_LINES else since

    def _lines(self, query: str, start: datetime, end: datetime, limit: int,
               direction: Literal["forward", "backward"] = "backward") -> list[tuple[datetime, str]]:
        """Oldest first, whatever direction decides which ones are left out."""
        payload = (self.fetch or _loki_fetch(self.base_url))({
            "query": query, "start": _nanoseconds(start), "end": _nanoseconds(end) + 1000,  # Loki leaves out the end itself
            "limit": limit, "direction": direction})
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ValueError(f"Loki query failed: {excerpt(str(payload))}")
        streams = payload["data"]["result"]
        if len(jobs := {s["stream"].get("job") for s in streams}) > 1:
            raise ValueError(f"Loki query is ambiguous: different jobs match {query}: {sorted(map(str, jobs))}")
        values = sorted((int(v[0]), v[1]) for s in streams for v in s["values"])  # one stream per detected level
        return [(EPOCH + timedelta(microseconds=ns // 1000), line) for ns, line in values]


def _nanoseconds(at: datetime) -> int:
    return (at - EPOCH) // timedelta(microseconds=1) * 1000


def _error(line: str) -> str | None:
    """What an error line says, for people; None when the line does not report an error."""
    try:
        entry = json.loads(line) if line.startswith("{") else None
    except (ValueError, RecursionError):  # cut off, or not JSON after all
        entry = None
    if isinstance(entry, dict):
        entry = {k.lower(): v for k, v in entry.items()}
        if level := next((entry[k] for k in ("level", "severity", "levelname", "lvl") if k in entry), None):
            is_error = str(level).lower() in _ERROR_LEVELS
            return str(entry.get("msg") or entry.get("message") or line) if is_error else None
    own = _REQUEST.split(line, maxsplit=1)[0]
    found = (None if entry else _LEVEL.search(own), _LEVEL_WORD.match(own))
    if levels := [m for m in found if m and m[1].lower() in _ERROR_LEVELS | _OTHER_LEVELS]:
        return line if min(levels, key=lambda m: m.start(1))[1].lower() in _ERROR_LEVELS else None  # the first one is the line's own
    return line if _CRASH.match(line) else None
