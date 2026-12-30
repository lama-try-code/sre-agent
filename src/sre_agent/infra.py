"""Infra Specialist tools (ADR-0004): typed and read-only, over whichever platforms are configured (ADR-0008).

Each tool returns a Reading: compact data, a baseline from before the Alert, and the raw responses.
Deciding what a state means happens here, in tree.py and in onset.py, not in the prompt and not in a source."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
from sre_agent.report import (
    LogEvent,
    LogEventKind,
    Onset,
    OpenBranch,
    ServiceFact,
    WhyOpen,
)
from sre_agent.tree import (
    CLOCK_STEP,
    ENDED,
    KINDS,
    LOOK_BACK,
    LogAnswer,
    compact_open,
    open_branch,
    why_ended,
)

SOURCE_TIMEOUT_S = 10
CLOCK_ROUNDING = timedelta(seconds=1)
# Every state a Root Cause can name. A tool also reports "exited", for a service that ended without proof of why.
SYMPTOMS = ("stopped", "killed", "crashed", "oom_killed", "restarted", "unhealthy", "paused", "created", "dead", "removing")


@dataclass(frozen=True)
class ServiceState:
    """What a platform that runs services says about one of them now."""

    # running, restarting, exited, oom_killed (only when the platform itself says so), paused, created, dead or removing.
    # Any other word for how it ended is read as exited: the logs say why, not an adapter that translates an exit code.
    state: str
    exit_code: int | None  # of the last exit; None when the platform no longer says
    oom_killed: bool
    health: str | None  # "unhealthy" counts as a symptom; None when it has no health check
    restart_count: int  # by the platform itself; how far back it counts differs per platform
    ended_at: str | None  # ISO 8601, when it last exited; None when it never did
    raw: Any
    started_at: str | None = None  # ISO 8601, its last start; what a log shows before it belongs to an earlier exit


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
    unclear: list[LogEvent] = field(default_factory=list)  # lines that may be such an event: they prove nothing, and rule nothing out
    complete_until: datetime | None = None  # later lines may still be on their way; None when the source has them at once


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
    confirmed: dict[ServiceFact, datetime | None] = field(default_factory=dict)  # these three as in Evidence
    ruled_out: list[ServiceFact] = field(default_factory=list)
    unknown: list[OpenBranch] = field(default_factory=list)
    logs_unread: dict[str, WhyOpen] = field(default_factory=dict)  # what went wrong with a log -> what that means


def why_not(error: Exception) -> WhyOpen:
    return "not allowed to read" if isinstance(error, PermissionError) else "could not be read"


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
                      onset: dict[str, Any] | None = None, answered: dict[str, bool] | None = None) -> list[StructuredTool]:
    """Register a tool only when a source can answer it; service is an enum of configured services.
    With several Alerts, a cause may lie between the first and the last one's start.
    answered is filled in as the tools run: whether each source that was asked ever answered."""
    states = {name: a for a in adapters.values() if isinstance(a, StateSource) for name in a.services}
    histories = {name: a for a in adapters.values() if isinstance(a, HistorySource) for name in a.services}
    logs = {name: [(source, a) for source, a in adapters.items() if isinstance(a, LogSource) and name in a.services]
            for a in adapters.values() if isinstance(a, LogSource) for name in a.services}
    names = {id(a): name for name, a in adapters.items()}
    limits = onset_limits(onset or {}, states.keys() | histories.keys() | logs.keys())
    latest_onset = (last_alert_start or alert_start) + ONSET_SLACK
    tools = []

    def ask[T](source: Any, read: Callable[..., T], *args: Any) -> T:
        try:
            result = read(*args)
        except (ValueError, KeyError, OSError):
            if answered is not None:
                answered.setdefault(names[id(source)], False)
            raise
        if answered is not None:
            answered[names[id(source)]] = True
        return result

    def args_for(services: dict[str, Any]):
        return create_model("ServiceArgs", service=(Literal[tuple(services)], ...))

    def read_history(service: str, now: datetime) -> tuple[History, dict[str, Any]]:
        # one gap more than the lookback, or an old loop could seem to begin inside it
        start = alert_start - limits[service].lookback - limits[service].gap
        return ask(histories[service], histories[service].history, service, start, min(now, latest_onset))

    def read_logs(service: str, start: datetime, end: datetime) -> tuple[list[LogAnswer], dict[str, Any], dict[str, WhyOpen]]:
        """What each log of the service says about that time, the raw lines, and what could not be read."""
        answers, raw, problems = [], {}, {}
        for name, source in logs.get(service, []):
            try:
                read = ask(source, source.log_events, service, start, end)
            except (ValueError, KeyError, OSError) as e:  # one log that fails must not lose the others, nor the state
                answers.append(LogAnswer(source.covers, why=why_not(e)))
                problems[f"{name} {service}: {why_not(e)}: {e}"] = why_not(e)
            else:
                answers.append(LogAnswer(source.covers, read.events, read.complete_since, unclear=read.unclear, complete_until=read.complete_until))
                raw[name] = read.raw
        return answers, raw, problems

    if states:

        def service_status(service: str) -> Reading:
            now = datetime.now(UTC)
            s = ask(states[service], states[service].status, service)
            raw, history, error = {"state": s.raw}, None, None
            no_history: WhyOpen = "not connected"
            if service in histories:
                try:
                    history, raw["history"] = read_history(service, now)
                except (ValueError, KeyError, OSError) as e:  # keep the state without its history
                    error, no_history = {"error": f"baseline unavailable: {e}"}, why_not(e)

            ended_at = datetime.fromisoformat(s.ended_at) if s.ended_at else None
            running = s.state == "running"
            has_ended = s.state in ENDED
            # the restart count covers the service's whole life; only a restart near the Alert is a symptom
            came_back = s.state == "restarting" or (
                running and s.restart_count > 0 and ended_at is not None and ended_at >= alert_start - limits[service].gap)
            ending, problems, state = None, {}, s.state
            if has_ended or came_back:
                answers: list[LogAnswer] = []
                if ended_at:
                    answers, raw["logs"], problems = read_logs(service, ended_at - LOOK_BACK, ended_at + CLOCK_STEP)
                # which run ended: the platform knows only the last start, the history the ones before
                starts = [datetime.fromisoformat(s.started_at)] if s.started_at else []
                if history and ended_at:  # its start times can read up to a second early, so the new run could pass for the old one
                    starts += [t for t in history.starts if t < ended_at - CLOCK_ROUNDING]
                run_start = max((t for t in starts if ended_at and t < ended_at), default=None)
                # a running service's exit code and out-of-memory flag no longer describe that exit
                ending = why_ended(ended_at, run_start, None if running else s.exit_code,
                                   not running and (s.oom_killed or s.state == "oom_killed"), answers, running)
                # not "running": the model takes that for proof that nothing failed
                state = ending.state if has_ended else "restarting"
            failed = [*([ending.state] if ending else []), *(["restarted"] if came_back else [])]

            onset, began_at = "unknown", None
            if has_ended and ended_at and ending.state in ("stopped", "killed"):  # these happen once; the others can be a loop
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

            confirmed: dict[ServiceFact, datetime | None] = {} if has_ended else {s.state: now}
            if running and s.health == "unhealthy":  # of a service that is not running it says nothing new
                confirmed["unhealthy"] = now
            if ending:
                confirmed |= dict.fromkeys(failed, ended_at) | ending.seen
            unknown = [open_branch(service, what, why, ended_at) for what, why in ending.unknown.items()] if ending else []
            if "unknown" in symptoms.values() and (onset == "unknown" or "unhealthy" in confirmed):
                if history:
                    no_history = "does not reach back far enough" if up is None else "no trace found"
                unknown.append(open_branch(service, "began", no_history, ended_at if failed else None))

            data = {
                "state": state,
                "exit_code": s.exit_code,
                "signal": s.exit_code - 128 if s.exit_code and s.exit_code > 128 else None,
                "health": s.health if running else None,  # of a service that is not running it says nothing new
                "oom_killed": s.oom_killed,
                "restart_count": s.restart_count,
                "finished_at": s.ended_at,
            }
            if ending:
                if came_back:
                    data["ended_as"] = ending.state
                if ending.seen:
                    data["log_events"] = {kind: at.isoformat(timespec="seconds") for kind, at in ending.seen.items()}
                if ending.unknown:
                    data["why_it_ended"] = compact_open(u for u in unknown if u.what != "began")
            return Reading(data, baseline, raw, now, compared_at if baseline else None, symptoms, began_at,
                           confirmed, list(ending.ruled_out) if ending else [], unknown, problems)

        tools.append(StructuredTool.from_function(
            service_status, name="service_status", args_schema=args_for(states),
            description="The service's state (running, restarting, stopped, killed, crashed, oom_killed; exited when nothing proves why it "
            "ended) with exit code, restart count, finish time, the log events that explain how it ended, and the branches still open "
            "with what to read next; baseline is whether it was up before the Alert.",
        ))

    if histories:

        def restart_count(service: str) -> Reading:
            # The window ends at the Alert, not now: a late triage still sees what led to it, and not what came after.
            observed_at = min(datetime.now(UTC), latest_onset)
            history, raw = read_history(service, observed_at)
            gap = limits[service].gap

            def count(until: datetime) -> float | None:
                return float(len(history.restarts(until - gap, until))) if history.starts else None

            now, onset, began_at, last = count(observed_at), "unknown", None, None
            if now:  # what failed after the last restart is not a restart
                last = history.restarts(observed_at - gap, observed_at)[-1]
                onset, began_at = find_onset(history, alert_start, min(last + ONSET_SLACK, latest_onset), limits[service])
            compared_at = baseline_at(alert_start, began_at)
            key = f"restarts_{limits[service].same_incident_gap_min:g}m"
            return Reading({key: now}, {key: count(compared_at)}, raw, observed_at, compared_at,
                           {"restarted": onset} if now else {}, began_at, {"restarted": last} if now else {})

        tools.append(StructuredTool.from_function(
            restart_count, name="restart_count", args_schema=args_for(histories),
            description="How many times the service's process restarted in the minutes up to the Alert, "
            "with the same count for a window that ended before the failure. Restarts between two samples can be missed.",
        ))

    if logs:

        def log_events(service: str) -> Reading:
            now = datetime.now(UTC)
            start = alert_start - limits[service].lookback
            answers, raw, problems = read_logs(service, start, now)
            found: dict[str, dict[str, Any]] = {}
            for e in sorted((e for a in answers for e in a.events), key=lambda e: e.at):  # counted: a log can hold thousands
                at = e.at.isoformat(timespec="seconds")
                found[e.kind] = {"count": found.get(e.kind, {"count": 0})["count"] + 1, "last": at}
            complete = {k for k in KINDS for a in answers if not a.why and k in a.covers and a.complete_since and a.complete_since <= start
                        and not (a.complete_until and a.complete_until < alert_start)}
            complete -= {e.kind for a in answers for e in a.unclear}
            data = {"since": start.isoformat(timespec="seconds"), "events": found,
                    "did_not_happen": [k for k in KINDS if k in complete and k not in found],
                    "not_known": [k for k in KINDS if k not in complete and k not in found]}
            return Reading(data, None, raw, now, None, logs_unread=problems)

        tools.append(StructuredTool.from_function(
            log_events, name="log_events", args_schema=args_for(logs),
            description="What the logs say happened to a service since before the Alert: stop requests, kills, out of memory and the "
            "application's own errors, each with a count and the last time. service_status already holds the events behind an "
            "exit; use this for another service, or for errors of one that still runs. It does not show a state by itself.",
        ))
    return tools
