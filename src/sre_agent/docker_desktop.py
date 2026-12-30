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
from sre_agent.journald import (
    Container,
    docker_events,
    exit_time,
    fields,
    identify,
    kernel_events,
    not_clear,
)
from sre_agent.masking import excerpt, mask
from sre_agent.report import HOST_EVENTS, LogEvent, LogEventKind

MAX_FILE_BYTES = 16_000_000  # Docker Desktop starts a new file at about 1 MB and keeps nine old ones
OLD_FILES = 9
_REQUEST = re.compile(r">> (\S+) (\S+)")
_ACTION = re.compile(r"(?:/v[\d.]+)?/containers/([^/]+)/(stop|restart|kill)")
_SHORT_ID = re.compile(r"[0-9a-f]{4,64}")
_JUST_AFTER = timedelta(milliseconds=1)
_CLOCK_STEP = timedelta(seconds=10)  # more than the VM's clock steps back at once; 7 seconds was the most seen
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
        start = max(start, container.created)  # requests by name before that went to an earlier container of this name
        # by line: a file renamed while this reads is read twice. The key's place in the log orders it, as the clock steps back
        found: dict[str, tuple[tuple[int, int], list[LogEvent]]] = {}
        exits: list[tuple[tuple[int, int], datetime]] = []
        unsure = False
        unclear: list[LogEvent] = []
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
            for i, line in enumerate(lines):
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
                if component == "dockerd" and (ended_at := exit_time(message, container)):
                    exits.append(((-number, i), ended_at))
                if start - _CLOCK_STEP <= at <= end + _CLOCK_STEP and (events := _events(component, message, container, at)) is not None:
                    found[line] = (-number, i), events
                    unsure = unsure or not events and component == "apiproxy"
                    if not events and component == "kmsg":
                        unclear += not_clear(at)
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
        if newest_request is None or newest_request < end - _LAG or unsure:
            since = None
        # only now: a line dated outside the time asked for can belong inside it
        inside = {line: (place, kept) for line, (place, events) in found.items()
                  if (kept := [e for event in events if start <= (e := _in_line_order(event, place, exits)).at <= end]) or not events}
        return LogRead(_without_repeats([e for _, kept in inside.values() for e in kept]), max(since, container.created) if since else None,
                       [mask(line) for line, _ in sorted(inside.items(), key=lambda item: item[1][0])], unclear)


def _in_line_order(event: LogEvent, place: tuple[int, int], exits: list[tuple[tuple[int, int], datetime]]) -> LogEvent:
    """The event on the side of each exit where its line is. The VM's clock steps back by a second or two about twice a
    minute, so a stop request can carry a later time than the exit it caused. Only the time is corrected, never beyond the exit."""
    following = [ended_at for exit_place, ended_at in exits if exit_place >= place]
    previous = [ended_at for exit_place, ended_at in exits if exit_place < place]
    at = min([event.at, *following])
    return event.model_copy(update={"at": max([at, *(ended_at + _JUST_AFTER for ended_at in previous)])})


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
    if not action:
        return None
    if not _names(urllib.parse.unquote(action[1]), container):
        return [] if _maybe_names(message, container) else None
    signal = urllib.parse.parse_qs(query).get("signal", [""])[0].upper().removeprefix("SIG")
    kind: LogEventKind
    if signal in ("KILL", "9") or (action[2] == "kill" and not signal):
        kind = "kill_requested"
    elif action[2] != "kill" or signal in ("TERM", "15", "INT", "2", "QUIT", "3"):  # a restart stops the container the same way first
        kind = "stop_requested"
    else:  # HUP, USR1: a message to the application, which may still have ended it; the caller then rules nothing out
        return []
    return [LogEvent(kind=kind, at=at, detail=excerpt(message.removeprefix(">> ")))]


def _names(typed: str, container: Container) -> bool:
    """A request holds what the caller typed: the name, the id or the start of the id.

    Fewer than 4 characters of an id are not taken for it, as a container named "db" would then match some ids."""
    return typed == container.name or bool(_SHORT_ID.fullmatch(typed) and container.id.startswith(typed))


def _maybe_names(message: str, container: Container) -> bool:
    """A request to end a container known by 1 to 3 characters that this one's id starts with: it may or may not be this one."""
    request = _REQUEST.fullmatch(message)
    action = _ACTION.fullmatch(request[2].partition("?")[0]) if request and request[1] == "POST" else None
    return bool(action and len(action[1]) < 4 and container.id.startswith(action[1]))


def _without_repeats(events: list[LogEvent]) -> list[LogEvent]:
    """Oldest first. Docker's "using the force" line tells of the stop request too; the request's own line is the better one."""
    stops = [e.at for e in events if e.kind == "stop_requested" and e.detail.startswith("POST ")]
    return sorted((e for e in events if e.kind != "stop_requested" or e.at in stops
                   or not any(abs(e.at - at) <= _SAME_STOP for at in stops)), key=lambda e: e.at)
