"""The eval harness: Faults, healing, invalid runs and what is recorded. The Sandbox and the model are stand-ins."""

import io
import json
import re
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_model import ask, done, scripted
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from sre_agent import evaluate
from sre_agent.infra import LogRead, ServiceState
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.onset import History
from sre_agent.report import HOST_EVENTS, LogEvent
from sre_agent.scoring import load_scenarios
from sre_agent.triage import TriageConfig

ROOT = Path(__file__).parent.parent


class Sandbox:
    """Containers and their history, driven by the make targets the harness calls."""

    specialist = "infra"
    covers = HOST_EVENTS

    def __init__(self):
        self.services = {"api": "api", "worker": "worker"}
        self.stopped_at: datetime | None = None
        self.calls: list[str] = []
        self.restarts: list[datetime] = []
        self.clock_offset = timedelta(seconds=-4)  # seen on the owner's PC: Docker's clock ran behind
        self.fault_works, self.fails, self.healthy = True, set(), True

    def make(self, target):
        self.calls.append(target)
        if target in self.fails:
            raise evaluate.EnvironmentFailure(f"make {target} failed: Entering directory 'C:/Users/someone'")
        if target == "heal":
            self.stopped_at = None
        elif self.fault_works:
            self.stopped_at = datetime.now(UTC) + self.clock_offset

    def status(self, service):
        down = service == "api" and self.stopped_at
        return ServiceState(state="stopped" if down else "running", exit_code=0 if down else None, oom_killed=False, health="healthy",
                            restart_count=0, ended_at=self.stopped_at.isoformat() if down else None, raw={})

    def history(self, service, start, end):
        samples = [start + timedelta(seconds=5 * i) for i in range(int((end - start).total_seconds() / 5) + 1)]
        down = self.stopped_at if service == "api" else None
        return History([(t, self.healthy and not (down and t >= down)) for t in samples],
                       [start - timedelta(days=1), *(r for r in self.restarts if service == "api" and start < r <= end)]), {}

    def log_events(self, service, start, end):
        """The host's log: the Fault asked the api to stop."""
        stops = [self.stopped_at] if service == "api" and self.stopped_at else []
        return LogRead([LogEvent(kind="stop_requested", at=at) for at in stops if start <= at <= end], start, {})


@pytest.fixture
def sandbox(monkeypatch):
    s = Sandbox()
    monkeypatch.setattr(evaluate, "make", s.make)
    monkeypatch.setattr(evaluate.time, "sleep", lambda seconds: None)
    return s


@pytest.fixture
def scenarios():
    return load_scenarios(ROOT / "scenarios", services={"api", "worker"}, tools={"service_status"})


def finding(verdict, evidence=(), citations=()):
    return AIMessage(content=json.dumps({"verdict": verdict, "evidence_ids": list(evidence), "citation_ids": list(citations), "rationale": ""}))


def call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


GOOD_RUN = (ask("infra", "api stopped", "c1"), finding("supported", ["E1"]), call("search_knowledge_base", query="container stopped"),
            call("read_document", section=1), finding("supported", ["E1"], ["C1"]))


def run(sandbox, scenarios, model=None, runs=1, **over):
    return evaluate.evaluate(scenarios, **{"eval_id": "e1", "runs": runs, "config": TriageConfig(), "model": model or scripted(*GOOD_RUN * runs),
                                           "adapters": {"docker": sandbox}} | over)


def raising(error):
    def triage(*args, **kwargs):
        raise error

    return triage


def test_a_right_root_cause_passes_and_the_alert_starts_when_the_fault_happened(sandbox, scenarios, tmp_path):
    (tmp_path / "r.md").write_text("# Service stopped\n\nThe container is stopped.\n", encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "r.md", reviewer="Lam Do")

    runs, interrupted = run(sandbox, scenarios, adapters={"docker": sandbox, "knowledge_base": KnowledgeSource(tmp_path / "kb.db")}, runs=2)

    assert [(r["run_id"], r["result"]) for r in runs] == [("e1-infra-outage-api-stopped-1", "pass"), ("e1-infra-outage-api-stopped-2", "pass")]
    assert not interrupted
    assert sandbox.calls == ["fault-api-stopped", "heal"] * 2
    [r, _] = runs
    [api] = [e for e in r["report"]["evidence"] if e["args"] == {"service": "api"}]
    assert datetime.fromisoformat(r["alert_started_at"]) == datetime.fromisoformat(api["data"]["finished_at"])  # Docker's clock, as in the Evidence
    assert -6 < r["fault_minus_pc_clock_s"] < -3
    assert (r["steps"], r["tool_calls"], r["tokens"]) == (2, {"asked": 2, "failed": 0, "repeated": 0}, None)
    assert r["triage_duration_s"] >= 0


@pytest.mark.parametrize("target", ["fault-api-stopped", "triage"])
def test_ctrl_c_still_heals_and_keeps_the_finished_runs(sandbox, scenarios, monkeypatch, target):
    ended = []

    def second_time(*args):
        ended.append(1)
        if len(ended) == 2:
            raise KeyboardInterrupt

    real_make, real_triage = evaluate.make, evaluate.triage
    monkeypatch.setattr(evaluate, "make", lambda t: (real_make(t), second_time() if t == target else None))
    monkeypatch.setattr(evaluate, "triage", lambda *a, **k: (second_time() if target == "triage" else None, real_triage(*a, **k))[1])

    runs, interrupted = run(sandbox, scenarios, model=scripted(*[AIMessage(content="")] * 9), runs=3)

    assert interrupted
    assert len(runs) == 1
    assert sandbox.calls == ["fault-api-stopped", "heal"] * 2
    assert sandbox.stopped_at is None


def test_a_dead_model_or_a_crash_is_the_assistants_failure_and_the_sandbox_is_healed(sandbox, scenarios, monkeypatch):
    monkeypatch.setattr(evaluate, "triage", raising(RuntimeError("boom")))

    [r], _ = run(sandbox, scenarios)

    assert (r["result"], r["report"]) == ("inconclusive", None)
    assert "boom" in r["reason"]
    assert sandbox.calls[-1] == "heal"


@pytest.mark.parametrize(("broken", "reason"), [
    ({"fault_works": False}, "did not take"),
    ({"fails": {"fault-api-stopped"}}, "make fault-api-stopped failed"),
    ({"healthy": False}, "not healthy"),
    ({"clock_offset": timedelta(minutes=-5)}, "clock"),
])
def test_a_failure_of_the_environment_is_invalid_and_not_triaged(sandbox, scenarios, monkeypatch, broken, reason):
    vars(sandbox).update(broken)
    monkeypatch.setattr(evaluate, "triage", raising(AssertionError("must not run")))

    [r], _ = run(sandbox, scenarios)

    assert r["result"] == "invalid"
    assert reason in r["reason"]
    assert sandbox.calls[-1] == "heal"


def test_a_fault_that_ends_during_the_triage_is_invalid(sandbox, scenarios, monkeypatch):
    real = evaluate.triage
    monkeypatch.setattr(evaluate, "triage", lambda *a, **k: (real(*a, **k), setattr(sandbox, "stopped_at", None))[0])

    [r], _ = run(sandbox, scenarios, model=scripted(*[AIMessage(content="")] * 3))

    assert (r["result"], r["report"]["verdict"]) == ("invalid", "inconclusive")


def test_ctrl_c_while_healing_keeps_the_scored_run(sandbox, scenarios, monkeypatch):
    def make(target):
        if target == "heal":
            raise KeyboardInterrupt
        sandbox.make(target)

    monkeypatch.setattr(evaluate, "make", make)

    runs, interrupted = run(sandbox, scenarios, model=scripted(*[AIMessage(content="")] * 3))

    assert ([r["result"] for r in runs], interrupted) == (["inconclusive"], True)


@pytest.mark.parametrize("broken", ["history", "status"])
def test_a_source_that_fails_during_the_triage_makes_the_run_invalid(sandbox, scenarios, monkeypatch, broken):
    real = evaluate.triage

    def triage(*args, **kwargs):
        with monkeypatch.context() as m:
            m.setattr(sandbox, broken, raising(OSError("connection refused")))
            return real(*args, **kwargs)

    monkeypatch.setattr(evaluate, "triage", triage)

    [r], _ = run(sandbox, scenarios, model=scripted(*[AIMessage(content="")] * 3))

    assert r["result"] == "invalid"
    assert "connection refused" in r["reason"]


@pytest.mark.parametrize(("broken", "tool"), [("status", "service_status"), ("history", "restart_count")])
def test_a_source_that_fails_only_for_a_specialist_makes_the_run_invalid(sandbox, scenarios, monkeypatch, broken, tool):
    real, reads = getattr(sandbox, broken), []

    def triage(*args, **kwargs):
        def flaky(*read):
            reads.append(read)
            if len(reads) > 2:  # the first look reads api and worker
                raise ValueError("docker inspect timed out after 10s")
            return real(*read)

        with monkeypatch.context() as m:
            m.setattr(sandbox, broken, flaky)
            return real_triage(*args, **kwargs)

    real_triage = evaluate.triage
    monkeypatch.setattr(evaluate, "triage", triage)

    [r], _ = run(sandbox, scenarios, model=scripted(ask("infra", "api stopped", "c1"), call(tool, service="api"), finding("inconclusive"), done()))

    assert r["result"] == "invalid"
    assert "timed out after 10s" in r["reason"]


def test_a_specialists_own_mistake_is_not_a_failure_of_the_environment(sandbox, scenarios):
    # seen in 5 of 6 real runs: the model sends its final answer as the arguments of service_status
    [r], _ = run(sandbox, scenarios, model=scripted(ask("infra", "api stopped", "c1"), call("service_status", verdict="supported"), finding("inconclusive"), done()))

    assert (r["result"], r["tool_calls"]["failed"]) == ("inconclusive", 1)


def test_phoenix_missing_after_any_run_makes_the_file_untraced(monkeypatch):
    answers = iter([True, False, True])
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: next(answers))
    trace = evaluate.Traced(lambda run_id: evaluate.nullcontext(), [])

    for run_id in ("1", "2", "3"):
        with trace(run_id):
            pass

    assert trace.lost == ["2"]


def test_spans_lost_while_phoenix_restarted_make_the_file_untraced(monkeypatch):
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: True)  # it is back before the run ends
    failed_exports = []
    trace = evaluate.Traced(lambda run_id: evaluate.nullcontext(), failed_exports)

    for run_id in ("1", "2", "3"):
        with trace(run_id):
            if run_id == "2":
                failed_exports.append("FAILURE")

    assert trace.lost == ["2"]


def test_sending_the_trace_does_not_count_as_triage_time(sandbox, scenarios, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(evaluate.time, "perf_counter", lambda: clock[0])

    @contextmanager
    def slow_trace(run_id):
        yield
        clock[0] += 60  # Phoenix is gone and the exporter tries again and again

    [r], _ = run(sandbox, scenarios, trace=slow_trace)

    assert r["triage_duration_s"] == 0


def test_each_run_records_what_happened_shortly_before_its_fault(sandbox, scenarios):
    # an incident never comes on a clean history; the tools read these restarts as part of the same incident
    now = datetime.now(UTC)
    sandbox.restarts = [now - timedelta(minutes=m) for m in (40, 10, 5)]

    [r], _ = run(sandbox, scenarios, model=scripted(*[AIMessage(content="")] * 3))

    assert r["restarts_before_fault"] == {"within_min": 15, "api": 2, "worker": 0}


def test_a_failed_heal_is_recorded(sandbox, scenarios):
    sandbox.fails = {"heal"}

    [r], _ = run(sandbox, scenarios, model=scripted(*[AIMessage(content="")] * 3))

    assert r["heal_error"] == "make heal failed"  # what make printed can hold this PC's paths, and the file may be published


@pytest.mark.parametrize("target", ["reset", "down", "up", "eval", "-n", "heal up", "heal; reset", "fault-", "fault-x\n", ""])
def test_only_fault_and_heal_targets_can_be_run(monkeypatch, target):
    monkeypatch.setattr(evaluate.subprocess, "run", raising(AssertionError("must not start")))

    with pytest.raises(ValueError, match="only"):
        evaluate.make(target)


def test_make_runs_without_a_shell_and_reports_a_failure(monkeypatch):
    seen = {}
    monkeypatch.setattr(evaluate.subprocess, "run", lambda cmd, **kw: (seen.update(cmd=cmd, **kw), kw["stderr"].write("no rule"), SimpleNamespace(returncode=2))[2])

    with pytest.raises(evaluate.EnvironmentFailure, match="no rule"):
        evaluate.make("fault-api-stopped")
    assert seen["cmd"] == ["make", "-f", "Makefile", "fault-api-stopped"]
    assert not seen.get("shell")


def test_a_hanging_make_is_given_up_at_the_limit_even_when_its_child_goes_on(monkeypatch, tmp_path):
    (tmp_path / "Makefile").write_text('heal:\n\tpython -c "import time; time.sleep(4)"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(evaluate, "MAKE_TIMEOUT_S", 1)
    started = time.perf_counter()

    with pytest.raises(evaluate.EnvironmentFailure, match="timed out"):
        evaluate.make("heal")
    assert time.perf_counter() - started < 3


def test_agent_code_does_not_import_the_harness():
    importers = [p.name for p in (ROOT / "src/sre_agent").glob("*.py")
                 if re.search(r"^\s*(from|import)\b.*\b(evaluate|scoring)\b", p.read_text(encoding="utf-8"), re.MULTILINE)]

    assert importers == ["evaluate.py"]


def reply(usage=None, **tool_call):
    calls = [{"id": "t1", "args": {}} | tool_call] if tool_call else []
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(content="", tool_calls=calls, usage_metadata=usage))]])


def test_the_meter_counts_specialist_tool_calls_and_tokens():
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    meter = evaluate.Meter()

    meter.on_llm_end(reply(usage, name="ask_infra"))  # the Supervisor's own: a step, not a tool call
    meter.on_llm_end(reply(usage, name="service_status"))
    history = [ToolMessage("Error: no such service", tool_call_id="t1"), ToolMessage("Already read for this Hypothesis", tool_call_id="t2"),
               ToolMessage("{}", tool_call_id="t3")]
    meter.on_chat_model_start({}, [history])
    meter.on_chat_model_start({}, [history])  # every call sends the whole history again

    assert meter.tool_calls() == {"asked": 1, "failed": 1, "repeated": 1}
    assert meter.tokens() == {"input": 200, "output": 20}

    meter.on_llm_end(reply())  # one reply without usage: the sum would be too low
    assert meter.tokens() is None


@pytest.mark.parametrize(("over", "publishable"), [
    ({}, True), ({"dirty": True}, False), ({"traced": False}, False), ({"interrupted": True}, False),
    ({"runs_per_scenario": 2}, False), ({"runs": [{"result": "pass"}, {"result": "invalid"}]}, False),
])
def test_only_a_clean_traced_and_complete_file_is_publishable(over, publishable):
    data = evaluate.results(**{"eval_id": "e1", "commit": "abc", "dirty": False, "traced": True, "interrupted": False, "runs_per_scenario": 3,
                               "model": {"model": "m", "provider": "openai", "base_url": "http://10.0.0.5/v1", "api_key_env": "KEY"},
                               "config": TriageConfig(supervisor_prompt="a"), "knowledge_base_sha256": "k",
                               "runs": [{"result": "pass"}, {"result": "pass"}, {"result": "inconclusive"}]} | over)

    assert data["publishable"] is publishable
    assert data["counts"] == ({"pass": 1, "invalid": 1} if "runs" in over else {"pass": 2, "inconclusive": 1})
    assert data["model"] == {"model": "m", "provider": "openai"}  # an endpoint's address is private
    assert data["prompt_sha256"] == {"supervisor": "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb", "infra": None, "knowledge": None}


def test_the_knowledge_base_hash_follows_its_content(tmp_path):
    def build(name, text):
        (tmp_path / "r.md").write_text(text, encoding="utf-8")
        load_runbooks(tmp_path / name, tmp_path / "r.md", reviewer="Lam Do")
        return evaluate.knowledge_sha256(tmp_path / name)

    assert build("a.db", "# A\n\none\n") == build("b.db", "# A\n\none\n") != build("c.db", "# A\n\ntwo\n")


def test_without_phoenix_nothing_is_injected(sandbox, monkeypatch, tmp_path):
    monkeypatch.setattr(evaluate, "phoenix_answers", lambda: False)
    monkeypatch.setattr(evaluate, "build_adapters", lambda sources: {"docker": sandbox})
    monkeypatch.setattr(evaluate, "OUT", tmp_path / "eval")

    with pytest.raises(SystemExit, match="Phoenix"):
        evaluate.main(["--clean", "--commit", "abc"])
    assert sandbox.calls == []


def test_a_character_the_output_cannot_show_does_not_lose_the_results(sandbox, monkeypatch, tmp_path):
    # Windows: output into a pipe or a file is cp1252, and make prints the folder's name, unreadable for Python
    monkeypatch.chdir(ROOT)
    for stream in ("stdout", "stderr"):
        monkeypatch.setattr(evaluate.sys, stream, io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))
    monkeypatch.setattr(evaluate, "make", raising(evaluate.EnvironmentFailure("make failed: L\ufffdm")))
    monkeypatch.setattr(evaluate, "build_adapters", lambda sources: {"docker": sandbox})
    monkeypatch.setattr(evaluate, "OUT", tmp_path / "eval")

    evaluate.main(["--clean", "--commit", "abc", "--no-trace"])

    [file] = (tmp_path / "eval").glob("*.json")
    assert json.loads(file.read_text(encoding="utf-8"))["counts"] == {"invalid": 3}


def test_no_trace_writes_a_file_that_may_not_be_published(sandbox, monkeypatch, tmp_path):
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(evaluate, "build_adapters", lambda sources: {"docker": sandbox})
    monkeypatch.setattr(evaluate, "build_chat_model", lambda cfg: scripted(*[AIMessage(content="")] * 3))
    monkeypatch.setattr(evaluate, "OUT", tmp_path / "eval")

    evaluate.main(["--clean", "--commit", "abc", "--no-trace", "--runs", "1"])

    [file] = (tmp_path / "eval").glob("*.json")
    data = json.loads(file.read_text(encoding="utf-8"))
    assert (data["traced"], data["dirty"], data["publishable"], data["commit"]) == (False, False, False, "abc")
    assert data["counts"] == {"inconclusive": 1}
    assert not list((tmp_path / "eval").glob("*.db-journal"))
