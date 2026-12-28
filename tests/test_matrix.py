"""Running the stress matrix (issue #32): one Fault, many triages. The Sandbox, its clock and the model are stand-ins."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_logs import FakeLogSource
from fake_model import done, scripted

from sre_agent import evaluate, infra
from sre_agent.infra import HistorySource, LogSource, ServiceState, StateSource
from sre_agent.onset import History
from sre_agent.report import LogEvent, TriageReport
from sre_agent.scoring import AnswerKey, Fault, Situation
from sre_agent.triage import TriageConfig

ROOT = Path(__file__).parent.parent
KEY = AnswerKey.model_validate({"root_cause": {"service": "api", "state": "stopped"},
                                "required_evidence": [{"tool": "service_status", "service": "api", "symptom": "stopped"}]})
API, WORKER = Fault(target="fault-api-stopped", service="api"), Fault(target="fault-worker-stopped", service="worker")


class World:
    """What the two sources read, driven by the make targets the harness calls."""

    def __init__(self):
        self.offset = timedelta()  # sleeping moves the clock
        self.calls: list[str] = []
        self.ended: dict[str, datetime] = {}
        self.outages: list[tuple[str, datetime, datetime]] = []
        self.fails: set[str] = set()
        self.host = FakeLogSource({"api": [], "worker": []})

    def now(self):
        return datetime.now(UTC) + self.offset

    def sleep(self, seconds):
        self.offset += timedelta(seconds=seconds)

    def make(self, target):
        self.calls.append(target)
        if target in self.fails:
            raise evaluate.EnvironmentFailure(f"make {target} failed")
        if target == "heal":
            self.outages += [(service, at, self.now()) for service, at in self.ended.items()]
            self.ended = {}
        else:
            service = target.split("-")[1]
            self.ended[service] = self.now()
            self.host.events[service].append(LogEvent(kind="stop_requested", at=self.ended[service]))


class States:
    specialist = "infra"

    def __init__(self, world):
        self.world, self.services = world, {"api": "api", "worker": "worker"}

    def status(self, service):
        at = self.world.ended.get(service)
        return ServiceState("stopped" if at else "running", 0 if at else None, False, "healthy", 0, at.isoformat() if at else None, {})


class Histories:
    specialist = "infra"

    def __init__(self, world):
        self.world, self.services = world, {"api": "api", "worker": "worker"}

    def history(self, service, start, end):
        outages = [(a, b) for s, a, b in self.world.outages if s == service] + [(a, end) for s, a in self.world.ended.items() if s == service]
        samples = [start + timedelta(seconds=5 * i) for i in range(int((end - start).total_seconds() / 5) + 1)]
        up = [(t, not any(a <= t <= b for a, b in outages)) for t in samples]
        return History(up, [start - timedelta(days=1), *(b for _, b in outages if start < b < end)]), {}


@pytest.fixture
def world(monkeypatch):
    w = World()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return w.now()

    monkeypatch.setattr(evaluate, "make", w.make)
    monkeypatch.setattr(evaluate.time, "sleep", w.sleep)
    monkeypatch.setattr(evaluate, "datetime", Clock)
    monkeypatch.setattr(infra, "datetime", Clock)
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: True)
    return w


@pytest.fixture
def adapters(world):
    return {"docker": States(world), "prometheus": Histories(world), "host": world.host,
            "app": FakeLogSource({"api": [], "worker": []}, covers=frozenset({"app_error"}))}


def situation(id="1-api", number=1, runs=3, fault=API, **over):
    alerts = [{"labels": {"alertname": f"A{n}"}, "annotations": {}} for n in range(1, runs + 1)]
    return Situation(**{"id": id, "number": number, "runs": runs, "fault": fault, "earlier_fault": None, "lookback_min": None, "without": None,
                        "alerts": alerts, "answer": KEY} | over)


@pytest.fixture
def triages(monkeypatch, world):
    """Every triage the harness asked for, in seen; after(n) runs at the end of the n-th one."""
    log = SimpleNamespace(seen=[], after=lambda n: None)

    def triage(alerts, config, *, model, adapters):
        log.seen.append({"title": alerts[0].title, "starts_at": alerts[0].starts_at, "config": config, "adapters": set(adapters), "at": world.now()})
        world.sleep(20)
        log.after(len(log.seen))
        return TriageReport(alert_titles=[alerts[0].title], verdict="inconclusive", stop_reason="supervisor_done")

    monkeypatch.setattr(evaluate, "triage", triage)
    return log


def traced():
    return evaluate.Traced(lambda run_id: nullcontext(), [])


def start(situations, adapters, data=None, trace=None, saved=None, config=None, **over):
    data = data if data is not None else {"eval_id": "e1", "injections": [], "runs": []}
    save = (lambda d: saved.append(len(d["runs"]))) if saved is not None else lambda d: None
    interrupted = evaluate.run_matrix(situations, data, save, config=config or TriageConfig(), model=scripted(done()), adapters=adapters,
                                      trace=trace or traced(), **over)
    return data, interrupted


def test_a_fault_is_injected_once_and_every_alert_is_triaged_at_the_same_start_time(world, adapters, triages):
    saved = []

    data, interrupted = start([situation()], adapters, saved=saved)

    assert world.calls == ["fault-api-stopped", "heal"]
    assert [t["title"] for t in triages.seen] == ["A1", "A2", "A3"]
    assert {t["starts_at"].isoformat() for t in triages.seen} == {data["injections"][0]["alert_started_at"]}
    assert [r["run_id"] for r in data["runs"]] == ["e1-1-api-1", "e1-1-api-2", "e1-1-api-3"]
    assert saved == [1, 2, 3, 3]  # after every run, and once healed
    assert not interrupted


def test_the_first_triage_waits_until_the_tools_see_all_they_ever_will(world, adapters, triages):
    start([situation()], adapters)

    first = triages.seen[0]
    assert first["at"] - first["starts_at"] >= timedelta(seconds=75)


def test_fifty_slow_triages_are_still_the_same_situation(world, adapters, triages):
    data, _ = start([situation(runs=50)], adapters)

    assert triages.seen[-1]["at"] - triages.seen[0]["at"] > timedelta(minutes=16)  # longer than same_incident_gap_min
    assert {r["result"] for r in data["runs"]} == {"inconclusive"}
    assert world.calls == ["fault-api-stopped", "heal"]


def test_what_one_situation_leaves_behind_is_out_of_reach_of_the_next(world, adapters, triages):
    data, _ = start([situation(runs=1), situation("3-worker", 3, 1, WORKER)], adapters)

    [first, second] = [datetime.fromisoformat(i["alert_started_at"]) for i in data["injections"]]
    [(_, _, healed_at), *_] = world.outages
    assert second - healed_at > timedelta(minutes=15)
    assert data["injections"][1]["readings"]["restart_count api"]["symptoms"] == {}
    assert first < healed_at


def test_short_waits_are_for_faults_only_the_healthy_situation_still_needs_a_quiet_sandbox(world, adapters, triages):
    data, _ = start([situation(runs=1), situation("3-worker", 3, 1, WORKER), situation("2-healthy", 2, 1, None)], adapters, short_waits=True)

    starts = [datetime.fromisoformat(i["alert_started_at"]) for i in data["injections"]]
    assert starts[1] - world.outages[0][2] < timedelta(minutes=4)
    assert starts[2] - world.outages[1][2] > timedelta(minutes=15)


def test_a_healthy_situation_injects_nothing(world, adapters, triages):
    start([situation("2-healthy", 2, 2, None)], adapters)

    assert world.calls == ["heal"]


def test_an_earlier_fault_is_older_than_the_shorter_lookback_when_the_other_follows(world, adapters, triages):
    s = situation("4-two", 4, 2, API, earlier_fault=WORKER, lookback_min=5)

    data, _ = start([s], adapters, config=TriageConfig(onset={"lookback_min": 60, "worker": {"lookback_min": 30}}))

    assert world.calls == ["fault-worker-stopped", "fault-api-stopped", "heal"]
    readings = data["injections"][0]["readings"]
    assert readings["service_status worker"]["symptoms"] == {"stopped": "long before the Alert"}
    assert readings["service_status api"]["symptoms"] == {"stopped": "new"}
    assert triages.seen[0]["config"].onset == {"lookback_min": 5, "worker": {"lookback_min": 5}}


@pytest.mark.parametrize(("without", "left"), [
    (None, {"docker", "prometheus", "host", "app"}), ("history", {"docker", "host", "app"}), ("host_logs", {"docker", "prometheus", "app"})])
def test_a_missing_source_is_missing_for_the_assistant_only(world, adapters, triages, without, left):
    data, _ = start([situation(runs=1, without=without)], adapters)

    assert triages.seen[0]["adapters"] == left
    assert data["runs"][0]["result"] == "inconclusive"  # the harness itself could still see that the Sandbox was healthy


def test_a_situation_about_a_missing_source_needs_one_to_take_away(adapters):
    with pytest.raises(ValueError, match="host_logs"):
        evaluate.without_sources({"docker": adapters["docker"], "app": adapters["app"]}, "host_logs")


def test_a_fault_that_ends_is_rerun_with_the_same_alert_and_stays_in_the_file(world, adapters, triages):
    triages.after = lambda n: world.ended.clear() if n == 2 else None

    data, _ = start([situation()], adapters)

    assert [(r["run_id"], r["result"]) for r in data["runs"]] == [
        ("e1-1-api-1", "inconclusive"), ("e1-1-api-2", "invalid"), ("e1-1-api-2-again1", "inconclusive"), ("e1-1-api-3", "inconclusive")]
    assert data["runs"][1]["would_have_been"] == "inconclusive"
    assert "did not last" in data["runs"][1]["reason"]
    assert world.calls == ["fault-api-stopped", "heal"] * 2


@pytest.mark.parametrize("change", [
    lambda a: a["host"].events["api"].clear(),  # the log lost its oldest lines
    lambda a: setattr(a["host"], "complete_since", None),
    lambda a: setattr(a["host"], "error", PermissionError("denied")),
])
def test_a_reading_that_changes_between_two_triages_is_no_longer_the_same_situation(world, adapters, triages, change):
    triages.after = lambda n: change(adapters) if n == 2 else None

    data, _ = start([situation(runs=2)], adapters)

    assert [r["result"] for r in data["runs"]] == ["inconclusive", "invalid", "inconclusive"]
    assert "no longer the same situation" in data["runs"][1]["reason"]
    assert "host api" in data["runs"][1]["reason"]


def test_after_three_reruns_a_situation_is_given_up_and_the_others_go_on(world, adapters, triages):
    world.fails = {"fault-api-stopped"}

    data, interrupted = start([situation("6b", 6), situation("6a", 6, 2, WORKER), situation("3-worker", 3, 1, WORKER)], adapters)

    # the limit is for the situation, so its other half has nothing left either
    assert [(r["situation_id"], r["result"]) for r in data["runs"]] == [("6b", "invalid")] * 4 + [("3-worker", "inconclusive")]
    assert not interrupted
    assert world.calls.count("heal") == 5


def test_an_outage_before_a_triage_stops_the_eval_and_uses_up_nothing(world, adapters, triages, monkeypatch):
    def docker_gone(n):
        if n == 2:
            monkeypatch.setattr(States, "status", gone)

    def gone(self, service):
        raise OSError("Docker does not answer")

    triages.after = docker_gone
    status = States.status
    situations = [situation(), situation("5-api", 5)]
    data, interrupted = start(situations, adapters)

    # the triage it broke is the one failure; no other situation was touched
    assert ([(r["situation_id"], r["result"]) for r in data["runs"]], interrupted) == ([("1-api", "inconclusive"), ("1-api", "invalid")], True)

    monkeypatch.setattr(States, "status", status)
    world.make("heal")
    data, interrupted = start(situations, adapters, data)

    assert ([r["result"] for r in data["runs"]].count("inconclusive"), interrupted) == (6, False)


def test_a_crash_of_the_assistant_is_a_miss_and_not_rerun(world, adapters, triages):
    def crash(n):
        raise RuntimeError("boom")

    triages.after = crash

    data, _ = start([situation()], adapters)

    assert [r["result"] for r in data["runs"]] == ["inconclusive"] * 3
    assert "boom" in data["runs"][0]["reason"]


def test_a_run_without_its_complete_trace_does_not_count_and_is_rerun(world, adapters, triages):
    failed_exports = []
    triages.after = lambda n: failed_exports.append("FAILURE") if n == 1 else None

    data, interrupted = start([situation(runs=1)], adapters, trace=evaluate.Traced(lambda run_id: nullcontext(), failed_exports))

    assert [r["result"] for r in data["runs"]] == ["invalid", "inconclusive"]
    assert "trace" in data["runs"][0]["reason"]
    assert not interrupted


def test_without_phoenix_the_eval_stops_and_can_be_continued(world, adapters, triages, monkeypatch):
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: len(triages.seen) != 2)

    data, interrupted = start([situation()], adapters)

    assert ([r["result"] for r in data["runs"]], interrupted) == (["inconclusive", "invalid"], True)
    assert world.calls[-1] == "heal"

    for _ in range(4):  # Phoenix going away is not a failure of the Sandbox, however often
        monkeypatch.setattr(evaluate, "phoenix_answers", lambda: False)
        data, interrupted = start([situation()], adapters, data, trace=evaluate.Traced(lambda run_id: nullcontext(), ["FAILURE"]))
        assert interrupted
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: True)
    data, interrupted = start([situation()], adapters, data)
    assert ([r["result"] for r in data["runs"]].count("inconclusive"), interrupted) == (3, False)


def test_an_interrupted_eval_goes_on_with_the_missing_runs(world, adapters, triages):
    def interrupt(n):
        if n == 2:
            raise KeyboardInterrupt

    triages.after = interrupt
    data, interrupted = start([situation()], adapters)
    assert ([r["alert_number"] for r in data["runs"]], interrupted, world.calls[-1]) == ([1], True, "heal")

    data, interrupted = start([situation()], adapters, json.loads(json.dumps(data)))

    assert ([r["alert_number"] for r in data["runs"]], interrupted) == ([1, 2, 3], False)
    assert [t["title"] for t in triages.seen] == ["A1", "A2", "A2", "A3"]


def run_entry(result, seconds=10.0, number=1, **over):
    return {"result": result, "situation": number, "situation_id": f"{number}-x", "triage_duration_s": seconds, "model_calls_s": [1.0, 2.0],
            "tool_calls_s": {"service_status": [0.1]}, "tool_calls": {"asked": 1, "failed": 1, "repeated": 0}, "tokens": {"input": 100, "output": 10},
            "steps": 2, "report": {"model_problems": ["x"]}} | over


def summary(runs, situations, **identity):
    data = {"eval_id": "e1", "identity": {"dirty": False, "short_waits": False, "runs_limit": None, "alerts": "exam"} | identity, "injections": [], "runs": runs}
    return evaluate.summarize(data, situations, interrupted=False)


def test_the_summary_measures_counted_runs_only():
    runs = [run_entry("pass", n) for n in range(1, 10)] + [run_entry("invalid", 999.0), run_entry("inconclusive", 10, report=None, steps=None, tokens=None)]

    data = summary(runs, [situation(runs=10)])

    assert data["performance"]["triage_s"] == {"n": 10, "p50": 5, "p95": 10, "p99": 10}
    assert data["performance"]["model_call_s"] == {"n": 20, "p50": 1.0, "p95": 2.0, "p99": 2.0}
    assert data["performance"]["tool_call_s"] == {"service_status": {"n": 10, "p50": 0.1, "p95": 0.1, "p99": 0.1}}
    assert data["performance"]["tokens_input"] == {"n": 9, "p50": 100, "p95": 100}
    assert data["performance"]["steps"]["n"] == 9
    assert data["performance"]["errors"] == {"n": 10, "p50": 2, "p95": 2}
    assert data["situations"]["1"] == {"runs_needed": 10, "counted": 10, "counts": {"pass": 9, "inconclusive": 1}, "sandbox_failures": 1, "explain_from_traces": False}
    assert data["criteria"] == {"passes": 9, "passes_needed": 9, "not_trustworthy": 0, "met_apart_from_citations": True}
    assert data["publishable"]


@pytest.mark.parametrize("identity", [{"dirty": True}, {"short_waits": True}, {"runs_limit": 1}, {"alerts": "development"}])
def test_only_a_clean_and_whole_exam_is_publishable(identity):
    assert not summary([run_entry("pass")], [situation(runs=1)], **identity)["publishable"]


def test_one_untrustworthy_conclusion_or_a_missing_run_fails_the_criteria():
    passes = [run_entry("pass")] * 9

    def met(runs):
        return summary(runs, [situation(runs=10)])["criteria"]["met_apart_from_citations"]

    assert met([*passes, run_entry("inconclusive")])
    assert not met([*passes, run_entry("not_trustworthy")])
    assert not met(passes)
    weak = summary([run_entry("pass")] * 7 + [run_entry("inconclusive")] * 3, [situation(runs=10)])
    assert weak["situations"]["1"]["explain_from_traces"]


def test_results_are_replaced_as_a_whole_also_while_windows_has_the_file_open(monkeypatch, tmp_path):
    file, real, tries = tmp_path / "e.json", evaluate.os.replace, []

    def busy(source, target):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("in use")
        real(source, target)

    monkeypatch.setattr(evaluate.os, "replace", busy)
    monkeypatch.setattr(evaluate.time, "sleep", lambda seconds: None)

    evaluate.save_results(file, {"a": "ă"})

    assert json.loads(file.read_text(encoding="utf-8")) == {"a": "ă"}
    assert [f.name for f in tmp_path.iterdir()] == ["e.json"]


@pytest.fixture
def main(world, adapters, triages, monkeypatch, tmp_path):
    monkeypatch.chdir(ROOT)
    for stream in (evaluate.sys.stdout, evaluate.sys.stderr):
        monkeypatch.setattr(stream, "reconfigure", lambda **kw: None, raising=False)
    monkeypatch.setattr(evaluate, "build_adapters", lambda sources: dict(adapters))
    monkeypatch.setattr(evaluate, "build_chat_model", lambda cfg: scripted(done()))
    monkeypatch.setattr(evaluate, "load_matrix", lambda *a, **k: [situation(runs=2)])
    monkeypatch.setattr(evaluate, "_phoenix_trace", traced)
    monkeypatch.setattr(evaluate, "OUT", tmp_path)
    return lambda *args: evaluate.main(["--matrix", "--clean", "--commit", "abc", *args])


def test_an_eval_is_continued_only_with_the_same_code_and_settings(main, triages, tmp_path, monkeypatch):
    def interrupt(n):
        if n == 2:
            raise KeyboardInterrupt

    triages.after = interrupt
    with pytest.raises(SystemExit) as ended:
        main()
    [file] = tmp_path.glob("*.json")
    [db] = tmp_path.glob("*.db")
    before = db.stat().st_mtime_ns
    eval_id = file.stem.removeprefix("matrix-")
    assert (ended.value.code, json.loads(file.read_text(encoding="utf-8"))["interrupted"]) == (130, True)

    with pytest.raises(SystemExit, match="not the same: commit"):
        main("--continue", eval_id, "--commit", "def")
    with pytest.raises(SystemExit, match="not the same: alerts"):
        main("--continue", eval_id, "--alerts", "exam")
    monkeypatch.setattr(evaluate, "triage_config", lambda cfg: TriageConfig(supervisor_prompt="another"))
    with pytest.raises(SystemExit, match="not the same: prompt_sha256"):
        main("--continue", eval_id)
    assert len(json.loads(file.read_text(encoding="utf-8"))["runs"]) == 1
    assert db.stat().st_mtime_ns == before  # a refusal leaves the eval's own Knowledge Base alone


def test_a_continued_eval_ends_in_the_same_file(main, triages, tmp_path):
    def interrupt(n):
        if n == 2:
            raise KeyboardInterrupt

    triages.after = interrupt
    with pytest.raises(SystemExit):
        main()
    [file] = tmp_path.glob("*.json")

    main("--continue", file.stem.removeprefix("matrix-"))

    data = json.loads(file.read_text(encoding="utf-8"))
    assert (len(data["runs"]), data["complete"], data["interrupted"]) == (2, True, False)
    assert list(tmp_path.glob("*.json")) == [file]


def test_a_model_that_does_not_answer_uses_up_no_alert(main, world, monkeypatch):
    monkeypatch.setattr(evaluate, "build_chat_model", lambda cfg: scripted())

    with pytest.raises(SystemExit, match="model does not answer"):
        main()
    assert world.calls == []


def test_the_matrix_does_not_run_without_phoenix(main, world, monkeypatch):
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: False)

    with pytest.raises(SystemExit, match="Phoenix"):
        main()
    with pytest.raises(SystemExit):
        main("--no-trace")
    assert world.calls == []


def test_the_fakes_are_one_kind_of_source_each(adapters):
    kinds = {name: [k for k in (StateSource, HistorySource, LogSource) if isinstance(a, k)] for name, a in adapters.items()}

    assert kinds == {"docker": [StateSource], "prometheus": [HistorySource], "host": [LogSource], "app": [LogSource]}
