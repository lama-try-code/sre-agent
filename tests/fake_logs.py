from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sre_agent.infra import LogRead
from sre_agent.report import HOST_EVENTS, LogEvent, LogEventKind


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
