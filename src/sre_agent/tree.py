"""The diagnostic tree (ADR-0003): why a service ended, worked out from what the logs say about that one exit.

An exit code is a clue, never a conclusion: a stop that timed out, a direct kill and a host without memory all give 137.
Code reads the logs, decides what they prove and names the branches still open; the model only sees the result."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, get_args

from sre_agent.report import (
    HOST_EVENTS,
    Confirmed,
    Evidence,
    LogEvent,
    LogEventKind,
    OpenBranch,
    RuledOut,
    ServiceFact,
    WhyOpen,
    WithoutRootCause,
)

# How long before the exit an event can lie and still belong to it. A stop leaves the service time to end by itself:
# often 10 or 30 seconds, sometimes minutes. A kill ends it at once. The kernel may have killed only a child process, so
# running out of memory explains an exit only right at it.
STOP_GRACE = timedelta(minutes=5)
USUAL_STOP = timedelta(seconds=30)
JUST_BEFORE = timedelta(seconds=10)
AT_THE_EXIT = timedelta(seconds=2)
# How far back an event is looked for that is too old to explain the exit, but keeps its branch open.
LOOK_BACK = timedelta(hours=1)
# A log can write down a kill a moment after the exit. A request that came after the exit did not cause it.
WRITTEN_LATE = timedelta(seconds=1)
# The clock of a virtual machine can step back, so what came just before the exit can carry a later time.
CLOCK_STEP = timedelta(seconds=10)
REQUESTS = ("stop_requested", "kill_requested")

SIGKILL_CODE = 137
# How a service can have ended, the one that says nothing about why last.
ENDED = ("stopped", "killed", "crashed", "oom_killed", "exited")
# It ended or came back, and why is not said: worth testing as a Hypothesis, never a Root Cause.
UNEXPLAINED = ("exited", "restarted")
KINDS: tuple[LogEventKind, ...] = get_args(LogEventKind)


@dataclass(frozen=True)
class LogAnswer:
    """What one log said about the time around an exit, or why it could not be read."""

    covers: frozenset[LogEventKind]  # limits only what an absent event proves: one that is there counts whatever its kind
    events: list[LogEvent] = field(default_factory=list)
    complete_since: datetime | None = None
    why: WhyOpen | None = None  # set when it was not read
    unclear: list[LogEvent] = field(default_factory=list)  # these two as in LogRead
    complete_until: datetime | None = None

    def arriving(self, at: datetime) -> bool:
        return self.complete_until is not None and self.complete_until < at


@dataclass(frozen=True)
class Ending:
    state: str  # one of ENDED
    seen: dict[LogEventKind, datetime]  # the events that belong to this exit
    ruled_out: list[LogEventKind]
    unknown: dict[ServiceFact, WhyOpen]  # empty once the exit is explained


def by_signal(exit_code: int | None) -> bool:
    """128 plus the signal's number, which is at most 64. A signal can come from outside, so an error in the log does not explain it."""
    return exit_code is not None and 128 < exit_code <= 192


def branches(exit_code: int | None) -> list[LogEventKind]:
    """What could be behind this exit code."""
    if exit_code is None:
        return list(KINDS)
    if exit_code == SIGKILL_CODE:
        return [k for k in KINDS if k in HOST_EVENTS]
    return [*REQUESTS, *(["app_error"] if exit_code and not by_signal(exit_code) else [])]


def why_ended(ended_at: datetime | None, run_start: datetime | None, exit_code: int | None, oom_flag: bool, answers: list[LogAnswer],
              running_again: bool = False) -> Ending:
    """exit_code is None when the platform no longer says, as after a restart. oom_flag is the platform's own word that
    a process of this run was out of memory, not always the main one. run_start: what happened before it belongs to an earlier
    exit. running_again: the platform started it by itself, so the run that ended can be too short for run_start to know it."""
    possible = branches(exit_code)
    if ended_at is None:  # no instant to look around
        return Ending("oom_killed" if oom_flag else "exited", {}, [], {} if oom_flag else dict.fromkeys(possible, "not checked"))

    def since(kind: LogEventKind) -> datetime:
        start = ended_at - {"stop_requested": STOP_GRACE, "out_of_memory": AT_THE_EXIT, "host_out_of_memory": AT_THE_EXIT}.get(kind, JUST_BEFORE)
        return max(start, run_start) if run_start else start

    seen: dict[LogEventKind, datetime] = {}
    open_anyway: set[LogEventKind] = set()
    for e in sorted((e for a in answers for e in a.events), key=lambda e: e.at):
        if since(e.kind) <= e.at <= ended_at + (timedelta() if e.kind in REQUESTS else WRITTEN_LATE):
            seen[e.kind] = e.at
        elif e.at < since(e.kind) and not (run_start and e.at < run_start):
            open_anyway.add(e.kind)

    unclear = {e.kind for a in answers for e in a.unclear if since(e.kind) <= e.at <= ended_at + CLOCK_STEP}
    # the clock may have stepped back between the exit and this line
    unclear |= {e.kind for a in answers for e in a.events if e.kind not in (*REQUESTS, *seen) and ended_at < e.at <= ended_at + CLOCK_STEP}

    def absent(kind: LogEventKind) -> bool:
        return kind not in seen and kind not in unclear and any(
            kind in a.covers and a.complete_since and a.complete_since <= since(kind) and not a.arriving(ended_at) for a in answers if not a.why)

    if exit_code not in (None, SIGKILL_CODE) or "kill_requested" in seen:
        oom_flag = False  # the kernel kills with SIGKILL: it was another process of the service
    # The flag stays until the next start, so it can be about an earlier moment: one the log shows, or one a complete log leaves out.
    if oom_flag and not {"out_of_memory", "host_out_of_memory"} & unclear and "out_of_memory" not in seen and ("out_of_memory" in open_anyway or absent("out_of_memory")):
        oom_flag = False
        open_anyway.add("out_of_memory")
    ruled_out = [k for k in possible if absent(k) and k not in open_anyway]
    if running_again:  # a restart someone asked for came before this run
        by_request = "kill_requested" in seen and ended_at - seen["kill_requested"] <= AT_THE_EXIT and "stop_requested" not in seen
        stopped = False
    else:
        by_request = "kill_requested" in seen
        stopped = "stop_requested" in seen
        if exit_code != 0 and ended_at - seen.get("stop_requested", ended_at) > USUAL_STOP:
            stopped = False  # it may have ignored the request and ended for another reason; a forced stop leaves its own trace

    state = "exited"
    if ("force_killed" in seen and not running_again) or (stopped and exit_code not in (None, SIGKILL_CODE)):
        state = "stopped"  # whatever else went wrong meanwhile, it ended because it was asked to
    elif oom_flag or "out_of_memory" in seen or "host_out_of_memory" in seen:
        state = "oom_killed"  # also after a stop request: the kernel was faster
    elif by_request:
        state = "killed"
    elif stopped:
        state = "stopped"
    # An application also logs errors while it works, so one proves a crash only when nothing else can have ended it.
    # Without an exit code, as after a restart, it may have ended with 0: an application can log an error and then end in order.
    elif "app_error" in seen and exit_code and not by_signal(exit_code) and {*possible} == {"app_error", *ruled_out}:
        state = "crashed"

    # the proof can lie in another trace than the one that is missing
    implied = {"stopped": ("stop_requested",), "oom_killed": ("out_of_memory", "host_out_of_memory")}.get(state, ())
    unknown: dict[ServiceFact, WhyOpen] = {}
    if state == "exited":
        unknown = {k: "holds a line that is not clear" if k in unclear else _why_open(k, answers, ended_at) for k in possible if k not in seen and k not in ruled_out} or {"exited": "no trace found"}
    return Ending(state, seen, [k for k in ruled_out if k not in implied], unknown)


def _why_open(kind: LogEventKind, answers: list[LogAnswer], ended_at: datetime) -> WhyOpen:
    """With several logs, what stands in the way of the one a person can do most about."""
    order: tuple[WhyOpen, ...] = ("not allowed to read", "could not be read", "may not have arrived yet", "does not reach back far enough", "no trace found")
    whys = [a.why or ("may not have arrived yet" if a.arriving(ended_at) else "does not reach back far enough" if a.complete_since else "no trace found") for a in answers if kind in a.covers]
    return min(whys, key=order.index, default="not connected")


def open_branch(service: str, what: ServiceFact, why: WhyOpen, at: datetime | None = None) -> OpenBranch:
    """next_check names what to read, never a product (ADR-0008)."""
    if what == "exited":
        return OpenBranch(service=service, what=what, why=why, next_check=f"Every branch was checked; look in {service}'s own log for why it ended by itself")
    source = {"app_error": "the application's log", "began": "the record of when the service answered",
              "running": "the service's state"}.get(what, "the host's log")
    about = f"{source} for {service}" + (f" around {at.isoformat(timespec='seconds')}" if at else "")
    return OpenBranch(service=service, what=what, why=why, next_check={
        "not allowed to read": f"Allow reading {about}, or ask someone who may",
        "could not be read": f"Find out why it could not be read, then read {about}",
        "does not reach back far enough": f"Find an older copy of {about}",
        "holds a line that is not clear": f"Read {about}: a line there may be about this, and code cannot tell",
        "may not have arrived yet": f"Wait a minute, then read {about} again: its last lines may still be on their way",
        "no trace found": f"Look for another source: nothing was found in {about}, and it may be incomplete",
    }.get(why, f"Read {about}"))


def compact_open(unknown: Iterable[OpenBranch]) -> list[dict[str, Any]]:
    """The open branches for an agent, those with the same next check together."""
    groups: dict[tuple[str, str], list[str]] = {}
    for u in unknown:
        groups.setdefault((u.why, u.next_check), []).append(u.what)
    return [{"open": what, "why": why, "next": check} for (why, check), what in groups.items()]


def standing(board: list[Evidence]) -> list[Evidence]:
    """Without the readings that call an exit out of memory by the platform's flag alone, when another reading of that exit
    had the log and showed the flag to be about something else: a log can fail on any read."""
    def had_log(e: Evidence) -> bool:  # the flag is gone after a restart, so its absence alone explains nothing
        return bool(e.data.get("oom_killed")) or not any(u.what == "out_of_memory" and (u.why != "does not reach back far enough" or "host_out_of_memory" not in e.ruled_out)
                       for u in e.unknown)  # a log that covers the exit rules the other kind out; a flag that is there was refused by its log

    exits = [(e, e.data.get("ended_as") or e.data["state"], (e.args.get("service"), e.data["finished_at"]))
             for e in board if e.data.get("finished_at")]
    explained = {exit for e, end, exit in exits if end in ENDED and end != "oom_killed" and had_log(e)}
    by_flag = {e.id for e, end, exit in exits if end == "oom_killed" and exit in explained
               and not {"out_of_memory", "host_out_of_memory"} & (e.data.get("log_events") or {}).keys()}
    return [e for e in board if e.id not in by_flag]


def without_root_cause(board: list[Evidence], state_unread: dict[str, WhyOpen]) -> WithoutRootCause:
    """The three parts, from the Evidence Board. state_unread: services whose state no tool read, and why."""
    parts = WithoutRootCause()
    readings: dict[tuple[str, str], list[Evidence]] = {}
    for e in standing(board):
        if e.confirmed:
            readings.setdefault((e.args["service"], e.tool), []).append(e)
    said = set()
    for (service, _), entries in readings.items():
        # the latest, or an earlier one of the same exit that left less open: a log can fail on the second read
        same = [e for e in reversed(entries) if e.data.get("finished_at") == entries[-1].data.get("finished_at")]
        chosen = [min(same, key=lambda e: len(e.unknown))]
        ends = [e for e in same if set(ENDED) & e.confirmed.keys()]
        chosen += [min(ends, key=lambda e: len(e.unknown))] if ends else []  # it runs again by now, which does not undo that it ended
        latest = same[0]  # says how it is now, but not what is open: its log can have failed
        chosen = list({e.id: e for e in (*chosen, latest)}.values())
        for e in chosen:
            for what, at in e.confirmed.items():
                if (service, what) not in said:  # two tools can both see a restart
                    said.add((service, what))
                    parts.confirmed.append(Confirmed(service=service, what=what, at=at, evidence_id=e.id))
            if e is latest and len(chosen) > 1:
                continue
            parts.ruled_out += [RuledOut(service=service, what=what, evidence_id=e.id) for what in e.ruled_out]
            parts.unknown += [u for u in e.unknown if u not in parts.unknown]
    parts.unknown += [open_branch(service, "running", why) for service, why in state_unread.items()]
    return parts
