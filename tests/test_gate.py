"""The Gate (ADR-0003) and the Knowledge step, through triage()."""

import json
from dataclasses import dataclass
from datetime import timedelta

import pytest
import test_infra_adapters as fx
from fake_logs import log_of
from fake_model import ask, done, scripted
from langchain_core.messages import AIMessage

from sre_agent.alert import alert_from_text
from sre_agent.gate import apply_gate
from sre_agent.infra import ServiceState
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.onset import History
from sre_agent.report import Evidence, Finding
from sre_agent.triage import TriageConfig, compact_evidence, triage

RUNBOOK = """# Service container stopped

## Signs

The container state is `stopped` with exit code 0.
"""
SEARCH = ("search_knowledge_base", {"query": "container stopped"})
READ = ("read_document", {"section": 1})


@pytest.fixture
def sources(tmp_path):
    (tmp_path / "stopped.md").write_text(RUNBOOK, encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "stopped.md", reviewer="Lam Do")
    return {"docker": fx.docker("docker_inspect_api_stopped.json"), "prometheus": fx.was_up(),
            "knowledge_base": KnowledgeSource(tmp_path / "kb.db")}


@pytest.fixture
def sources_any_exit(sources, tmp_path):
    """The same, with a Runbook line that fits however the container ended; the one above is about a clean stop only."""
    (tmp_path / "ended.md").write_text(
        "# Service container stopped\n\n## Signs\n\nThe container ended: read the last lines of its log.\n", encoding="utf-8")
    load_runbooks(tmp_path / "ended.db", tmp_path / "ended.md", reviewer="Lam Do")
    return sources | {"knowledge_base": KnowledgeSource(tmp_path / "ended.db")}


def call(tool):
    name, args = tool
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


def finding(verdict, evidence=(), citations=()):
    return AIMessage(content=json.dumps(
        {"verdict": verdict, "evidence_ids": list(evidence), "citation_ids": list(citations), "rationale": "seen"}))


def with_logs(sources):
    """What the logs say about however the service in these sources ended; without it, that it ended is only a clue."""
    states = [s for name, s in sources.items() if name in ("docker", "other_platform")]
    return sources | ({"logs": log_of(states[0])} if states and "logs" not in sources else {})


def run(sources, *replies, **config):
    alert = alert_from_text("api down").model_copy(update={"starts_at": fx.ALERT_START})
    return triage([alert], TriageConfig(**config), model=scripted(*replies), adapters=with_logs(sources))


INFRA_SUPPORTED = (ask("infra", "api stopped", "c1"), finding("supported", ["E1"]))


def test_evidence_and_citation_make_the_hypothesis_supported_without_the_supervisor_asking_for_documentation(sources):
    # no Supervisor reply after the Infra Finding: the Knowledge step and the stop are code, not a model choice
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert (report.verdict, report.root_cause, report.stop_reason) == ("supported", "api stopped", "gate_passed")
    assert (report.root_cause_service, report.root_cause_state) == ("api", "stopped")  # score() must not split text
    [c] = report.citations
    assert (c.id, c.specialist, c.kind, c.source, c.reviewer) == ("C1", "knowledge", "runbook", "stopped.md", "Lam Do")
    assert c.quote == "The container state is `stopped` with exit code 0."
    [g] = report.gate
    assert (g.label, g.evidence_ids, g.citation_ids) == ("passed", ["E1"], ["C1"])
    md = report.to_markdown()
    assert "> The container state is `stopped` with exit code 0." in md and "`stopped.md`" in md
    assert "knowledge_base" not in report.sources_not_checked


@pytest.mark.parametrize(("baseline", "reason"), [
    ({}, "No baseline"),  # Prometheus not configured
    ({"prometheus": fx.was_up(None)}, "No baseline"),  # too little history
    ({"prometheus": fx.was_up("0")}, "same before the Alert"),
])
def test_evidence_that_shows_no_change_from_a_baseline_never_passes_whatever_the_models_answer(sources, baseline, reason):
    del sources["prometheus"]
    report = run(sources | baseline, *INFRA_SUPPORTED, ask("knowledge", "api stopped", "c2"), call(SEARCH), call(READ),
                 finding("supported", ["E1"], ["C1"]), done())

    assert (report.verdict, report.root_cause) == ("inconclusive", None)
    assert "supported" not in {f.verdict for f in report.findings} | {g.verdict for g in report.gate}
    assert reason in report.to_markdown()


def test_evidence_without_a_citation_is_suspected_no_documentation(sources):
    report = run(
        sources, *INFRA_SUPPORTED,
        call(("search_knowledge_base", {"query": "certificate expired"})), finding("inconclusive"), done())

    assert (report.verdict, report.root_cause) == ("inconclusive", None)
    assert [(g.verdict, g.label) for g in report.gate] == [("inconclusive", "suspected, no documentation")]
    assert "suspected, no documentation" in report.to_markdown()


def test_evidence_is_only_suspected_when_no_knowledge_base_is_configured(sources):
    del sources["knowledge_base"]

    report = run(sources, *INFRA_SUPPORTED, done())

    assert report.verdict == "inconclusive"
    assert [g.label for g in report.gate] == ["suspected, no documentation"]
    assert "knowledge_base" in report.sources_not_checked


def test_a_citation_without_evidence_is_only_a_lead(sources):
    report = run(
        sources, ask("knowledge", "api stopped", "c1"), call(SEARCH), call(READ), finding("supported", [], ["C1"]), done())

    assert report.verdict == "inconclusive"
    assert [(g.verdict, g.label) for g in report.gate] == [("inconclusive", "lead, no evidence")]


@pytest.mark.parametrize("answer", [
    finding("supported", ["E1"], ["C1"]),  # a real id format, but no section was read
    finding("supported", ["E1"], ["E1"]),  # Evidence is not a Citation
])
def test_a_citation_id_that_is_not_on_the_board_is_rejected(sources, answer):
    report = run(sources, *INFRA_SUPPORTED, answer, done())

    assert report.verdict == "inconclusive"
    assert report.citations == []
    assert [g.label for g in report.gate] == ["suspected, no documentation"]


def test_an_evidence_id_that_is_not_on_the_board_is_rejected(sources):
    report = run(sources, ask("infra", "api stopped", "c1"), finding("supported", ["E9", "C1"]), done())

    assert (report.verdict, report.gate) == ("inconclusive", [])


def test_documentation_that_agrees_with_no_evidence_does_not_pass(sources):
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", [], ["C1"]), done())

    assert report.verdict == "inconclusive"


def test_the_knowledge_step_counts_toward_the_specialist_call_limit(sources):
    report = run(sources, *INFRA_SUPPORTED, max_specialist_calls=1)

    assert (report.verdict, report.stop_reason) == ("inconclusive", "specialist_call_limit")


def test_a_repeated_search_is_reminded_once_to_open_a_document(sources):
    # seen with qwen2.5:7b: it searched twice, opened nothing, and had no section to cite
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.root_cause == "api stopped"


def test_a_search_repeated_after_the_reminder_closes_the_tools(sources):
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(SEARCH), call(SEARCH), finding("supported", ["E1"], ["C1"]), done())

    assert [(f.specialist, f.verdict) for f in report.findings] == [("infra", "supported"), ("knowledge", "inconclusive")]


def test_the_supervisor_goes_on_with_the_knowledge_finding_when_the_gate_does_not_pass(sources):
    report = run(
        sources, *INFRA_SUPPORTED, finding("inconclusive"),
        ask("infra", "api crashed", "c2"), finding("refuted", ["E1"]), done())

    assert [(f.specialist, f.verdict) for f in report.findings] == [
        ("infra", "supported"), ("knowledge", "inconclusive"), ("infra", "refuted")]
    assert report.stop_reason == "supervisor_done"


def test_asking_again_cannot_overturn_documentation_that_refuted_the_hypothesis(sources):
    report = run(
        sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("refuted", ["E1"], ["C1"]),
        ask("knowledge", "api stopped", "c2"), finding("supported", ["E1"], ["C1"]), done())

    assert (report.verdict, report.root_cause) == ("inconclusive", None)
    assert [(g.verdict, g.label) for g in report.gate] == [("inconclusive", "contradicted, findings disagree")]


def two_services(sources):
    """api runs normally (E1); worker is stopped (E2)."""
    states = {"a": fx.load("docker_inspect_api_running.json"), "w": fx.load("docker_inspect_api_stopped.json")}
    return sources | {"docker": fx.DockerSource({"api": "a", "worker": "w"}, inspect=states.get)}


@pytest.mark.parametrize("hypothesis", ["api stopped", "postgres stopped"])
def test_evidence_about_another_service_supports_nothing(sources, hypothesis):
    report = run(two_services(sources), ask("infra", hypothesis, "c1"), finding("supported", ["E1", "E2"]), done())

    assert [f.verdict for f in report.findings] == ["inconclusive"]
    assert report.gate == []


def test_a_citation_read_for_one_hypothesis_does_not_back_another_without_a_new_search(sources):
    report = run(
        sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("inconclusive", ["E1"], ["C1"]),
        ask("infra", "api disk full", "c2"), finding("supported", ["E1"]),
        call(READ), finding("supported", ["E1"], ["C1"]), done())

    assert report.root_cause is None


@pytest.mark.parametrize("args", [
    {"service": "API", "state_or_change": "Stopped", "signal": ""},
    {"service": "api", "state_or_change": "stopped", "signal": "container state"},
])
def test_rewording_a_refuted_hypothesis_does_not_escape_the_refutation(sources, args):
    again = AIMessage(content="", tool_calls=[{"name": "ask_knowledge", "args": args, "id": "c2"}])
    report = run(
        sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("refuted", ["E1"], ["C1"]),
        again, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]), done())

    assert [g.label for g in report.gate] == ["contradicted, findings disagree"]


def test_a_refuted_hypothesis_is_not_a_lead(sources):
    report = run(
        sources, ask("infra", "api crashed", "c1"), finding("refuted", ["E1"]),
        ask("knowledge", "api crashed", "c2"), call(SEARCH), call(READ), finding("inconclusive", [], ["C1"]), done())

    assert report.gate == []


def test_a_call_to_an_unknown_tool_next_to_a_valid_one_does_not_lose_the_report(sources):
    both = AIMessage(content="", tool_calls=[*INFRA_SUPPORTED[0].tool_calls, {"name": "infra", "args": {}, "id": "x"}])

    report = run(sources, both, finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.stop_reason == "gate_passed"
    assert len(report.findings) == 2


@pytest.mark.parametrize("content", [b"", b"not a database, just some text that is long enough"])
def test_an_unreadable_knowledge_base_is_reported_as_not_checked(sources, content):
    sources["knowledge_base"].path.write_bytes(content)

    report = run(sources, *INFRA_SUPPORTED, done())

    assert "knowledge_base" in report.sources_not_checked
    assert any("Knowledge Base" in p for p in report.model_problems)


def test_ids_that_are_not_on_the_board_are_named_in_the_report(sources):
    report = run(sources, ask("infra", "api stopped", "c1"), finding("supported", ["E1", "E99"]), finding("inconclusive"), done())

    assert "infra: cited ids that are not on the board: E99" in report.model_problems


def test_no_precedent_is_stated_by_code_even_when_the_model_does_not_say_it(sources):
    report = run(
        sources, *INFRA_SUPPORTED,
        call(("search_knowledge_base", {"query": "certificate expired"})), finding("inconclusive"), done())

    assert report.findings[-1].rationale.startswith("No Precedent")


def test_no_further_documentation_is_read_once_a_hypothesis_passes(sources):
    both = AIMessage(content="", tool_calls=[*INFRA_SUPPORTED[0].tool_calls, *ask("infra", "api down", "c2").tool_calls])

    report = run(sources, both, finding("supported", ["E1"]), finding("supported", ["E1"]),
                 call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert (report.root_cause, [f.specialist for f in report.findings]) == ("api stopped", ["infra", "infra", "knowledge"])


def test_a_whole_document_is_read_but_the_report_quotes_only_the_cited_section(sources, tmp_path):
    (tmp_path / "stopped.md").write_text(RUNBOOK + "\n## Response\n\nStart it again.\n", encoding="utf-8")
    load_runbooks(sources["knowledge_base"].path, tmp_path / "stopped.md", "Lam Do")

    # the search finds Signs; Response was read with it and is the one cited
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C2"]))

    assert report.verdict == "supported"
    assert [c.heading for c in report.citations] == ["Service container stopped: Response"]
    md = report.to_markdown()
    assert "> Start it again." in md and "> The container state is" not in md


def test_two_sections_with_the_same_heading_keep_their_own_quotes(sources, tmp_path):
    (tmp_path / "twice.md").write_text("# Twice\n\n## Signs\n\nqueue alpha grows\n\n## Signs\n\nqueue beta grows\n", encoding="utf-8")
    load_runbooks(sources["knowledge_base"].path, tmp_path / "twice.md", "Lam Do")

    report = run(
        sources, ask("knowledge", "api stopped", "c1"), call(("search_knowledge_base", {"query": "queue grows"})),
        call(("read_document", {"section": 2})),
        finding("inconclusive", [], ["C1", "C2"]), done())

    assert [c.quote for c in report.citations] == ["queue alpha grows", "queue beta grows"]


def _container(finished_minutes=-1, **changes):
    """The recorded running container with parts replaced; it last finished this long after the Alert started."""
    [c] = fx.load("docker_inspect_api_running.json")
    c["RestartCount"] = changes.pop("RestartCount", 0)
    c["State"] |= {"FinishedAt": (fx.ALERT_START + timedelta(minutes=finished_minutes)).isoformat()} | changes
    return fx.DockerSource({"api": "api"}, inspect=lambda _: [c])


STOPPED = {"Status": "exited", "ExitCode": 0}


@pytest.mark.parametrize(("docker", "hypothesis", "reason"), [
    (_container(-14, RestartCount=1), "api restarted", "same before the Alert"),
    (_container(-1, RestartCount=1, Health={"Status": "unhealthy"}), "api unhealthy", "No baseline"),  # the restart is new, health unknown
    (_container(180, **STOPPED), "api stopped", "after the Alert"),
    (_container(3, RestartCount=1), "api restarted", "after the Alert"),
    (_container(9, RestartCount=40), "api restarted", "No baseline"),  # a loop: only its last round has a time
    (_container(-1, Status="paused"), "api paused", "No baseline"),  # Docker does not say since when
    (_container(-1, **STOPPED), "api oom_killed", "does not show this state, only: stopped"),
    (_container(-180, **STOPPED), "api stopped", "long before the Alert"),
    (_container(-1, **STOPPED), "postgres (used by api) stopped", "No cited Evidence shows a symptom of this service"),
])
def test_only_the_symptom_the_hypothesis_names_can_support_it_and_only_when_new(sources, docker, hypothesis, reason):
    service, _, state = hypothesis.rpartition(") ") if ")" in hypothesis else hypothesis.partition(" ")
    asked = AIMessage(content="", tool_calls=[{"name": "ask_infra", "id": "c1", "args": {
        "service": service + ")" * (")" in hypothesis), "state_or_change": state, "signal": ""}}])

    report = run(sources | {"docker": docker}, asked, finding("supported", ["E1"]), ask("knowledge", "api x", "c2"), finding("inconclusive"), done())

    assert report.root_cause is None
    assert reason in report.findings[0].rationale


@pytest.mark.parametrize("hypothesis", ["api stopped", "API container_stopped", "api has been stopped", "api is down", "api stopped.", "api exited", "api stopped because the disk is full"])
def test_a_new_symptom_supports_the_hypothesis_however_its_state_is_written(sources, hypothesis):
    report = run(sources, ask("infra", hypothesis, "c1"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    # the Root Cause is what the Evidence shows, never the model's own words
    assert (report.verdict, report.root_cause) == ("supported", "api stopped")


@pytest.mark.parametrize(("first", "reworded"), [
    ("api stopped", "api container_stopped"), ("api stopped", "api down"), ("api down", "api stopped"), ("api stopped.", "api stopped"), ("api exited", "api stopped")])
def test_documentation_that_refuted_a_state_also_blocks_other_words_for_it(sources, first, reworded):
    report = run(sources, ask("infra", first, "c1"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("refuted", ["E1"], ["C1"]),
                 ask("infra", reworded, "c2"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]), done())

    assert report.root_cause is None


def test_a_symptom_without_a_baseline_is_shown_as_suspected(sources):
    del sources["prometheus"]
    report = run(sources, *INFRA_SUPPORTED, done())

    [g] = report.gate
    assert (g.label, g.evidence_ids) == ("suspected, not shown to be new", ["E1"])


def test_documentation_that_was_read_but_does_not_agree_is_not_called_missing(sources):
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("inconclusive", ["E1"], ["C1"]), done())

    [g] = report.gate
    assert (g.label, g.citation_ids) == ("suspected, not confirmed by documentation", ["C1"])


def test_the_gate_itself_drops_ids_that_are_not_on_the_board():
    said = [Finding(specialist=s, hypothesis="api stopped", verdict="supported", evidence_ids=["E9"], citation_ids=["C9"], rationale="") for s in ("infra", "knowledge")]

    assert apply_gate(said, [], []) == []


def test_only_cited_sections_stay_on_the_board(sources, tmp_path):
    (tmp_path / "stopped.md").write_text(RUNBOOK + "\n## Contacts\n\nAsk the canteen.\n", encoding="utf-8")
    load_runbooks(sources["knowledge_base"].path, tmp_path / "stopped.md", "Lam Do")

    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert [c.id for c in report.citations] == ["C1"]
    assert "canteen" not in report.to_markdown() + report.model_dump_json()


def test_a_restart_only_prometheus_saw_can_support_the_hypothesis(sources):
    sources |= {"docker": _container(), "prometheus": fx.prometheus(starts=[fx.ALERT_START - timedelta(minutes=1)])}

    report = run(sources, ask("infra", "api restarts_15m is 1", "c1"), call(("restart_count", {"service": "api"})), finding("supported", ["E2"]), done())

    assert (report.findings[0].hypothesis, report.findings[0].verdict) == ("api restarted", "supported")


def test_what_the_model_adds_as_signal_never_reaches_the_root_cause(sources):
    asked = AIMessage(content="", tool_calls=[{"name": "ask_infra", "id": "c1", "args": {
        "service": "api", "state_or_change": "stopped", "signal": "alice deleted the volume"}}])

    report = run(sources, asked, finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.root_cause == "api stopped"
    assert "alice" not in report.to_markdown()


def test_refuting_a_wrong_state_does_not_block_the_one_the_evidence_shows(sources):
    report = run(sources, ask("infra", "api crashed", "c1"), finding("refuted", ["E1"]),
                 ask("infra", "api down", "c2"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.root_cause == "api stopped"


def _up_until(minutes, again_at=None):
    """`up` as Prometheus records it for a service that went down this long after the Alert started."""
    down, back = (fx.ALERT_START + timedelta(minutes=m) if m is not None else None for m in (minutes, again_at))
    return fx.prometheus(lambda at: at < down or (back is not None and at >= back))


@pytest.mark.parametrize(("minutes", "again_at", "root_cause"), [
    (-8, None, "api stopped"),  # an alert rule with `for: 5m`, or an Alert typed late
    (-30, -20, None),  # another container has taken over since
    (-90, None, None),  # too long ago to be what the Alert is about
])
def test_the_baseline_is_from_before_the_symptom_not_only_before_the_alert(sources, minutes, again_at, root_cause):
    sources |= {"docker": _container(minutes, **STOPPED), "prometheus": _up_until(minutes, again_at)}
    knowledge = [call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"])] if root_cause else []

    assert run(sources, *INFRA_SUPPORTED, *knowledge, done()).root_cause == root_cause


@pytest.mark.parametrize(("state", "hypothesis"), [
    ({"ExitCode": 137, "OOMKilled": True}, "api oom_killed"), ({"ExitCode": 1}, "api crashed"), ({"ExitCode": 1}, "api restarting")])
def test_a_first_exit_under_a_restart_policy_can_pass(sources_any_exit, state, hypothesis):
    sources = sources_any_exit | {"docker": _container(-0.5, Status="restarting", RestartCount=1, **state)}

    assert run(sources, ask("infra", hypothesis, "c1"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"])).root_cause


@pytest.mark.parametrize("status", ["firing", "resolved"])
def test_an_older_alert_in_the_group_does_not_hide_a_new_symptom(sources, status):
    new = alert_from_text("api down").model_copy(update={"starts_at": fx.ALERT_START})
    old = new.model_copy(update={"starts_at": fx.ALERT_START - timedelta(hours=3), "status": status})
    sources |= {"docker": _container(-1, **STOPPED), "prometheus": _up_until(-1)}
    replies = [*INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"])]

    assert triage([old, new], TriageConfig(), model=scripted(*replies), adapters=with_logs(sources)).root_cause == "api stopped"


def _entry(**symptoms):
    return Evidence(id=f"E{len(symptoms)}", specialist="infra", tool="service_status", args={"service": "api"},
                    timestamp=fx.ALERT_START, observed_at=fx.ALERT_START, data={}, symptoms=symptoms)


def test_the_gate_itself_refuses_a_symptom_another_reading_shows_from_before_the_alert():
    new, old = _entry(restarted="new"), _entry(restarted="same before the Alert").model_copy(update={"id": "E2"})
    said = Finding(specialist="infra", hypothesis="api restarted", service="api", state_or_change="restarted", verdict="supported", evidence_ids=["E1"], rationale="")

    assert [g.label for g in apply_gate([said], [new], [])] == ["suspected, no documentation"]
    assert [g.label for g in apply_gate([said], [new, old], [])] == ["suspected, not shown to be new"]


def test_a_verdict_that_also_cites_an_invented_id_does_not_count(sources):
    report = run(sources, ask("infra", "api stopped", "c1"), finding("supported", ["E1", "E99"]), done())

    assert report.findings[0].verdict == "inconclusive" and "not on the board" in report.findings[0].rationale


def test_a_citation_id_is_never_given_to_another_passage(sources):
    report = run(sources, ask("knowledge", "api stopped", "c1"), call(SEARCH), call(READ), finding("inconclusive"),
                 ask("knowledge", "api stopped", "c2"), call(SEARCH), call(READ), finding("inconclusive", [], ["C2"]), done())

    assert [c.id for c in report.citations] == ["C2"]


def test_evidence_and_citation_pass_in_whichever_order_the_specialists_are_asked(sources):
    # the first look put E1 on the board, so the Knowledge Specialist has Evidence to compare the Runbook with
    report = run(sources, ask("knowledge", "api stopped", "c1"), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert (report.root_cause, report.stop_reason) == ("api stopped", "gate_passed")
    assert [(g.label, g.evidence_ids, g.citation_ids) for g in report.gate] == [("passed", ["E1"], ["C1"])]


@dataclass
class OtherPlatform:
    """Stands for any platform that runs services; no Docker names."""

    services: dict
    ended_at: str
    specialist: str = "infra"

    def status(self, service):
        return ServiceState(state="stopped", exit_code=0, oom_killed=False, health=None, restart_count=0, ended_at=self.ended_at, raw={})


@dataclass
class OtherMetrics:
    """Stands for any metrics platform; no PromQL."""

    services: dict
    specialist: str = "infra"

    def history(self, service, start, end):
        minutes = int((end - start) / timedelta(minutes=1))
        return History([(start + timedelta(minutes=m), True) for m in range(minutes - 2)], []), {}


def test_other_platforms_can_replace_docker_and_prometheus(sources):
    ended = (fx.ALERT_START - timedelta(minutes=1)).isoformat()
    others = {"other_platform": OtherPlatform({"api": "x"}, ended), "other_metrics": OtherMetrics({"api": "y"}),
              "knowledge_base": sources["knowledge_base"]}

    report = run(others, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert (report.verdict, report.root_cause) == ("supported", "api stopped")


def test_a_long_history_does_not_reach_the_model(sources):
    def shown_to_the_model(hours):
        [e] = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]), onset={"lookback_min": hours * 60}).evidence
        assert e.began_at is not None
        return json.dumps(compact_evidence([e]))

    assert len(shown_to_the_model(24)) == len(shown_to_the_model(1)) < 500


def _minutes(*values):
    return [fx.ALERT_START + timedelta(minutes=m) for m in values]


def test_a_stop_after_the_alert_does_not_take_the_time_of_an_earlier_crash(sources):
    crashed, back = _minutes(-1, -0.5)
    sources |= {"docker": _container(5, RestartCount=1, **STOPPED), "prometheus": fx.prometheus(lambda at: not crashed <= at < back, [back])}

    report = run(sources, *INFRA_SUPPORTED, done())

    assert report.root_cause is None
    assert "after the Alert" in report.findings[0].rationale


def test_a_restart_that_went_well_does_not_take_the_time_of_a_later_stop(sources):
    stopped, healed, stopped_again = _minutes(-12, -10, -1)
    sources |= {"docker": _container(-1, **STOPPED),
                "prometheus": fx.prometheus(lambda at: at < stopped or healed <= at < stopped_again, [healed])}

    report = run(sources, ask("infra", "api restarted", "c1"), call(("restart_count", {"service": "api"})), finding("supported", ["E2"]), done())

    assert report.root_cause is None
    assert report.findings[0].hypothesis == "api stopped"  # what took it down is tested, not how it came back
    assert report.evidence[0].symptoms["stopped"] == "new"
    assert report.evidence[1].symptoms["restarted"] == "same before the Alert"


@pytest.mark.parametrize(("state", "root_cause"), [(STOPPED, "api stopped"), ({"Status": "exited", "ExitCode": 1}, "api crashed")])
def test_a_failure_soon_after_make_up_is_new(sources_any_exit, state, root_cause):
    # `make down` for ten minutes also stops Prometheus; the start after that is no failure
    down, up_again, failed = _minutes(-22, -12, -1)
    sources = sources_any_exit | {"docker": _container(-1, **state), "prometheus": fx.prometheus(lambda at: at < failed, [up_again], not_recorded=(down, up_again))}

    report = run(sources, ask("infra", root_cause, "c1"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.root_cause == root_cause


def test_a_first_crash_after_the_alert_does_not_take_the_time_of_an_earlier_deploy(sources):
    down, back = _minutes(-10.5, -10)
    sources |= {"docker": _container(5, Status="restarting", ExitCode=1, RestartCount=1), "prometheus": fx.prometheus(lambda at: not down <= at < back, [back])}

    assert run(sources, ask("infra", "api crashed", "c1"), finding("supported", ["E1"]), done()).evidence[0].symptoms["crashed"] != "new"


@pytest.mark.parametrize("triaged_after", [0.4, 1, 3, 4.4])
def test_the_same_stop_gets_the_same_verdict_whenever_it_is_triaged(sources, triaged_after):
    # stopped for three minutes, healthy for three, stopped again; seen in a trace on the Sandbox
    stopped, healed, stopped_again = _minutes(-6 - triaged_after, -3 - triaged_after, -triaged_after)
    sources |= {"docker": _container(-triaged_after, **STOPPED),
                "prometheus": fx.prometheus(lambda at: at < stopped or healed <= at < stopped_again, [healed])}

    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.root_cause == "api stopped"


def test_a_crash_loop_read_while_the_service_is_up_is_no_root_cause_without_its_exit_code(sources_any_exit):
    # as Docker reports it between two crashes: running, exit code back to 0, healthy
    down, up_again = _minutes(-1.4, -1.2, -0.6), _minutes(-1.3, -0.9, -0.1)
    sources = sources_any_exit | {"docker": _container(-0.4, Status="running", ExitCode=0, RestartCount=9, Health={"Status": "healthy"}),
                "prometheus": fx.prometheus(lambda at: not any(a <= at < b for a, b in zip(down, up_again, strict=True)), up_again)}

    report = run(sources, ask("infra", "api restarted", "c1"), finding("supported", ["E1"]), call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert report.root_cause is None  # it may have ended with 0
    assert (report.evidence[0].data["state"], report.evidence[0].data["ended_as"]) == ("restarting", "exited")
    assert report.evidence[0].data["exit_code"] is None  # the 0 is not from the crash
