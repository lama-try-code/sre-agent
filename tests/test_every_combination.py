"""Every combination instead of chosen cases: of how a service ended, what the logs let through and what is read later, and of a
logger's format, level, message and wrapping. The truth is known beforehand, so a rule that mends one case and breaks another shows."""

import json
import re
from datetime import timedelta
from functools import cache
from itertools import product

import pytest
from test_tree import ALERT, ENDED, RUNNING, Metrics, Platform, state

from sre_agent.gate import apply_gate
from sre_agent.infra import LogRead, build_infra_tools
from sre_agent.loki import _MAYBE_ERROR, _error
from sre_agent.report import HOST_EVENTS, Citation, Evidence, Finding, LogEvent
from sre_agent.tree import ENDED as ENDS
from sre_agent.tree import without_root_cause

S = timedelta(seconds=1)
KERNEL = ("out_of_memory", "host_out_of_memory")
# exit code, the platform's out-of-memory flag, seconds from the exit to each event, and what may be named as the Root Cause
CAUSES = {
    "crash": (1, False, {"app_error": -.5}, "crashed"),
    "exit 1 without a word": (1, False, {}, None),
    "an error, then exit 0": (0, False, {"app_error": -.5}, None),
    "stop": (0, False, {"stop_requested": -10.2}, "stopped"),
    "stop by signal": (143, False, {"stop_requested": -.2}, "stopped"),
    "forced stop": (137, False, {"stop_requested": -10.2, "force_killed": -.02}, "stopped"),
    "kill": (137, False, {"kill_requested": -.02}, "killed"),
    "out of memory": (137, True, {"out_of_memory": -.3}, "oom_killed"),
    "host out of memory": (137, False, {"host_out_of_memory": -.3}, "oom_killed"),
    "crash, old flag": (1, True, {"out_of_memory": -600, "app_error": -.5}, "crashed"),
    "kill, old flag": (137, True, {"out_of_memory": -600, "kill_requested": -.02}, "killed"),
    "unknown, old flag": (137, True, {"out_of_memory": -600}, None),
    "segmentation fault": (139, False, {"app_error": -.5}, None),
}
LOGS = {"both": ("ok", "ok"), "no host log": ("unread", "ok"), "no application log": ("ok", "unread"), "none": ("unread", "unread"),
        "part of the host log": ("partial", "ok"), "host log from after the exit": ("late", "ok"),
        "last application lines on their way": ("ok", "arriving")}
LATER = ("down", "again by the platform", "again by hand", "loop")


class Log:
    specialist = "infra"

    def __init__(self, service, covers, events, mode, end):
        self.services, self.covers, self.mode, self.end = {service: service}, frozenset(covers), mode, end
        self.events = [e for e in events if e.kind in covers]

    def log_events(self, service, start, end):
        if self.mode == "unread":
            raise OSError("down")
        if self.mode == "arriving":
            return LogRead([], start, {}, complete_until=self.end - S)
        since = {"ok": start, "partial": None, "late": self.end + 20 * S}[self.mode]
        return LogRead([e for e in self.events if start <= e.at <= end and (self.mode != "late" or e.at >= since)], since, {})


def reading(service, now, events=(), down=None, logs="both", number="E1"):
    host, application = LOGS[logs]
    adapters = {"platform": Platform({service: now}), "metrics": Metrics({service: down} if down else {}, services={service: service}),
                "host": Log(service, HOST_EVENTS, events, host, down), "application": Log(service, {"app_error"}, events, application, down)}
    r = next(t for t in build_infra_tools(adapters, ALERT) if t.name == "service_status").func(service=service)
    return Evidence(id=number, specialist="infra", tool="service_status", args={"service": service}, timestamp=ALERT, observed_at=r.observed_at, data=r.data, symptoms=r.symptoms,
                    baseline=r.baseline, began_at=r.began_at, confirmed=r.confirmed, ruled_out=r.ruled_out, unknown=r.unknown)


def named(board, depends_on=None):
    """What passes the Gate when the model agrees with everything that any reading shows."""
    section = Citation(id="C1", tool="read_document", timestamp=ALERT, kind="runbook", source="r.md", heading="h", quote="Read the log.")
    said = [Finding(specialist=who, hypothesis=f"{e.args['service']} {s}", service=e.args["service"], state_or_change=s, verdict="supported",
                    evidence_ids=[x.id for x in board], citation_ids=["C1"], rationale="") for e in board for s in e.symptoms for who in ("infra", "knowledge")]
    return {(g.service, g.state) for g in apply_gate(said, board, [section], depends_on) if g.label == "passed"}


@cache
def worker(cause, now, logs, clock_step):
    code, flag, events, _ = CAUSES[cause]
    again = (ENDED + S).isoformat()
    states = {"down": state("oom_killed" if flag and code == 137 else "exited", code, oom_killed=flag),
              "again by the platform": state("running", None, restart_count=1, started_at=again), "again by hand": state("running", None, started_at=again),
              "loop": state("restarting", code, oom_killed=flag, restart_count=4, started_at=(ENDED - 20 * S).isoformat())}
    at = {kind: s + (clock_step if kind in KERNEL and s > -60 else 0) for kind, s in events.items()}
    return reading("worker", states[now], [LogEvent(kind=k, at=ENDED + s * S) for k, s in at.items()], ENDED, logs)


@pytest.mark.parametrize("cause", CAUSES)
def test_no_combination_of_readings_names_a_wrong_cause_or_loses_the_right_one(cause):
    _, _, events, right = CAUSES[cause]
    happened = {k for k, s in events.items() if s > -60}
    wrong = []
    for step, now, logs in product((0, 3) if happened & {*KERNEL} else (0,), LATER, LOGS):
        first = worker(cause, now, logs, step)
        for later in (None, *product(LATER, LOGS)):
            if later and (now != "down" and later[0] == "down" or now == "again by hand" != later[0]):
                continue
            board = [first, *([worker(cause, *later, step).model_copy(update={"id": "E2"})] if later else [])]
            causes = {s for _, s in named(board)}
            parts = without_root_cause(board, {})
            confirmed = {c.what for c in parts.confirmed}
            # shortcut: without a log that speaks against it, the platform's flag is believed, though it can be about an earlier moment
            if causes - {right} - ({"oom_killed"} if "old flag" in cause else set()):
                wrong.append((now, logs, later, "wrong", causes))
            if later and "old flag" not in cause and right in {s for _, s in named([first])} - causes:
                wrong.append((now, logs, later, "lost"))
            if happened & {r.what for r in parts.ruled_out}:
                wrong.append((now, logs, later, "ruled out what happened"))
            if now != "again by hand" and not confirmed & {*ENDS}:
                wrong.append((now, logs, later, "not said that it ended"))
            if "old flag" not in cause and (later[0] if later else now) != "down" and not confirmed & {"running", "restarting"}:
                wrong.append((now, logs, later, "not said that it runs again"))
    assert not wrong
    assert {s for _, s in named([worker(cause, "down", "both", 0)])} == ({right} if right else set())


BEFORE, AFTER = ENDED - 60 * S, ENDED + 10 * S


def ended(code, at, kind, name="exited", **over):
    return state(name, code, at, **over), [LogEvent(kind=kind, at=at - .3 * S)], at


DEPENDENCIES = {  # what it is, and whether the crash of what needs it may be named
    "running": ((RUNNING,), True), "stopped after": (ended(0, AFTER, "stop_requested"), True), "crashed after": (ended(1, AFTER, "app_error"), True),
    "stopped before": (ended(0, BEFORE, "stop_requested"), False), "crashed before": (ended(1, BEFORE, "app_error"), False),
    "stopped long before": (ended(0, ENDED - timedelta(hours=2), "stop_requested"), False),
    "restarted before": (ended(None, BEFORE, "app_error", "running", restart_count=1, started_at=(BEFORE + S).isoformat()), False),
    "unhealthy": ((state("running", None, None, health="unhealthy"),), False), "paused": ((state("paused", 0, None),), False),
    "created": ((state("created", 0, None),), False), "dead": ((state("dead", 137, BEFORE),), False), "not read": (None, False),
}


@pytest.mark.parametrize("dependency", DEPENDENCIES)
def test_a_crash_is_named_only_when_everything_it_needs_was_well_until_then(dependency):
    made, may = DEPENDENCIES[dependency]
    crash = worker("crash", "down", "both", 0)
    others = [crash.model_copy(update={"id": "E5", "args": {"service": "api"}}), reading("postgres", RUNNING, number="E6"),
              *([reading("redis", *made, number="E7")] if made else [])]

    for first in ([crash], [crash, worker("crash", "again by the platform", "both", 0).model_copy(update={"id": "E2"})]):
        causes = named([*first, *others], {"worker": ["postgres", "redis"], "api": ["redis"]})
        assert {s for s, _ in causes if s != "redis"} == ({"worker", "api"} if may else set())


def quoted(m):
    return json.dumps(m, ensure_ascii=False)


UP = {"error": "ERROR", "fatal": "FATAL", "warn": "WARN", "info": "INFO"}
PYTHON = {"error": "ERROR", "fatal": "CRITICAL", "warn": "WARNING", "info": "INFO"}
SHORT = {"error": "ERR", "fatal": "FTL", "warn": "WRN", "info": "INF"}
FORMATS = {
    "python": lambda n, m: f"2026-12-28 09:23:29,123 - app.worker - {PYTHON[n]} - {m}", "python basic": lambda n, m: f"{PYTHON[n]}:root:{m}",
    "gunicorn": lambda n, m: f"[2026-12-28 09:23:29 +0000] [7] [{PYTHON[n]}] {m}", "uvicorn": lambda n, m: f"{PYTHON[n]}:     {m}",
    "loguru": lambda n, m: f"2026-12-28 09:23:29.123 | {PYTHON[n]:<8} | app:main:5 - {m}", "structlog": lambda n, m: f"2026-12-28 09:23:29 [{PYTHON[n].lower()}] {m}",
    "celery": lambda n, m: f"[2026-12-28 09:23:29,123: {PYTHON[n]}/MainProcess] {m}", "monolog": lambda n, m: f"[2026-12-28 09:23:29] app.{PYTHON[n]}: {m}",
    "logback": lambda n, m: f"09:23:29.123 [main] {UP[n]:<5} c.e.App - {m}", "log4j": lambda n, m: f"2026-12-28 09:23:29,123 {UP[n]:<5} [main] c.e.App: {m}",
    "rails": lambda n, m: f"{UP[n][0]}, [2026-12-28T09:23:29.123 #7]  {UP[n]:>5} -- : {m}", "zap": lambda n, m: f"2026-12-28T09:23:29.123Z\t{UP[n]}\tapp/main.go:5\t{m}",
    "zerolog": lambda n, m: f"9:23AM {SHORT[n]} {m}", "serilog": lambda n, m: f"[09:23:29 {SHORT[n]}] {m}", "rust": lambda n, m: f"[2026-12-28T09:23:29Z {UP[n]} app] {m}",
    "klog": lambda n, m: f"{UP[n][0]}1228 09:23:29.123456       7 main.go:5] {m}", "winston": lambda n, m: f"{n}: {m}",
    "nginx": lambda n, m: f"2026/12/28 09:23:29 [{'emerg' if n == 'fatal' else n}] 7#7: *1 {m}", "postgres": lambda n, m: f"2026-12-28 09:23:29.123 UTC [12] {PYTHON[n]}:  {m}",
    "logfmt": lambda n, m: f'time="2026-12-28T09:23:29Z" level={n} msg={quoted(m)}', "logfmt, level last": lambda n, m: f"ts=1 msg={quoted(m)} level={n}",
    "json": lambda n, m: json.dumps({"level": n, "msg": m}), "json, level last": lambda n, m: json.dumps({"msg": m, "severity": PYTHON[n]}),
    "pino": lambda n, m: json.dumps({"level": {"error": 50, "fatal": 60, "warn": 40, "info": 30}[n], "time": 1, "msg": m}, separators=(",", ":")),
    "gelf": lambda n, m: json.dumps({"short_message": m, "level": {"error": 3, "fatal": 2, "warn": 4, "info": 6}[n]}),
    "ecs": lambda n, m: json.dumps({"log": {"level": n}, "message": m}), "opentelemetry": lambda n, m: json.dumps({"severityText": UP[n], "body": {"stringValue": m}}),
    "loguru json": lambda n, m: json.dumps({"text": f"09:23 | {PYTHON[n]} | {m}", "record": {"level": {"name": PYTHON[n], "no": 1}, "message": m}}),
    "serilog json": lambda n, m: json.dumps({"@mt": m} | ({} if n == "info" else {"@l": {"error": "Error", "fatal": "Fatal", "warn": "Warning"}[n]})),
}
MESSAGES = ("database unreachable", "handling POST /orders failed", '"GET /x HTTP/1.1" upstream died', "ERROR is not a valid coupon", "x-ERROR-y not found", "a.ERROR: not found",
            "bad filter level=error", "no such user ERROR", 'cannot parse "abc', 'got {"level":"error"}', "INFO topic is missing", "bad filter level=info", "không kết nối được")
WRAPPED = {
    "": lambda s: s, "docker": lambda s: json.dumps({"log": s + "\n", "stream": "stderr"}), "collector": lambda s: json.dumps({"message": s, "container": "worker"}),
    "container runtime": lambda s: f"2026-12-28T09:23:29.123456789Z stderr F {s}", "indented": lambda s: f"  {s}",
    "coloured": lambda s: re.sub(r"\b(?:ERROR|CRITICAL|FATAL|WARN(?:ING)?|INFO|ERR|FTL|WRN|INF|error|fatal|warn|info)\b", "\x1b[31m\\g<0>\x1b[0m", s, count=1),
}


@pytest.mark.parametrize("logger", FORMATS)
def test_the_level_the_logger_gave_a_line_decides_whatever_the_message_says(logger):
    asked_for = re.compile(_MAYBE_ERROR.split("`")[1])
    wrong = []
    for name, message, (wrapping, wrap) in product(UP, MESSAGES, WRAPPED.items()):
        line = wrap(FORMATS[logger](name, message))
        # Loki sends only the lines that match, so any other counts as no error
        if (bool(asked_for.search(line)) and _error(line)) is not (name in ("error", "fatal")):
            wrong.append((wrapping, line))
    assert not wrong
