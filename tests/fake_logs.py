from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sre_agent.infra import LogRead
from sre_agent.report import HOST_EVENTS, LogEvent, LogEventKind

EVERY_EVENT = HOST_EVENTS | {"app_error"}


@dataclass
class FakeLogSource:
    """A log platform with these events per service. error is raised instead, as when the operator may not read the log."""

    events: dict[str, list[LogEvent]]
    covers: frozenset[LogEventKind] = HOST_EVENTS
    complete_since: datetime | Literal["start"] | None = "start"  # complete for whatever is asked
    error: Exception | None = None
    specialist: str = "infra"
    services: dict[str, str] = field(init=False)

    def __post_init__(self):
        self.services = {name: name for name in self.events}

    def log_events(self, service: str, start: datetime, end: datetime) -> LogRead:
        if self.error:
            raise self.error
        since = start if self.complete_since == "start" else self.complete_since
        return LogRead([e for e in self.events[service] if start <= e.at <= end], since, raw={"fake": service})


def log_of(source) -> FakeLogSource:
    """The log that explains how each service of this state source last ended: a clean exit was asked for, and any other
    came with an error of the application, or with the kernel's line when it was out of memory."""
    events: dict[str, list[LogEvent]] = {}
    for service in source.services:
        s = source.status(service)
        kind = "out_of_memory" if s.oom_killed else "stop_requested" if s.exit_code == 0 else "app_error"
        events[service] = [LogEvent(kind=kind, at=datetime.fromisoformat(s.ended_at) - timedelta(seconds=1))] if s.ended_at else []
    return FakeLogSource(events, covers=EVERY_EVENT)
