"""Docker Desktop's host log as a source of log events: the log of its Linux VM, which holds the API requests, Docker's own
lines and the kernel's. Its names stay in this file (ADR-0008); Docker's and the kernel's lines are read as in journald.py.

An API line is a request, not its outcome: a stop or kill request also shows when the container had already ended."""

import re
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from sre_agent.infra import SOURCE_TIMEOUT_S, LogRead
from sre_agent.journald import Container, docker_events, fields, identify, kernel_events
from sre_agent.masking import excerpt, mask
from sre_agent.report import HOST_EVENTS, LogEvent, LogEventKind

MAX_FILE_BYTES = 16_000_000  # Docker Desktop starts a new file at about 1 MB and keeps nine old ones
OLD_FILES = 9
_REQUEST = re.compile(r">> (\S+) (\S+)")
_ACTION = re.compile(r"(?:/v[\d.]+)?/containers/([^/]+)/(stop|restart|kill)")
_SHORT_ID = re.compile(r"[0-9a-f]{4,64}")
_LAG = timedelta(minutes=1)  # how far the newest line may be behind the time asked for
_SAME_STOP = timedelta(seconds=5)  # between a stop request and the moment Docker's "using the force" line counts from


@dataclass
class DockerDesktopSource:
    """services maps a configured service name to its container name. log is `<local app data>/Docker/log/vm/init.log`.
    inspect finds the container's id, as DockerSource does."""

    log: Path
    services: dict[str, str]
    inspect: Callable[[str], Any]
    covers: frozenset[LogEventKind] = HOST_EVENTS
    specialist: Literal["infra"] = "infra"

    def log_events(self, service: str, start: datetime, end: datetime) -> LogRead:
        container = identify(self.inspect, self.services[service])
        deadline = time.monotonic() + SOURCE_TIMEOUT_S
        found: dict[str, tuple[datetime, list[LogEvent]]] = {}  # by line: a file renamed while this reads is read twice
        since: datetime | None = None  # back to here the lines read so far have no gap
        unbroken = True
        newest_request: datetime | None = None
        for number in range(-1, OLD_FILES):  # init.log is the newest, then .0, .1 and so on
            path = self.log if number < 0 else self.log.with_name(f"{self.log.name}.{number}")
            try:
                lines = _read(path)
            except FileNotFoundError:
                if number < 0:
                    raise
                break
            first: datetime | None = None
            resumed: datetime | None = None  # the first line after the last break in this file
            broken = False
            for line in lines:
                if time.monotonic() > deadline:
                    raise ValueError(f"reading {self.log.name} timed out after {SOURCE_TIMEOUT_S}s")
                if line.startswith("--------"):  # written when the VM starts; the end of the run before it can be lost
                    broken, resumed = True, None
                    continue
                said = fields(line)
                try:
                    at = datetime.fromisoformat(said["time"])
                except (KeyError, ValueError):  # a line cut off, or not a log line
                    continue
                message, component = said.get("msg", ""), said.get("component")
                first = first or at
                if component == "dockerd" and fields(message).get("msg") == "Starting up":
                    broken, resumed = True, at  # Docker restarted, and stopped its containers without a request
                resumed = resumed or at
                if component == "apiproxy" and message.startswith(">> "):
                    newest_request = max(newest_request or at, at)
                if start <= at <= end and (events := _events(component, message, container, at)) is not None:
                    found[line] = at, events
            if first is None:
                if number < 0:
                    raise ValueError(f"{self.log.name} holds no line in the format of Docker Desktop's log")
                break
            if unbroken:
                since = resumed or since
            unbroken = unbroken and not broken
            if first <= start:
                break
        # inspect is itself a request, so a log that is still written, and still shows requests, has one from just now
        if newest_request is None or newest_request < end - _LAG:
            since = None
        events = _without_repeats([e for _, line_events in found.values() for e in line_events if start <= e.at <= end])
        return LogRead(events, max(since, container.created) if since else None,
                       [mask(line) for line, _ in sorted(found.items(), key=lambda item: item[1][0])])


def _read(path: Path) -> list[str]:
    with path.open("rb") as f:  # at once: Docker Desktop cannot rename the file while it is open here
        content = f.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is larger than {MAX_FILE_BYTES} bytes")
    return content.decode("utf-8", errors="replace").split("\n")


def _events(component: str | None, message: str, container: Container, at: datetime) -> list[LogEvent] | None:
    """What one line says happened to this container; None when it is not about it."""
    match component:
        case "dockerd":
            return docker_events(message, container, at)
        case "kmsg":
            return kernel_events(message, container, at)
        case "apiproxy":
            return _request(message, container, at)
    return None


def _request(message: str, container: Container, at: datetime) -> list[LogEvent] | None:
    request = _REQUEST.fullmatch(message)
    if not request or request[1] != "POST":
        return None
    path, _, query = request[2].partition("?")
    action = _ACTION.fullmatch(path)
    if not action or not _names(urllib.parse.unquote(action[1]), container):
        return None
    signal = urllib.parse.parse_qs(query).get("signal", [""])[0].upper().removeprefix("SIG")
    kind: LogEventKind
    if signal in ("KILL", "9") or (action[2] == "kill" and not signal):
        kind = "kill_requested"
    elif action[2] != "kill" or signal in ("TERM", "15"):  # a restart stops the container the same way first
        kind = "stop_requested"
    else:  # HUP, USR1: a message to the application, not a request to end
        return []
    return [LogEvent(kind=kind, at=at, detail=excerpt(message.removeprefix(">> ")))]


def _names(typed: str, container: Container) -> bool:
    """A request holds what the caller typed: the name, the id or the start of the id.

    shortcut: fewer than 4 characters of an id are not recognised, as a container named "db" would then match some ids."""
    return typed == container.name or bool(_SHORT_ID.fullmatch(typed) and container.id.startswith(typed))


def _without_repeats(events: list[LogEvent]) -> list[LogEvent]:
    """Oldest first. Docker's "using the force" line tells of the stop request too; the request's own line is the better one."""
    stops = [e.at for e in events if e.kind == "stop_requested" and e.detail.startswith("POST ")]
    return sorted((e for e in events if e.kind != "stop_requested" or e.at in stops
                   or not any(abs(e.at - at) <= _SAME_STOP for at in stops)), key=lambda e: e.at)
