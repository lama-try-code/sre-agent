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
STILL_ARRIVING = timedelta(minutes=1)  # a line was seen to take 13 seconds from the application to Loki
ONE_ERROR = timedelta(seconds=1)  # error lines closer than this are one error: a crash logs itself and then its traceback

_LABEL_VALUE = re.compile(r"[A-Za-z0-9][\w./-]*", re.ASCII)
# Each form of error below has one of these words, so Loki sends the few lines that can matter.
_MAYBE_ERROR = r"""|~ `(?i)err|crit|fatal|ftl|fail|severe|panic|emerg|alert|eror|traceback|exception|unhandled|level[a-z_]*\W{1,6}([0-3]|50|60)\b|(^|\W)[EF]\d{4} `"""
_ERROR_LEVELS = {"error", "err", "eror", "critical", "crit", "fatal", "ftl", "severe", "panic", "emergency", "emerg", "alert", "fail"}
_OTHER_LEVELS = {"trace", "trc", "debug", "dbg", "info", "inf", "information", "log", "notice", "warn", "warning", "wrn"}
_LEVEL_KEYS = ("level", "severity", "levelname", "lvl", "log.level", "loglevel", "log_level", "severity_text", "severitytext", "l", "@l")
_TEXT_KEYS = ("msg", "message", "body", "text", "log", "short_message", "@mt", "@m")
_KEYS = "|".join(map(re.escape, _LEVEL_KEYS))
_JSON_LEVEL = re.compile(rf'"(?:{_KEYS})"\s*:\s*"?(\w+)', re.IGNORECASE)  # of JSON that was cut off
_FIELD = re.compile(r'(?:^|\s)(?:level|lvl|severity|levelname|log_?level|at)=(\w+)', re.IGNORECASE)
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*+(?:"|\\?$)')
_COLOUR = re.compile(r"\x1b\[[\d;]*m")
_CRI = re.compile(r"\S{10,40} std(?:out|err) [FP] ")  # what a container runtime puts before each line
_CRASH = re.compile(r"Traceback \(most recent call last\)|panic: |fatal error: |Exception in thread |Unhandled ")
_LEVELS = "|".join(sorted(_ERROR_LEVELS | _OTHER_LEVELS, key=len, reverse=True))
# A level joined to a name: `channel.ERROR:`, `[time: ERROR/process]`, `name-ERROR-text`, `ERROR:name:text`.
_JOINED = re.compile(rf"(?:[\w.-]*\.)?({_LEVELS.upper()})(?::.*|/[\w-]+\])|[\w.:]+-({_LEVELS.upper()})-.*")
_CLIENT = re.compile(r'"|=|^(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)$')  # from here a line can repeat what a client sent
_NO_WORD = re.compile(r"[^A-Za-z]*|.*[\d./:\[\]].*|[A-Z][a-z]{2}|UTC|[A-Z],")  # a time, a number, a bracketed part, a dotted name, a month
_KLOG = re.compile(r"([EFIW])\d{4} \d\d:\d\d")
_ACCESS = re.compile(r"^(?:\S+ )?[\da-fA-F]*[.:][\da-fA-F.:]+ - .{0,200}?\[\d")  # a client's address, then what the client sent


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
        unclear: list[LogEvent] = []
        raw = []
        last: datetime | None = None
        for at, line in lines:
            if not start <= at <= end or (is_error := _error(line)) is False:
                continue
            raw.append({"at": at.isoformat(), "line": mask(line)})
            if is_error is None:
                unclear.append(LogEvent(kind="app_error", at=at))
                continue
            if last is None or at - last > ONE_ERROR:
                events.append(LogEvent(kind="app_error", at=at, detail=excerpt(_said(line))))
            last = at
        arrived = datetime.now(UTC) - STILL_ARRIVING
        return LogRead(events, self._complete_since(stream, lines, start, end), raw, unclear, arrived if arrived < end else None)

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


def _error(line: str, depth: int = 0) -> bool | None:
    """Whether the line reports an error of the application, by the level the logger itself gave it. None when it shows no such
    level: the line was asked for because it has a word like "error" in it, which can be the application's or a client's."""
    line = _CRI.sub("", _COLOUR.sub("", line).lstrip(), count=1)
    if line.startswith("{"):
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):  # cut off, or not JSON after all
            return _is_error(m[1]) if (m := _JSON_LEVEL.search(line)) else None
        if (own := _is_error(_json_level(entry))) is not None:
            return own
        text = _message(entry)
        return _error(text, depth + 1) if text and depth < 3 else None
    if _CRASH.match(line):
        return True
    if _ACCESS.match(line):
        return None
    if start := re.match(r"[\w.@-]{1,60}=", line):  # logfmt quotes what a client sent
        line = _QUOTED.sub('""', line)
        if m := _FIELD.search(line):
            return _is_error(m[1])
        line = line[start.end():].removeprefix('""')
    if m := _KLOG.match(line):
        return m[1] in "EF"
    return _first_level(line[:400].split()[:16])


def _first_level(words: list[str]) -> bool | None:
    """The level before the message: only times, names and one plain word may stand before it. Later words can be a client's."""
    plain = 0
    for i, word in enumerate(words):
        core = word.strip("[](){}<>|:,-")
        # in small letters it can be any word, unless it stands in brackets, or first and with a colon
        marked = word[0] == "[" and word[-1] == "]" or word[-1] == ":" and re.fullmatch(r"[\W\dTZ]*", "".join(words[:i]))
        if core.isalpha() and (core.isupper() or marked) and (own := _is_error(core)) is not None:
            return own
        if m := _JOINED.fullmatch(word):
            return _is_error(m[1] or m[2])
        if _CLIENT.search(word):
            return None
        plain += not _NO_WORD.fullmatch(word)
        if plain > 1:
            return None
    return None


def _is_error(level: Any) -> bool | None:
    word = str(level).lower()
    if word in _ERROR_LEVELS or word in _OTHER_LEVELS:
        return word in _ERROR_LEVELS
    if word.isdecimal() and len(word) < 6:  # syslog counts down from 7, Pino and Bunyan up from 10
        return int(word) <= 3 if int(word) < 8 else int(word) >= 50
    return None


def _json_level(entry: dict[str, Any]) -> Any:
    entry = {k.lower(): v for k, v in entry.items()}
    for outer in ("log", "record"):  # ECS and Loguru nest it
        if isinstance(entry.get(outer), dict):
            entry |= {f"log.{k}": v for k, v in entry[outer].items()}
    level = next((v for k, v in entry.items() if v is not None and k in _LEVEL_KEYS), "info" if "@mt" in entry or "@m" in entry else "")  # Serilog leaves that one out
    return level.get("name") if isinstance(level, dict) else level


def _message(entry: dict[str, Any]) -> str:
    entry = {k.lower(): v for k, v in entry.items()}
    return next((v for k in _TEXT_KEYS if isinstance(v := entry.get(k), str) and v), "")


def _said(line: str) -> str:
    """What an error line says, for people."""
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return line
    return isinstance(entry, dict) and _message(entry) or line
