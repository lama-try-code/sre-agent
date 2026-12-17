import json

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
