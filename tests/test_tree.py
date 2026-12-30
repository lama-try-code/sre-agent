"""The diagnostic tree: each way a service can end, what proves it, and what stays open when nothing does (ADR-0003)."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_logs import EVERY_EVENT, FakeLogSource
from fake_model import ask, done, scripted
from langchain_core.messages import AIMessage

from sre_agent.alert import alert_from_text
from sre_agent.docker import DockerSource
from sre_agent.infra import ServiceState, build_infra_tools
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.onset import History
from sre_agent.report import HOST_EVENTS, LogEvent, TriageReport
from sre_agent.tree import LogAnswer, standing, why_ended, without_root_cause
from sre_agent.triage import TriageConfig, compact_evidence, triage

ALERT = datetime(2026, 12, 28, 9, 24, tzinfo=UTC)
ENDED = ALERT - timedelta(seconds=30)
SECONDS = {"stop_requested": -10.2, "force_killed": -0.02, "kill_requested": -0.02, "out_of_memory": -0.3, "host_out_of_memory": -0.3, "app_error": -0.5}


def event(kind, seconds=None):
    return LogEvent(kind=kind, at=ENDED + timedelta(seconds=SECONDS[kind] if seconds is None else seconds))


@dataclass
class Platform:
    """Any platform that runs services."""

    states: dict[str, Any]
    specialist: str = "infra"
    services: dict[str, str] = field(init=False)

    def __post_init__(self):
        self.services = {s: s for s in self.states}

    def status(self, service):
        if isinstance(state := self.states[service], Exception):
            raise state
        return state


@dataclass
class Metrics:
    """Each service answered until it went down."""

    down: dict[str, datetime]
    specialist: str = "infra"
    services: dict[str, str] = field(default_factory=lambda: {"api": "api", "worker": "worker"})
    starts: tuple = ()

    def history(self, service, start, end):
        samples = [start + timedelta(seconds=15 * i) for i in range(int((end - start) / timedelta(seconds=15)) + 1)]
        down = self.down.get(service)
        return History([(t, not down or t < down) for t in samples], [start - timedelta(days=1), *self.starts]), {}


def state(name="exited", exit_code: int | None = 0, ended_at=ENDED, **over):
    values: dict[str, Any] = {"oom_killed": False, "health": None, "restart_count": 0, "raw": {}} | over
    return ServiceState(state=name, exit_code=exit_code, ended_at=ended_at and ended_at.isoformat(), **values)


RUNNING = state("running", None, None, health="healthy")


def read(service_state, *logs, **more):
    adapters = {"platform": Platform({"worker": service_state}), "metrics": Metrics({"worker": ENDED})} | {f"log{i}": log for i, log in enumerate(logs)} | more
    return next(t for t in build_infra_tools(adapters, ALERT) if t.name == "service_status").func(service="worker")


def log(*events, covers=EVERY_EVENT, **over):
    return FakeLogSource({"worker": list(events)}, covers=covers, **over)


@pytest.mark.parametrize(("exit_code", "events", "expected"), [
    (0, ["stop_requested"], "stopped"),
    (137, ["stop_requested", "force_killed"], "stopped"),
    (137, ["force_killed"], "stopped"),  # the request itself is no longer in the log
    (137, ["stop_requested"], "stopped"),
    (143, ["stop_requested"], "stopped"),  # it does not handle the request, so the signal ended it
    (137, ["kill_requested"], "killed"),
    (137, ["out_of_memory"], "oom_killed"),
    (137, ["host_out_of_memory"], "oom_killed"),
    (1, ["app_error"], "crashed"),
    # contradictory traces
    (0, ["app_error", "stop_requested"], "stopped"),  # an error in normal operation just before the stop
    (1, ["app_error", "stop_requested"], "stopped"),  # it failed while it shut down, as asked
    (137, ["app_error", "kill_requested"], "killed"),
    (137, ["stop_requested", "out_of_memory"], "oom_killed"),  # the kernel was faster
    (137, ["stop_requested", "out_of_memory", "force_killed"], "stopped"),  # memory killed a child, not the service
    (137, ["stop_requested", "kill_requested"], "killed"),  # someone did not want to wait
    # nothing that explains it
    (0, [], "exited"),
    (0, ["app_error"], "exited"),
    (137, [], "exited"),
    (137, ["app_error"], "exited"),  # SIGKILL comes from outside
    (1, [], "exited"),
])
def test_what_the_logs_show_decides_how_a_service_ended(exit_code, events, expected):
    reading = read(state(exit_code=exit_code), log(*map(event, events)))

    assert reading.data["state"] == expected
    assert reading.symptoms == {expected: "new"}
    assert reading.confirmed == {expected: ENDED} | {k: event(k).at for k in events}


def test_the_platforms_own_out_of_memory_flag_is_proof():
    reading = read(state("oom_killed", 137, oom_killed=True))

    assert reading.symptoms == {"oom_killed": "new"}
    assert reading.unknown == []


def test_a_flag_left_by_a_child_process_does_not_hide_a_stop_that_went_well():
    assert read(state("oom_killed", 0, oom_killed=True), log(event("stop_requested"))).data["state"] == "stopped"


@pytest.mark.parametrize(("exit_code", "events", "expected"), [
    (137, ["kill_requested"], "killed"), (1, ["app_error"], "crashed"), (137, [], "exited"), (137, ["out_of_memory"], "oom_killed")])
def test_a_flag_that_a_complete_log_contradicts_is_only_a_clue(exit_code, events, expected):
    # the platform sets it for any process of the service, and it stays until the next start
    reading = read(state("oom_killed", exit_code, oom_killed=True), log(event("out_of_memory", -600), *map(event, events)))

    assert reading.data["state"] == expected
    assert "out_of_memory" not in reading.ruled_out


def test_a_flag_set_before_the_part_of_the_log_that_was_read_is_only_a_clue():
    reading = read(state("oom_killed", 137, oom_killed=True), log())  # complete around the exit, and silent

    assert reading.data["state"] == "exited"
    assert "out_of_memory" in [u.what for u in reading.unknown] and "out_of_memory" not in reading.ruled_out


def test_a_kernel_line_dated_just_after_the_exit_keeps_the_flag():
    # the clock of a virtual machine stepped back between the two
    assert read(state("oom_killed", 137, oom_killed=True), log(event("out_of_memory", 2))).data["state"] == "oom_killed"


def test_a_kernel_line_about_an_earlier_moment_makes_the_flag_only_a_clue_even_in_an_incomplete_log():
    reading = read(state("oom_killed", 137, oom_killed=True), log(event("out_of_memory", -600), complete_since=None))

    assert reading.data["state"] == "exited"


def test_a_flag_that_its_own_log_refused_does_not_stand_in_another_reading():
    flagged = state("oom_killed", 137, oom_killed=True)
    [one] = [e for e in report_of(two(flagged, log=log(error=OSError("down")))).evidence if e.args["service"] == "worker"]
    [other] = [e for e in report_of(two(flagged, log=log(event("out_of_memory", -600), complete_since=None))).evidence if e.args["service"] == "worker"]
    other = other.model_copy(update={"id": "E3"})

    assert standing([one, other]) == [other]


def test_a_log_that_begins_after_the_exit_does_not_speak_against_the_flag():
    late = ENDED + timedelta(seconds=20)
    flag = report_of(two(state("oom_killed", 137, oom_killed=True), log=log(error=OSError("down"))))
    after = report_of(two(state(exit_code=137), log=log(complete_since=late)))
    [one] = [e for e in flag.evidence if e.args["service"] == "worker"]
    [other] = [e.model_copy(update={"id": "E3"}) for e in after.evidence if e.args["service"] == "worker"]

    assert one.symptoms == {"oom_killed": "new"}
    assert standing([one, other]) == [one, other]


@pytest.mark.parametrize("word", ["stopped", "crashed", "killed"])
def test_an_adapter_that_translates_an_exit_code_proves_nothing(word):
    assert read(state(word, 1)).data["state"] == "exited"


@pytest.mark.parametrize(("exit_code", "stale"), [
    (137, event("stop_requested", -9 * 3600)),
    (137, event("stop_requested", 0.5)), (137, event("kill_requested", 0.5)),  # asked after it was already gone
])
def test_an_event_of_another_time_proves_nothing(exit_code, stale):
    reading = read(state(exit_code=exit_code), log(stale))

    assert reading.data["state"] == "exited"
    assert stale.kind in reading.ruled_out


@pytest.mark.parametrize(("exit_code", "events", "still_open"), [
    (0, [event("stop_requested", -360)], "stop_requested"),  # a stop with a long grace period
    (137, [event("kill_requested", -60)], "kill_requested"),
    (1, [event("app_error", -60)], "app_error"),
    (137, [event("out_of_memory", -5)], "out_of_memory"), (137, [event("host_out_of_memory", -5)], "host_out_of_memory"),
])
def test_an_event_too_long_before_the_exit_neither_explains_it_nor_is_ruled_out(exit_code, events, still_open):
    reading = read(state(exit_code=exit_code), log(*events))

    assert reading.data["state"] == "exited"
    assert still_open not in reading.ruled_out and still_open in {u.what for u in reading.unknown}


def test_a_forced_stop_whose_request_is_gone_from_the_log_does_not_rule_the_request_out():
    assert "stop_requested" not in read(state(exit_code=137), log(event("force_killed"))).ruled_out


def test_a_stop_request_it_ignored_does_not_explain_a_later_crash():
    reading = read(state(exit_code=1), log(event("stop_requested", -240), event("app_error")))

    assert reading.data["state"] == "exited"


@pytest.mark.parametrize(("exit_code", "requested", "logs"), [
    (137, -240, EVERY_EVENT), (139, -240, EVERY_EVENT), (1, -240, HOST_EVENTS)])  # the last: the application's log is not connected
def test_a_stop_request_it_ignored_for_minutes_explains_nothing(exit_code, requested, logs):
    reading = read(state(exit_code=exit_code), log(event("stop_requested", requested), covers=logs))

    assert reading.data["state"] == "exited" and reading.unknown


def test_a_slow_stop_is_still_a_stop():
    assert read(state(exit_code=0), log(event("stop_requested", -240))).data["state"] == "stopped"
    assert read(state(exit_code=137), log(event("stop_requested", -240), event("force_killed"))).data["state"] == "stopped"


@pytest.mark.parametrize("exit_code", [129, 134, 143])
def test_an_error_does_not_make_an_exit_by_a_signal_a_crash(exit_code):
    assert read(state(exit_code=exit_code), log(event("app_error"))).data["state"] == "exited"


def test_an_exit_code_above_the_signals_can_be_a_crash():
    assert read(state(exit_code=255), log(event("app_error"))).data["state"] == "crashed"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_the_out_of_memory_flag_does_not_explain_an_exit_that_was_no_kill(exit_code):
    reading = read(state(exit_code=exit_code, oom_killed=True))

    assert reading.data["state"] == "exited" and reading.unknown


def test_a_kill_that_was_seen_beats_the_out_of_memory_flag():
    logged = log(event("kill_requested"), complete_since=ENDED + timedelta(minutes=5))

    assert read(state("oom_killed", 137, oom_killed=True), logged).data["state"] == "killed"


def test_an_error_dated_just_after_the_exit_is_not_ruled_out():
    # both times come from a clock that can step back in between
    reading = read(state(exit_code=1), log(event("app_error", 2.5)))

    assert reading.data["state"] == "exited" and "app_error" not in reading.ruled_out


def test_a_clock_that_rounds_does_not_take_the_new_run_for_the_one_that_ended():
    # the start time in the history can read up to a second early
    again = state("running", None, restart_count=1, started_at=(ENDED + timedelta(milliseconds=20)).isoformat())
    early = Metrics({"worker": ENDED}, starts=(ENDED - timedelta(milliseconds=50),))

    assert read(again, log(event("out_of_memory")), metrics=early).data["ended_as"] == "oom_killed"


def test_a_stop_of_the_run_before_does_not_explain_this_exit():
    # stopped, started again 20 seconds later, and then it crashed
    run_start, events = ENDED - timedelta(seconds=40), (event("stop_requested", -60), event("app_error"))

    assert read(state(exit_code=1, started_at=run_start.isoformat()), log(*events)).data["state"] == "crashed"
    # the platform knows only the last start, the history the one before
    again = state("restarting", 1, restart_count=1, started_at=(ENDED + timedelta(seconds=1)).isoformat())
    assert read(again, log(*events), metrics=Metrics({"worker": ENDED}, starts=(run_start,))).data["ended_as"] == "crashed"


@pytest.mark.parametrize(("logs", "why"), [
    ([], "not connected"),
    ([log(covers=frozenset({"app_error"}))], "not connected"),  # another log, which cannot show it
    ([log(error=PermissionError("journal"))], "not allowed to read"),
    ([log(error=ValueError("bad reply"))], "could not be read"),
    ([log(error=TimeoutError("slow"))], "could not be read"),
    ([log(complete_since=ENDED - timedelta(seconds=1))], "does not reach back far enough"),
    ([log(complete_since=None)], "no trace found"),
])
def test_a_branch_nobody_could_check_stays_open_and_is_never_ruled_out(logs, why):
    reading = read(state(exit_code=137), *logs)

    assert reading.data["state"] == "exited"
    assert {u.what: u.why for u in reading.unknown} == dict.fromkeys(HOST_EVENTS, why)
    assert reading.ruled_out == []
    [group] = reading.data["why_it_ended"]  # the model sees what is open and what would close it
    assert group["why"] == why and "host's log" in group["next"]


@pytest.mark.parametrize("over", [
    {"covers": frozenset({"force_killed", "out_of_memory", "host_out_of_memory"})},  # covers limits only what absence proves
    {"complete_since": None}, {"complete_since": ENDED + timedelta(seconds=5)},  # the log restarted after the exit
])
def test_an_event_that_was_returned_counts_whatever_the_log_covers(over):
    reading = read(state(exit_code=137), log(event("stop_requested"), **over))

    assert reading.data["state"] == "stopped"
    assert "kill_requested" not in reading.ruled_out


def test_a_host_log_that_cannot_show_requests_leaves_those_branches_open():
    reading = read(state(exit_code=0), log(covers=frozenset({"force_killed", "out_of_memory", "host_out_of_memory"})))

    assert (reading.data["state"], reading.ruled_out) == ("exited", [])
    assert {u.what for u in reading.unknown} == {"stop_requested", "kill_requested"}


def test_a_crash_is_not_proven_while_a_stop_request_could_not_be_checked():
    reading = read(state(exit_code=1), log(event("app_error"), covers=frozenset({"app_error"})))

    assert reading.data["state"] == "exited"
    assert reading.confirmed == {"exited": ENDED, "app_error": event("app_error").at}
    assert [(u.what, u.why) for u in reading.unknown] == [("stop_requested", "not connected"), ("kill_requested", "not connected")]


def test_several_logs_explain_an_exit_together():
    app = log(event("app_error"), covers=frozenset({"app_error"}))

    assert read(state(exit_code=1), log(covers=HOST_EVENTS), app).data["state"] == "crashed"
    # one that fails does not lose what the other shows
    assert read(state(exit_code=137), log(event("kill_requested"), covers=HOST_EVENTS), log(error=OSError("down"))).data["state"] == "killed"


def test_an_exit_without_a_trace_in_any_log_is_unknown_and_says_so():
    reading = read(state(exit_code=0), log())

    assert reading.ruled_out == ["stop_requested", "kill_requested"]
    assert [(u.what, u.why) for u in reading.unknown] == [("exited", "no trace found")]


def test_an_exit_without_a_time_cannot_be_looked_up():
    reading = read(state(exit_code=1, ended_at=None), log(event("app_error")))

    assert {u.why for u in reading.unknown if u.what != "began"} == {"not checked"}


@pytest.mark.parametrize("name", ["restarting", "running"])
@pytest.mark.parametrize(("events", "covers", "expected"), [
    (["out_of_memory"], EVERY_EVENT, "oom_killed"), (["app_error"], EVERY_EVENT, "crashed"), (["kill_requested"], EVERY_EVENT, "killed"),
    ([], EVERY_EVENT, "exited"), (["app_error"], frozenset({"app_error"}), "exited"),
])
def test_a_service_the_platform_started_again_is_only_called_crashed_when_proven(name, events, covers, expected):
    if name == "running" and expected == "crashed":
        expected = "exited"  # its exit code is gone, and it can log an error and then end with 0
    reading = read(state(name, 1 if name == "restarting" else None, restart_count=1), log(*map(event, events), covers=covers))

    assert reading.data["state"] == "restarting"
    assert reading.data["ended_as"] == expected
    assert list(reading.symptoms) == [expected, "restarted"]


@pytest.mark.parametrize("events", [["stop_requested"], ["stop_requested", "app_error"], ["stop_requested", "force_killed"]])
def test_a_requested_restart_does_not_explain_an_exit_after_which_the_platform_started_it_again(events):
    # the run that ended can be a later one, too short for the history to have seen it
    reading = read(state("running", None, restart_count=1), log(*map(event, events)))

    assert reading.data["ended_as"] == "exited"
    assert reading.unknown and not {*events} & {*reading.ruled_out}


def test_a_healthy_service_with_old_restarts_is_running_and_its_log_is_not_needed():
    reading = read(state("running", None, ALERT - timedelta(days=2), restart_count=10), log(error=PermissionError("journal")))

    assert (reading.data["state"], reading.symptoms, list(reading.confirmed), reading.unknown) == ("running", {}, ["running"], [])


@pytest.mark.parametrize(("name", "events", "expected"), [
    ("stopped", {"stop_requested": "09:23:29.716"}, "stopped"),
    ("stop_timed_out", {"stop_requested": "09:23:01.442", "force_killed": "09:23:11.274"}, "stopped"),
    ("killed_directly", {"kill_requested": "09:23:20.744"}, "killed"),
    ("out_of_memory", {"out_of_memory": "09:24:22.954"}, "oom_killed"),
    ("out_of_memory_restarted", {"out_of_memory": "09:23:37.139"}, "oom_killed"),  # the flag is false again
    ("stop_timed_out", {}, "exited"),
    ("killed_directly", {}, "exited"),
])
def test_recorded_exits_are_told_apart(name, events, expected):
    # times as in the recorded host log; turning its lines into events is an adapter's work
    file = Path(__file__).parent / "fixtures" / "host_logs" / f"{name}.json"
    recorded = json.loads(file.read_text(encoding="utf-8"))["state"]
    docker = DockerSource({"worker": "w"}, inspect=lambda _: [{"RestartCount": recorded["RestartCount"], "State": recorded}])
    host = log(*(LogEvent(kind=k, at=datetime.fromisoformat(f"2026-12-28T{at}+00:00")) for k, at in events.items()), covers=HOST_EVENTS)

    tools = build_infra_tools({"platform": docker, "log": host}, ALERT)
    reading = next(t for t in tools if t.name == "service_status").func(service="worker")

    assert (reading.data.get("ended_as") or reading.data["state"]) == expected


def test_log_events_counts_what_happened_and_shows_no_log_text():
    noisy = log(*(LogEvent(kind="app_error", at=ALERT - timedelta(seconds=i), detail="secret line") for i in range(500)), covers=frozenset({"app_error"}))
    tools = {t.name: t for t in build_infra_tools({"log": noisy}, ALERT)}

    reading = tools["log_events"].func(service="worker")

    assert list(tools) == ["log_events"]
    assert reading.data["events"] == {"app_error": {"count": 500, "last": ALERT.isoformat()}}
    assert "stop_requested" in reading.data["not_known"] and reading.data["did_not_happen"] == []
    assert reading.symptoms == {} and "secret" not in json.dumps(reading.data)


# --- through triage() ---

def finding(verdict, evidence=(), citations=()):
    return AIMessage(content=json.dumps(
        {"verdict": verdict, "evidence_ids": list(evidence), "citation_ids": list(citations), "rationale": "the model says so"}))


def tool_call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


def report_of(adapters, *replies, **config) -> TriageReport:
    alert = alert_from_text("orders are late").model_copy(update={"starts_at": ALERT})
    return triage([alert], TriageConfig(**config), model=scripted(*(replies or [done()])), adapters=adapters)


def two(worker, **more):
    """api runs (E1); worker is in this state (E2)."""
    return {"platform": Platform({"api": RUNNING, "worker": worker}), "metrics": Metrics({"worker": ENDED})} | more


def parts(report):
    w = report.without_root_cause
    return {(c.service, c.what) for c in w.confirmed}, {(r.service, r.what) for r in w.ruled_out}, {(u.service, u.what, u.why) for u in w.unknown}


@pytest.fixture
def runbooks(tmp_path):
    (tmp_path / "r.md").write_text("# Container ended\n\nThe container exited. Read its log.\n", encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "r.md", "Lam Do")
    return {"knowledge_base": KnowledgeSource(tmp_path / "kb.db")}


KNOWLEDGE = (tool_call("search_knowledge_base", query="container exited"), tool_call("read_document", section=1))


@pytest.mark.parametrize("hypothesis", ["worker exited", "worker crashed", "worker stopped", "worker killed", "worker down"])
def test_an_unexplained_exit_is_a_hypothesis_but_never_a_root_cause(runbooks, hypothesis):
    # the Knowledge Specialist is asked first and agrees: documentation does not make up for the missing proof
    report = report_of(two(state(exit_code=137), **runbooks), ask("knowledge", hypothesis, "c1"), *KNOWLEDGE, finding("supported", ["E2"], ["C1"]),
                       ask("infra", hypothesis, "c2"), finding("supported", ["E2"]), done())

    assert (report.root_cause, report.verdict) == (None, "inconclusive")
    assert "passed" not in {g.label for g in report.gate}


def test_a_restart_without_proof_of_why_is_never_a_root_cause(runbooks):
    sources = {"platform": Platform({"worker": RUNNING}), "metrics": Metrics({}, starts=(ENDED,)), **runbooks}
    report = report_of(sources, ask("infra", "worker restarted", "c1"), tool_call("restart_count", service="worker"),
                       finding("supported", ["E2"]), *KNOWLEDGE, finding("supported", ["E2"], ["C1"]), done())

    assert report.root_cause is None
    assert [g.label for g in report.gate] == ["suspected, why it ended is not proven"]
    assert ("worker", "restarted") in parts(report)[0]


@pytest.mark.parametrize(("worker", "events", "root_cause"), [
    (state(exit_code=0), ["stop_requested"], "worker stopped"),
    (state(exit_code=137), ["stop_requested", "force_killed"], "worker stopped"),
    (state(exit_code=137), ["kill_requested"], "worker killed"),
    (state(exit_code=137), ["out_of_memory"], "worker oom_killed"),
    (state(exit_code=1), ["app_error"], "worker crashed"),
    (state("restarting", 1, restart_count=1), ["app_error"], "worker crashed"),
])
def test_a_proven_exit_is_a_root_cause(runbooks, worker, events, root_cause):
    report = report_of(two(worker, log=log(*map(event, events)), **runbooks), ask("infra", "worker exited", "c1"), finding("supported", ["E2"]),
                       *KNOWLEDGE, finding("supported", ["E2"], ["C1"]))

    assert (report.root_cause, report.without_root_cause) == (root_cause, None)


def test_the_three_parts_when_the_hosts_log_is_missing():
    report = report_of(two(state(exit_code=137), app_log=log(covers=frozenset({"app_error"}))))

    confirmed, ruled_out, unknown = parts(report)
    assert confirmed == {("api", "running"), ("worker", "exited")}
    assert ruled_out == set()
    assert unknown == {("worker", k, "not connected") for k in HOST_EVENTS}
    [exited] = [c for c in report.without_root_cause.confirmed if c.what == "exited"]
    assert (exited.at, exited.evidence_id) == (ENDED, "E2")


def test_the_three_parts_when_the_history_is_missing():
    sources = two(state(exit_code=0), log=log(event("stop_requested"), covers=HOST_EVENTS))
    del sources["metrics"]
    report = report_of(sources, ask("infra", "worker stopped", "c1"), finding("supported", ["E2"]), done())

    confirmed, ruled_out, unknown = parts(report)
    assert confirmed == {("api", "running"), ("worker", "stopped"), ("worker", "stop_requested")}
    assert ruled_out == {("worker", "kill_requested")}
    assert unknown == {("worker", "began", "not connected")}


def test_healthy_services_are_confirmed_running_and_nothing_is_unknown():
    report = report_of({"platform": Platform({"api": RUNNING, "worker": RUNNING}), "metrics": Metrics({})})

    assert parts(report) == ({("api", "running"), ("worker", "running")}, set(), set())
    assert all(c.at for c in report.without_root_cause.confirmed)


@pytest.mark.parametrize(("adapters", "replies", "config", "stop_reason", "unknown"), [
    ({}, [], {}, "no_verifiable_source", {("the service of the Alert", "running", "not connected")}),
    ({"platform": Platform({"api": RUNNING})}, [], {"time_limit_s": 0}, "time_limit", {("api", "running", "not checked")}),
    ({"platform": Platform({"api": PermissionError("no")})}, [done()], {}, "supervisor_done", {("api", "running", "not allowed to read")}),
    ({"platform": Platform({"api": ValueError("no")})}, [AIMessage(content="")] * 3, {}, "supervisor_failed", {("api", "running", "could not be read")}),
    ({"log": log()}, [done()], {}, "supervisor_done", {("worker", "running", "not connected")}),
])
def test_every_report_without_a_root_cause_has_the_three_parts(adapters, replies, config, stop_reason, unknown):
    report = triage([alert_from_text("down")], TriageConfig(**config), model=scripted(*replies), adapters=adapters)

    assert report.stop_reason == stop_reason
    assert parts(report) == (set(), set(), unknown)


def test_a_log_that_fails_on_the_second_read_does_not_reopen_what_the_first_one_closed():
    host = log(event("kill_requested"), covers=HOST_EVENTS)
    real, reads = host.log_events, []

    def once(*args):
        reads.append(1)
        if len(reads) > 1:
            raise ValueError("log rotated")
        return real(*args)

    host.log_events = once
    report = report_of(two(state(exit_code=137), log=host), ask("infra", "worker killed", "c1"), tool_call("service_status", service="worker"),
                       finding("inconclusive"), done())

    assert ("worker", "killed") in parts(report)[0] and parts(report)[2] == set()
    assert report.model_problems == ["source failed: log worker: could not be read: log rotated"]


def test_only_connected_sources_that_never_answered_are_named():
    report = report_of(two(state(exit_code=137), log=log(error=PermissionError("journal")), other=log()))

    assert report.sources_not_checked == ["knowledge_base", "log"]
    assert report.model_problems == ["log worker: not allowed to read: journal"]  # a setting: running again does not mend it


def test_an_older_failure_of_another_service_is_reported_as_older():
    old = ALERT - timedelta(minutes=90)
    stops = FakeLogSource({"api": [event("stop_requested")], "worker": [LogEvent(kind="stop_requested", at=old - timedelta(seconds=1))]})
    report = report_of({"platform": Platform({"api": state(), "worker": state(ended_at=old)}), "metrics": Metrics({"api": ENDED, "worker": old}), "log": stops})

    assert f"## Not new at the Alert\n\n- worker: stopped, long before the Alert, at {old.isoformat()} (E2)\n\n" in report.to_markdown()


def test_the_models_own_words_are_only_in_the_section_marked_as_unverified():
    said = AIMessage(content='{"hypothesis": null, "next_checks": ["ask the intern"]}')
    report = report_of(two(RUNNING), ask("infra", "worker disk is full", "c1"), finding("inconclusive"), said)

    code, model = report.to_markdown().split("## Unverified: the model's own words")
    for words in ("disk is full", "the model says so", "ask the intern"):
        assert words in model and words not in code


def test_an_unexplained_exit_fits_the_context_of_a_small_model():
    report = report_of(two(state(exit_code=137), log=log(error=PermissionError("journal"))))

    assert len(json.dumps(compact_evidence(report.evidence[1:]))) < 800


def test_the_service_that_failed_first_is_checked_without_the_supervisor_asking(runbooks):
    stopped = ENDED - timedelta(seconds=60)
    logs = FakeLogSource({"worker": [event("app_error")], "redis": [event("stop_requested", -60.2)]}, covers=EVERY_EVENT)
    sources = {"platform": Platform({"worker": state(exit_code=1), "redis": state(ended_at=stopped)}), "log": logs,
               "metrics": Metrics({"worker": ENDED, "redis": stopped}, services={"worker": "w", "redis": "r"}), **runbooks}

    report = report_of(sources, ask("infra", "worker crashed", "c1"), finding("supported", ["E1"]), finding("supported", ["E2"]),
                       *KNOWLEDGE, finding("supported", ["E2"], ["C1"]), depends_on={"worker": ["redis"]})

    assert (report.root_cause, report.stop_reason) == ("redis stopped", "gate_passed")
    assert [(f.specialist, f.hypothesis) for f in report.findings] == [("infra", "worker crashed"), ("infra", "redis stopped"), ("knowledge", "redis stopped")]


def test_a_service_started_again_during_the_triage_is_still_reported_as_crashed():
    crashed, running = (next(e for e in report_of(two(s, log=log(event("app_error")))).evidence if e.args["service"] == "worker")
                        for s in (state(exit_code=1), state("running", None)))

    confirmed = without_root_cause([crashed, running.model_copy(update={"id": "E3"})], {}).confirmed

    assert {(c.what, c.evidence_id) for c in confirmed} >= {("crashed", "E2"), ("running", "E3")}


def test_what_the_checked_service_depends_on_is_checked_too(runbooks):
    services = {"api": 0, "worker": -30, "redis": -60}  # each needs the next one, which failed before it
    ends = {name: ENDED + timedelta(seconds=s) for name, s in services.items()}
    logs = FakeLogSource({"api": [event("app_error")], "worker": [event("app_error", -30.5)], "redis": [event("stop_requested", -60.2)]}, covers=EVERY_EVENT)
    sources = {"platform": Platform({name: state(exit_code=int(name != "redis"), ended_at=at) for name, at in ends.items()}), "log": logs,
               "metrics": Metrics(ends, services={name: name for name in services}), **runbooks}

    report = report_of(sources, ask("infra", "api crashed", "c1"), *(finding("supported", [e]) for e in ("E1", "E2", "E3")),
                       *KNOWLEDGE, finding("supported", ["E3"], ["C1"]), depends_on={"api": ["worker"], "worker": ["redis"]})

    assert (report.root_cause, report.stop_reason) == ("redis stopped", "gate_passed")


@pytest.mark.parametrize(("kind", "code", "expected"), [("app_error", 1, "exited"), ("out_of_memory", 1, "crashed"), ("out_of_memory", 137, "exited")])
def test_a_line_that_is_not_clear_proves_nothing_and_rules_nothing_out(kind, code, expected):
    at = ENDED - timedelta(seconds=1)
    events = [LogEvent(kind="app_error", at=at)] if kind != "app_error" else []
    answer = LogAnswer(EVERY_EVENT, events, ENDED - timedelta(hours=1), unclear=[LogEvent(kind=kind, at=at)])

    ending = why_ended(ENDED, None, code, False, [answer])

    assert ending.state == expected
    if expected == "exited":
        assert (kind in ending.ruled_out, ending.unknown[kind]) == (False, "holds a line that is not clear")
