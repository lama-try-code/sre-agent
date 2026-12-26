import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from fake_model import ALL_SPECIALISTS, FixtureAdapter, ask, scripted
from langchain_core.messages import AIMessage

from sre_agent.alert import alert_from_text
from sre_agent.triage import ALL_SOURCES, TriageConfig, triage

API_DOWN = [alert_from_text("api down")]


def test_no_sources_stops_before_asking_the_model_and_lists_every_source_not_checked():
    model = scripted()  # empty script: any model call would raise

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={})

    assert report.verdict == "inconclusive"
    assert report.root_cause is None
    assert report.stop_reason == "no_verifiable_source"
    assert report.sources_not_checked == sorted(ALL_SOURCES)
    assert report.alert_titles == ["api down"]


def test_supervisor_is_offered_only_specialists_with_a_configured_source():
    model = scripted(AIMessage(content="done"))

    triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert model.offered_tools == ["ask_infra"]


def test_asking_a_specialist_without_a_source_records_no_finding():
    model = scripted(ask("app", "bad deploy", "c1"), AIMessage(content="done"))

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
        {"name": "ask_infra", "args": {"hypothesis": "api stopped"}, "id": "c1"},
        {"name": "ask_app", "args": {"hypothesis": "bad deploy"}, "id": "c2"},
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
    model = scripted(AIMessage(content="done"))

    report = triage(API_DOWN, TriageConfig(), model=model, adapters={"docker": FixtureAdapter("infra")})

    assert "docker" not in report.sources_not_checked
    assert "prometheus" in report.sources_not_checked


def test_markdown_and_json_carry_the_same_content():
    model = scripted(ask("app", "bad deploy", "c1"), AIMessage(content="done"))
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
        "prometheus": fx.prometheus(fx.UP | fx.RESTARTS),
    }, fx.ALERT_START


def _call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def test_stopped_api_alert_yields_inconclusive_with_infra_evidence_on_the_board(monkeypatch):
    sources, start = _stopped_api_sources()

    class HourLater(datetime):  # the triage runs an hour after the Alert
        @classmethod
        def now(cls, tz=None):
            return start + timedelta(hours=1)

    monkeypatch.setattr("sre_agent.infra.datetime", HourLater)
    alert = alert_from_text("api down").model_copy(update={"starts_at": start})
    finding = {"hypothesis": "api container stopped", "verdict": "supported", "evidence_ids": ["E1", "E99"], "rationale": "exited, was up"}
    model = scripted(
        ask("infra", "api container stopped", "c1"),          # Supervisor
        _call("service_status", {"service": "api"}, "t1"),   # Infra Specialist
        _call("restart_count", {"service": "api"}, "t2"),
        AIMessage(content=f"```json\n{json.dumps(finding)}\n```"),
        AIMessage(content="done"),                           # Supervisor
    )

    report = triage([alert], TriageConfig(), model=model, adapters=sources)

    assert report.verdict == "inconclusive"  # Evidence but no Citation
    status, restarts = report.evidence
    assert (status.id, status.specialist, status.tool) == ("E1", "infra", "service_status")
    assert status.args == {"service": "api"}
    assert status.baseline_at == restarts.baseline_at == start - timedelta(minutes=5)
    assert restarts.observed_at == start + timedelta(minutes=15)  # anchored on the Alert, not on this run
    assert restarts.observed_at.isoformat(timespec="seconds") in report.to_markdown()
    assert "Evidence: E1." in report.to_markdown() and '{"service": "api"}' in report.to_markdown()
    assert status.data["state"] == "stopped" and status.baseline == {"up": 1.0}
    assert (restarts.id, restarts.tool) == ("E2", "restart_count")
    assert restarts.data == {"restarts_15m": 1.0} and restarts.baseline == {"restarts_15m": 0.0}
    [f] = report.findings
    assert f.evidence_ids == ["E1"]  # E99 was never on the board
    assert {"docker", "prometheus"}.isdisjoint(report.sources_not_checked)


def test_bad_tool_arguments_and_unparseable_reply_give_an_inconclusive_finding_without_evidence():
    sources, _ = _stopped_api_sources()
    model = scripted(
        ask("infra", "billing stopped", "c1"),
        _call("service_status", {"service": "billing"}, "t1"),
        AIMessage(content="I think it is down."),
        AIMessage(content="done"),
    )

    report = triage(API_DOWN, TriageConfig(), model=model, adapters=sources)

    assert report.evidence == []
    assert report.findings[0].verdict == "inconclusive"


def test_deadline_passing_inside_a_specialist_starts_no_further_calls_and_keeps_evidence(monkeypatch):
    sources, start = _stopped_api_sources()
    clock = [0.0]
    monkeypatch.setattr("sre_agent.triage.time", SimpleNamespace(monotonic=lambda: clock[0]))
    inspect = sources["docker"].inspect

    def slow_inspect(container):
        clock[0] = 1000.0
        return inspect(container)

    sources["docker"].inspect = slow_inspect
    asks = AIMessage(content="", tool_calls=[
        {"name": "ask_infra", "args": {"hypothesis": "api stopped"}, "id": "c1"},
        {"name": "ask_infra", "args": {"hypothesis": "api restarting"}, "id": "c2"},
    ])
    # The script ends here: any model call after the deadline would raise.
    model = scripted(asks, _call("service_status", {"service": "api"}, "t1"))
    alert = alert_from_text("api down").model_copy(update={"starts_at": start})

    report = triage([alert], TriageConfig(), model=model, adapters=sources)

    assert report.stop_reason == "time_limit"
    assert [e.id for e in report.evidence] == ["E1"]
    assert [f.verdict for f in report.findings] == ["inconclusive"]
