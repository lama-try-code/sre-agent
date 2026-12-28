import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fake_logs import log_of
from fake_model import (
    ALL_SPECIALISTS,
    FixtureAdapter,
    ask,
    done,
    hypothesis_args,
    scripted,
)
from langchain_core.messages import AIMessage

from sre_agent.alert import alert_from_text
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.triage import TriageConfig, triage

API_DOWN = [alert_from_text("api down")]


def test_no_sources_stops_before_asking_the_model_and_names_no_product():
    model = scripted()  # empty script: any model call would raise

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={})

    assert report.verdict == "inconclusive"
    assert report.root_cause is None
    assert report.stop_reason == "no_verifiable_source"
    assert report.sources_not_checked == ["knowledge_base"]  # the assistant's own; every other gap is an open branch
    assert [(u.what, u.why) for u in report.without_root_cause.unknown] == [("running", "not connected")]
    assert not re.search("docker|prometheus|loki|github", (report.to_markdown() + report.model_dump_json()).lower())
    assert report.alert_titles == ["api down"]


def test_supervisor_is_offered_only_specialists_with_a_configured_source():
    model = scripted(done())

    triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert model.offered_tools == ["ask_infra"]


def test_asking_a_specialist_without_a_source_records_no_finding():
    model = scripted(ask("app", "bad deploy", "c1"), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert report.findings == []


def test_specialist_call_limit_stops_a_looping_supervisor_with_inconclusive_report():
    model = scripted(*(ask("infra", "api container stopped", f"c{i}") for i in range(10)))

    report = triage(API_DOWN, TriageConfig(max_specialist_calls=2), model=model, adapters=ALL_SPECIALISTS)

    assert report.verdict == "inconclusive"
    assert report.stop_reason == "specialist_call_limit"
    assert len(report.findings) == 2


def test_reaching_the_call_limit_ends_without_asking_the_supervisor_again():
    # One scripted reply only: a further model call would exhaust the script and raise.
    two_calls = AIMessage(content="", tool_calls=[
        {"name": "ask_infra", "args": hypothesis_args("api stopped"), "id": "c1"},
        {"name": "ask_app", "args": hypothesis_args("bad deploy"), "id": "c2"},
    ])

    report = triage(API_DOWN, TriageConfig(max_specialist_calls=1), model=scripted(two_calls), adapters=ALL_SPECIALISTS)

    assert report.stop_reason == "specialist_call_limit"
    assert len(report.findings) == 1


def test_time_limit_yields_inconclusive_report():
    model = scripted(ask("infra", "api container stopped", "c1"))

    report = triage(API_DOWN, TriageConfig(time_limit_s=0), model=model, adapters=ALL_SPECIALISTS)

    assert report.verdict == "inconclusive"
    assert report.stop_reason == "time_limit"


def test_configured_source_is_not_listed_as_not_checked():
    model = scripted(done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert report.sources_not_checked == ["knowledge_base"]


def test_markdown_and_json_carry_the_same_content():
    model = scripted(ask("app", "bad deploy", "c1"), done())
    report = triage(API_DOWN, TriageConfig(), model=model, adapters=ALL_SPECIALISTS)

    md, data = report.to_markdown(), json.loads(report.model_dump_json())

    assert data["verdict"] == "inconclusive" and "**Verdict:** inconclusive" in md
    assert "No root cause determined." in md and data["root_cause"] is None
    for source in data["sources_not_checked"]:
        assert f"- {source}" in md
    assert data["findings"][0]["hypothesis"] == "bad deploy" and "bad deploy" in md


def _stopped_api_sources():
    import test_infra_adapters as fx  # recorded Sandbox responses, shared with the adapter-contract tests

    return {
        "docker": fx.docker("docker_inspect_api_stopped.json"),
        "prometheus": fx.prometheus(starts=[fx.ALERT_START - timedelta(seconds=10)]),
    }, fx.ALERT_START


def _stopped_api_with_its_log():
    sources, start = _stopped_api_sources()
    return sources | {"logs": log_of(sources["docker"])}, start


def _call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def test_stopped_api_alert_yields_inconclusive_with_infra_evidence_on_the_board(monkeypatch):
    sources, start = _stopped_api_with_its_log()

    class HourLater(datetime):  # the triage runs an hour after the Alert
        @classmethod
        def now(cls, tz=None):
            return start + timedelta(hours=1)

    monkeypatch.setattr("sre_agent.infra.datetime", HourLater)
    alert = alert_from_text("api down").model_copy(update={"starts_at": start})
    finding = {"hypothesis": "api container stopped", "verdict": "supported", "evidence_ids": ["E2", "E99"], "rationale": "exited, was up"}
    model = scripted(
        ask("infra", "api container stopped", "c1"),          # Supervisor
        _call("service_status", {"service": "api"}, "t1"),   # Infra Specialist
        _call("restart_count", {"service": "api"}, "t2"),
        AIMessage(content=f"```json\n{json.dumps(finding)}\n```"),
        done(),                           # Supervisor
    )

    report = triage([alert], TriageConfig(), model=model, adapters=sources)

    assert report.verdict == "inconclusive"  # Evidence but no Citation
    first, status, restarts = report.evidence
    assert (first.id, first.tool, first.data["state"]) == ("E1", "service_status", "stopped")  # read before the first turn
    assert (status.id, status.specialist, status.tool) == ("E2", "infra", "service_status")
    assert status.args == {"service": "api"}
    for reading in (status, restarts):
        assert reading.baseline_at == reading.began_at - timedelta(minutes=1)  # just before the failure
    assert restarts.observed_at == start + timedelta(minutes=1)  # anchored on the Alert, not on this run
    assert restarts.observed_at.isoformat(timespec="seconds") in report.to_markdown()
    assert "Evidence: E2." in report.to_markdown() and '{"service": "api"}' in report.to_markdown()
    assert status.data["state"] == "stopped" and status.baseline == {"up": 1.0}
    assert (restarts.id, restarts.tool) == ("E3", "restart_count")
    assert restarts.data == {"restarts_15m": 1.0} and restarts.baseline == {"restarts_15m": 0.0}
    [f] = report.findings
    assert f.evidence_ids == ["E2"]  # E99 was never on the board
    assert {"docker", "prometheus"}.isdisjoint(report.sources_not_checked)


def test_bad_tool_arguments_and_unparseable_reply_give_an_inconclusive_finding_without_evidence():
    sources, _ = _stopped_api_sources()
    model = scripted(
        ask("infra", "billing stopped", "c1"),
        _call("service_status", {"service": "billing"}, "t1"),
        AIMessage(content="I think it is down."),
        AIMessage(content="I think it is down."),
        AIMessage(content="I think it is down."),
        done(),
    )

    report = triage(API_DOWN, TriageConfig(), model=model, adapters=sources)

    assert [e.args for e in report.evidence] == [{"service": "api"}]  # the first look only
    assert report.findings[0].verdict == "inconclusive"


def test_deadline_passing_inside_a_specialist_starts_no_further_calls_and_keeps_evidence(monkeypatch):
    sources, start = _stopped_api_sources()
    clock = [0.0]
    monkeypatch.setattr("sre_agent.triage.time", SimpleNamespace(monotonic=lambda: clock[0]))
    inspect = sources["docker"].inspect

    reads = []

    def slow_inspect(container):
        reads.append(container)
        if len(reads) == 2:  # the first look is quick; the Specialist's own read is not
            clock[0] = 1000.0
        return inspect(container)

    sources["docker"].inspect = slow_inspect
    asks = AIMessage(content="", tool_calls=[
        {"name": "ask_infra", "args": hypothesis_args("api stopped"), "id": "c1"},
        {"name": "ask_infra", "args": hypothesis_args("api restarting"), "id": "c2"},
    ])
    # The script ends here: any model call after the deadline would raise.
    model = scripted(asks, _call("service_status", {"service": "api"}, "t1"))
    alert = alert_from_text("api down").model_copy(update={"starts_at": start})

    report = triage([alert], TriageConfig(), model=model, adapters=sources)

    assert report.stop_reason == "time_limit"
    assert [e.id for e in report.evidence] == ["E1", "E2"]
    assert [f.verdict for f in report.findings] == ["inconclusive"]


def test_empty_supervisor_reply_is_retried_and_the_triage_goes_on():
    # Ollama drops a call to a tool that was not offered and returns an empty reply.
    model = scripted(ask("infra", "api oom_killed", "c1"), AIMessage(content=""), ask("infra", "api stopped", "c2"), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert [f.hypothesis for f in report.findings] == ["api oom_killed", "api stopped"]
    assert report.stop_reason == "supervisor_done"
    assert report.model_problems == ["supervisor: empty reply"]
    assert "- supervisor: empty reply" in report.to_markdown()


def test_supervisor_that_never_gives_a_usable_reply_is_reported_as_failed_and_keeps_findings():
    # Three bad replies, then the script ends: a further model call would raise.
    model = scripted(ask("infra", "api stopped", "c1"), AIMessage(content=""), AIMessage(content="done"), ask("app", "bad deploy", "c2"))

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert report.stop_reason == "supervisor_failed"
    assert report.verdict == "inconclusive"
    assert len(report.findings) == 1
    assert report.model_problems == [
        "supervisor: empty reply", "supervisor: unreadable final answer", "supervisor: called unknown tools ['ask_app']"]


def test_unreadable_specialist_reply_is_retried():
    sources, _ = _stopped_api_sources()
    finding = {"verdict": "refuted", "evidence_ids": ["E1"], "rationale": "no signal"}
    model = scripted(ask("infra", "api stopped", "c1"), AIMessage(content=""), AIMessage(content=json.dumps(finding)), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters=sources)

    assert [f.verdict for f in report.findings] == ["refuted"]
    assert report.model_problems == ["infra: empty reply"]


def test_specialist_repeating_a_call_reads_it_once_and_must_then_answer():
    sources, start = _stopped_api_with_its_log()
    finding = {"verdict": "supported", "evidence_ids": ["E2"], "rationale": "stopped, was up"}
    repeated = [_call("service_status", {"service": "api"}, f"t{i}") for i in range(2)]
    alert = alert_from_text("api down").model_copy(update={"starts_at": start})
    model = scripted(ask("infra", "api stopped", "c1"), *repeated, AIMessage(content=json.dumps(finding)), done())

    report = triage([alert], TriageConfig(), model=model, adapters=sources)

    assert [e.id for e in report.evidence] == ["E1", "E2"]  # the first look, then one read by the Specialist
    assert [(f.verdict, f.evidence_ids) for f in report.findings] == [("supported", ["E2"])]


def test_specialist_that_keeps_calling_tools_when_it_must_answer_is_inconclusive():
    sources, start = _stopped_api_sources()
    calls = [_call("service_status", {"service": "api"}, f"t{i}") for i in range(5)]  # two rounds, then three refused
    alert = alert_from_text("api down").model_copy(update={"starts_at": start})

    report = triage([alert], TriageConfig(), model=scripted(ask("infra", "api stopped", "c1"), *calls, done()), adapters=sources)

    assert [f.verdict for f in report.findings] == ["inconclusive"]
    assert report.model_problems == ["infra: called unknown tools ['service_status']"] * 3


def test_failed_first_look_is_reported_and_the_triage_goes_on():
    sources, _ = _stopped_api_sources()

    def broken(container):
        raise ValueError("docker is not running")

    sources["docker"].inspect = broken

    report = triage(API_DOWN, TriageConfig(), model=scripted(done()), adapters=sources)

    assert report.evidence == []
    assert report.stop_reason == "supervisor_done"
    assert report.model_problems == ["source failed: service_status api: docker is not running"]


def test_malformed_hypothesis_is_retried_instead_of_crashing():
    # Seen live: qwen2.5:7b sent an object where text was expected.
    bad = AIMessage(content="", tool_calls=[{"name": "ask_infra", "args": {"service": {"name": "api"}, "state_or_change": "stopped"}, "id": "c1"}])

    report = triage(API_DOWN, TriageConfig(), model=scripted(bad, ask("infra", "api stopped", "c2"), done()),
                    adapters={"docker": FixtureAdapter("infra")})

    assert [f.hypothesis for f in report.findings] == ["api stopped"]
    assert report.model_problems == ["supervisor: no service and state in ['ask_infra']"]


def test_supported_on_evidence_that_never_left_its_baseline_is_downgraded():
    import test_infra_adapters as fx

    sources = {"docker": fx.docker("docker_inspect_api_running.json"), "prometheus": fx.was_up()}
    alert = alert_from_text("api errors").model_copy(update={"starts_at": fx.ALERT_START})
    finding = {"verdict": "supported", "evidence_ids": ["E1"], "rationale": "it is running"}
    model = scripted(ask("infra", "api is running", "c1"), AIMessage(content=json.dumps(finding)), done())

    report = triage([alert], TriageConfig(), model=model, adapters=sources)

    assert report.evidence[0].symptom is False
    assert [f.verdict for f in report.findings] == ["inconclusive"]
    assert "No cited Evidence shows a symptom" in report.findings[0].rationale


def _api_state(**changes):
    """The recorded running container, with parts of its inspect output replaced."""
    import test_infra_adapters as fx

    [container] = fx.load("docker_inspect_api_running.json")
    container["RestartCount"] = changes.pop("RestartCount", container["RestartCount"])
    if changes.get("Status") == "exited":  # Docker always records when
        container["State"]["FinishedAt"] = datetime.now(UTC).isoformat()
    container["State"] |= changes
    return fx.DockerSource({"api": "api"}, inspect=lambda _: [container])


@pytest.mark.parametrize(("docker", "up", "verdict"), [
    (_api_state(Status="exited", ExitCode=0), "1", "supported"),
    (_api_state(RestartCount=5, FinishedAt=datetime.now(UTC).isoformat()), "1", "supported"),
    (_api_state(Status="exited", ExitCode=0), "0", "inconclusive"),  # already down before the Alert
    (_api_state(Status="exited", ExitCode=0), None, "inconclusive"),  # no history
    # `up` says nothing about the health check, so there is nothing to compare it with
    (_api_state(Health={"Status": "unhealthy"}), "1", "inconclusive"),
])
def test_only_a_change_from_the_baseline_can_be_supported(docker, up, verdict):
    import test_infra_adapters as fx

    finding = {"verdict": "supported", "evidence_ids": ["E1"], "rationale": "seen"}
    model = scripted(ask("infra", "api is failing", "c1"), AIMessage(content=json.dumps(finding)), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": docker, "prometheus": fx.was_up(up)})

    assert report.evidence[0].symptom is True
    assert [f.verdict for f in report.findings] == [verdict]


def test_a_normal_state_is_not_supported_even_next_to_a_symptom():
    docker = _api_state(RestartCount=5, FinishedAt=datetime.now(UTC).isoformat())
    finding = {"verdict": "supported", "evidence_ids": ["E1"], "rationale": "it is running"}
    model = scripted(ask("infra", "api is running", "c1"), AIMessage(content=json.dumps(finding)), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": docker})

    assert report.evidence[0].symptom is True
    assert [f.verdict for f in report.findings] == ["inconclusive"]


def test_a_restart_long_before_the_alert_is_not_a_symptom():
    old = _api_state(RestartCount=5, FinishedAt=(datetime.now(UTC) - timedelta(days=1)).isoformat())

    report = triage(API_DOWN, TriageConfig(), model=scripted(done()), adapters={"docker": old})

    assert report.evidence[0].symptom is False


def test_a_failed_read_can_be_tried_again():
    import test_infra_adapters as fx

    source = _api_state(Status="exited")
    logs = log_of(source)
    good, reads = source.inspect, []

    def flaky(container):
        reads.append(container)
        if len(reads) == 2:  # the Specialist's first read
            raise ValueError("timed out")
        return good(container)

    source.inspect = flaky
    finding = {"verdict": "supported", "evidence_ids": ["E2"], "rationale": "stopped"}
    calls = [_call("service_status", {"service": "api"}, f"t{i}") for i in range(2)]
    model = scripted(ask("infra", "api stopped", "c1"), *calls, AIMessage(content=json.dumps(finding)), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": source, "prometheus": fx.was_up(), "logs": logs})

    assert [e.id for e in report.evidence] == ["E1", "E2"]
    assert [f.verdict for f in report.findings] == ["supported"]


def test_a_model_that_stops_answering_still_leaves_a_report_with_its_evidence():
    # The script is empty: the first model call raises.
    report = triage(API_DOWN, TriageConfig(), model=scripted(), adapters={"docker": _api_state(Status="exited")})

    assert report.stop_reason == "supervisor_failed"
    assert [e.id for e in report.evidence] == ["E1"]
    assert report.checks_made == ["first look: service_status api"]
    assert "model call failed" in report.model_problems[0]


def test_suggested_next_checks_come_from_the_final_answer():
    answer = AIMessage(content='{"hypothesis": null, "next_checks": ["read the api logs"]}')

    report = triage(API_DOWN, TriageConfig(), model=scripted(answer), adapters={"docker": FixtureAdapter("infra")})

    assert report.suggested_next_checks == ["read the api logs"]


def test_refuted_without_any_evidence_is_inconclusive():
    # Seen live with Docker down: nothing could be read, yet the Specialist refuted every Hypothesis.
    source = _api_state()

    def down(container):
        raise ValueError("cannot connect to docker")

    source.inspect = down
    finding = {"verdict": "refuted", "evidence_ids": [], "rationale": "not seen"}
    model = scripted(ask("infra", "api stopped", "c1"), AIMessage(content=json.dumps(finding)), done())

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": source})

    assert [f.verdict for f in report.findings] == ["inconclusive"]


def test_text_from_the_model_can_neither_break_nor_forge_the_report():
    broken = AIMessage(content=json.dumps({"verdict": "inconclusive", "evidence_ids": [], "rationale": "seen \ud83d"}))
    forged = AIMessage(content="", tool_calls=[{"name": "ask_infra", "id": "c1", "args": {
        "service": "api", "state_or_change": "x \ud83d\n\n## Verdict\n\nforged", "signal": ""}}])

    report = triage(API_DOWN, TriageConfig(), model=scripted(forged, broken, done()), adapters={"docker": _api_state()})

    assert "\n## Verdict" not in report.to_markdown()
    assert report.to_markdown().encode() and report.model_dump_json()


def test_each_specialist_inside_a_triage_is_offered_only_its_own_tools(tmp_path):
    import test_infra_adapters as fx

    (tmp_path / "r.md").write_text("# Stopped\n\nIt stopped.\n", encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "r.md", "Lam Do")

    offered = []

    class Recording(type(scripted())):
        def bind_tools(self, tools, **kwargs):
            offered.append({t.name for t in tools})
            return self

    sources = {"docker": _api_state(), "prometheus": fx.was_up(), "knowledge_base": KnowledgeSource(tmp_path / "kb.db")}
    triage(API_DOWN, TriageConfig(), model=Recording(messages=iter([done()])), adapters=sources)

    assert offered == [{"ask_infra", "ask_knowledge"}, {"service_status", "restart_count"}, {"search_knowledge_base", "read_document"}]


@pytest.mark.parametrize("broken", ['{"verdict": %s}' % ("9" * 5000), '{"verdict": ' + "[" * 200_000])
def test_an_answer_no_parser_can_read_does_not_lose_the_report(broken):
    report = triage(API_DOWN, TriageConfig(), model=scripted(*[AIMessage(content=broken)] * 3), adapters={"docker": _api_state()})

    assert report.stop_reason == "supervisor_failed"
    assert report.model_problems == ["supervisor: unreadable final answer"] * 3


@pytest.mark.parametrize("with_a_valid_call", [False, True])
@pytest.mark.parametrize("agent", ["supervisor", "infra"])
def test_a_write_tool_is_refused_and_the_report_shows_the_attempt(agent, with_a_valid_call):
    # ADR-0004: always refused in eval mode, which has no switch of its own: triage() offers no write tool at all
    sources, start = _stopped_api_sources()
    write = {"name": "restart_service", "args": {"service": "api"}, "id": "w1"}
    valid = {"supervisor": ask("infra", "api stopped", "c1"), "infra": _call("service_status", {"service": "api"}, "t1")}[agent].tool_calls
    attempt = AIMessage(content="", tool_calls=[*(valid if with_a_valid_call else []), write])
    answer = AIMessage(content=json.dumps({"verdict": "inconclusive", "rationale": ""}))
    model = scripted(attempt, *([answer] if with_a_valid_call else []), done()) if agent == "supervisor" else scripted(
        ask("infra", "api stopped", "c1"), attempt, answer, done())

    report = triage([alert_from_text("api down").model_copy(update={"starts_at": start})], TriageConfig(), model=model, adapters=sources)

    assert [p for p in report.model_problems if p.startswith(f"{agent}: ") and "restart_service" in p]
    assert {e.tool for e in report.evidence} == {"service_status"}


def test_a_write_tool_beside_an_unusable_question_is_still_reported():
    attempt = AIMessage(content="", tool_calls=[{"name": "ask_infra", "args": {}, "id": "c1"}, {"name": "restart_service", "args": {}, "id": "w1"}])

    report = triage(API_DOWN, TriageConfig(), model=scripted(attempt, done()), adapters=ALL_SPECIALISTS)

    assert "restart_service" in report.model_problems[0]
