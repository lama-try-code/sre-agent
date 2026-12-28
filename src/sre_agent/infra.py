"""Infra Specialist tools (ADR-0004): typed and read-only, over whichever platforms are configured (ADR-0008).

Each tool returns a Reading: compact data, a baseline from before the Alert, and the raw responses.
Deciding what a state means happens here and in onset.py, not in the prompt and not in a source."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from langchain_core.tools import StructuredTool
from pydantic import create_model

from sre_agent.onset import (
    ONSET_SLACK,
    History,
    OnsetLimits,
    baseline_at,
    date_event,
    find_onset,
)
from sre_agent.report import LogEvent, LogEventKind, Onset

SOURCE_TIMEOUT_S = 10
# Every state a tool below can report as wrong. A Hypothesis about anything else cannot be supported by these tools.
SYMPTOMS = ("stopped", "crashed", "oom_killed", "restarted", "unhealthy", "paused", "created", "dead", "removing")


@dataclass(frozen=True)
class ServiceState:
    """What a platform that runs services says about one of them now."""

    state: str  # running, restarting, or one of SYMPTOMS
    exit_code: int | None  # of the last exit; None when the platform no longer says
    oom_killed: bool
    health: str | None  # "unhealthy" counts as a symptom; None when it has no health check
    restart_count: int  # by the platform itself; how far back it counts differs per platform
    ended_at: str | None  # ISO 8601, when it last exited; None when it never did
    raw: Any


@runtime_checkable
class StateSource(Protocol):
    services: dict[str, str]

    def status(self, service: str) -> ServiceState: ...


@runtime_checkable
class HistorySource(Protocol):
    services: dict[str, str]

    def history(self, service: str, start: datetime, end: datetime) -> tuple[History, dict[str, Any]]:
        """Recorded samples and the raw responses; ValueError or OSError when they cannot be read."""


@dataclass(frozen=True)
class LogRead:
    events: list[LogEvent]  # oldest first; only this service's, only inside the time asked for
    # nothing is missing from here on, so an event that is not there did not happen; None when the source cannot tell
    complete_since: datetime | None
    raw: Any  # the matching lines, masked


@runtime_checkable
class LogSource(Protocol):
    """Several can cover one service: the host's log and the application's."""

    services: dict[str, str]
    covers: frozenset[LogEventKind]  # what this log would show if it happened; it says nothing about other kinds

    def log_events(self, service: str, start: datetime, end: datetime) -> LogRead:
        """PermissionError when the operator does not allow reading; ValueError or another OSError when it cannot be read."""


@dataclass(frozen=True)
class Reading:
    data: dict[str, Any]
    baseline: dict[str, Any] | None
    raw: dict[str, Any]
    observed_at: datetime  # the instant data describes; a metric window ends here
    baseline_at: datetime | None  # the same for baseline
    symptoms: dict[str, Onset] = field(default_factory=dict)  # each thing data shows to be wrong, and when it began
    began_at: datetime | None = None  # when the failure behind the symptoms began, as far as the history shows


def onset_limits(config: dict[str, Any], services: set[str]) -> dict[str, OnsetLimits]:
    """The [onset] section: numbers for every service, and a table per service that needs others."""
    common = {k: v for k, v in config.items() if not isinstance(v, dict)}
    own = {k: v for k, v in config.items() if isinstance(v, dict)}
    if unknown := own.keys() - services:
        raise ValueError(f"onset: {sorted(unknown)} not among the configured services {sorted(services)}")
    try:
        return {s: OnsetLimits(**common | own.get(s, {})) for s in services}
    except TypeError as e:  # a misspelled name must not be ignored
        raise ValueError(f"onset: {e}") from e


def build_infra_tools(adapters: dict[str, Any], alert_start: datetime, last_alert_start: datetime | None = None,
                      onset: dict[str, Any] | None = None) -> list[StructuredTool]:
    """Register a tool only when a source can answer it; service is an enum of configured services.
    With several Alerts, a cause may lie between the first and the last one's start."""
    states = {name: a for a in adapters.values() if isinstance(a, StateSource) for name in a.services}
    histories = {name: a for a in adapters.values() if isinstance(a, HistorySource) for name in a.services}
    limits = onset_limits(onset or {}, states.keys() | histories.keys())
    latest_onset = (last_alert_start or alert_start) + ONSET_SLACK
    tools = []

    def args_for(services: dict[str, Any]):
        return create_model("ServiceArgs", service=(Literal[tuple(services)], ...))

    def read_history(service: str, now: datetime) -> tuple[History, dict[str, Any]]:
        # one gap more than the lookback, or an old loop could seem to begin inside it
        start = alert_start - limits[service].lookback - limits[service].gap
        return histories[service].history(service, start, min(now, latest_onset))

    if states:

        def service_status(service: str) -> Reading:
            now = datetime.now(UTC)
            s = states[service].status(service)
            data = {
                "state": s.state,
                "exit_code": s.exit_code,
                "signal": s.exit_code - 128 if s.exit_code and s.exit_code > 128 else None,
                "health": s.health,
                "oom_killed": s.oom_killed,
                "restart_count": s.restart_count,
                "finished_at": s.ended_at,
            }
            raw, history, error = {"state": s.raw}, None, None
            if service in histories:
                try:
                    history, raw["history"] = read_history(service, now)
                except (ValueError, KeyError, OSError) as e:  # keep the state without its history
                    error = {"error": f"baseline unavailable: {e}"}

            ended_at = datetime.fromisoformat(s.ended_at) if s.ended_at else None
            running = s.state == "running"
            failed: list[str] = []
            if s.state in ("stopped", "crashed", "oom_killed"):
                failed = [s.state]
            elif s.state == "restarting":  # exit code and OOM flag still describe the exit it restarts from
                failed = [*(["oom_killed"] if s.oom_killed else ["crashed"] if s.exit_code else []), "restarted"]
            # the restart count covers the service's whole life; only a restart near the Alert is a symptom
            elif running and s.restart_count > 0 and ended_at and ended_at >= alert_start - limits[service].gap:
                # The platform restarts only what ended by itself. shortcut: how it ended is gone once it runs again, so
                # a clean exit or an OOM kill also reads as crashed; read the platform's events when that matters.
                failed = ["crashed", "restarted"]
                data["state"] = "restarting"  # not "running": the model takes that for proof that nothing failed
            onset, began_at = "unknown", None
            if s.state == "stopped" and ended_at:
                onset, began_at = date_event(history, alert_start, latest_onset, limits[service], ended_at)
            elif failed:
                onset, began_at = find_onset(history, alert_start, latest_onset, limits[service], ended_at, running,
                                             looping=s.restart_count > running)
            symptoms: dict[str, Onset] = dict.fromkeys(failed, onset)
            # nothing says since when these hold
            if not failed and not running:  # paused, created, dead
                symptoms[s.state] = "unknown"
            if s.health == "unhealthy":
                symptoms["unhealthy"] = "unknown"
            if s.oom_killed:
                symptoms.setdefault("oom_killed", "unknown")
            compared_at = baseline_at(alert_start, began_at)
            up = history.up_at(compared_at) if history else None
            baseline = {"up": None if up is None else float(up)} if history else error
            return Reading(data, baseline, raw, now, compared_at if baseline else None, symptoms, began_at)

        tools.append(StructuredTool.from_function(
            service_status, name="service_status", args_schema=args_for(states),
            description="The service's state (running, stopped, crashed, oom_killed, restarting) with exit code, signal, "
            "whether it ran out of memory, restart count and finish time; baseline is whether it was up before the Alert.",
        ))

    if histories:

        def restart_count(service: str) -> Reading:
            # The window ends at the Alert, not now: a late triage still sees what led to it, and not what came after.
            observed_at = min(datetime.now(UTC), latest_onset)
            history, raw = read_history(service, observed_at)
            gap = limits[service].gap

            def count(until: datetime) -> float | None:
                return float(len(history.restarts(until - gap, until))) if history.starts else None

            now, onset, began_at = count(observed_at), "unknown", None
            if now:  # what failed after the last restart is not a restart
                last = history.restarts(observed_at - gap, observed_at)[-1]
                onset, began_at = find_onset(history, alert_start, min(last + ONSET_SLACK, latest_onset), limits[service])
            compared_at = baseline_at(alert_start, began_at)
            key = f"restarts_{limits[service].same_incident_gap_min:g}m"
            return Reading({key: now}, {key: count(compared_at)}, raw, observed_at, compared_at,
                           {"restarted": onset} if now else {}, began_at)

        tools.append(StructuredTool.from_function(
            restart_count, name="restart_count", args_schema=args_for(histories),
            description="How many times the service's process restarted in the minutes up to the Alert, "
            "with the same count for a window that ended before the failure. Restarts between two samples can be missed.",
        ))
    return tools
