"""The Gate (ADR-0003) and the Knowledge step, through triage()."""

import json

import pytest
import test_infra_adapters as fx
from fake_model import ask, done, scripted
from langchain_core.messages import AIMessage

from sre_agent.alert import alert_from_text
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.triage import TriageConfig, triage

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


def call(tool):
    name, args = tool
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


def finding(verdict, evidence=(), citations=()):
    return AIMessage(content=json.dumps(
        {"verdict": verdict, "evidence_ids": list(evidence), "citation_ids": list(citations), "rationale": "seen"}))


def run(sources, *replies, **config):
    alert = alert_from_text("api down").model_copy(update={"starts_at": fx.ALERT_START})
    return triage([alert], TriageConfig(**config), model=scripted(*replies), adapters=sources)


INFRA_SUPPORTED = (ask("infra", "api stopped", "c1"), finding("supported", ["E1"]))


def test_evidence_and_citation_make_the_hypothesis_supported_without_the_supervisor_asking_for_documentation(sources):
    # no Supervisor reply after the Infra Finding: the Knowledge step and the stop are code, not a model choice
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C1"]))

    assert (report.verdict, report.root_cause, report.stop_reason) == ("supported", "api stopped", "gate_passed")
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
    load_runbooks(sources["knowledge_base"].path, tmp_path / "stopped.md")

    # the search finds Signs; Response was read with it and is the one cited
    report = run(sources, *INFRA_SUPPORTED, call(SEARCH), call(READ), finding("supported", ["E1"], ["C2"]))

    assert report.verdict == "supported"
    assert [c.heading for c in report.citations] == ["Service container stopped: Signs", "Service container stopped: Response"]
    md = report.to_markdown()
    assert "> Start it again." in md and "> The container state is" not in md


def test_two_sections_with_the_same_heading_keep_their_own_quotes(sources, tmp_path):
    (tmp_path / "twice.md").write_text("# Twice\n\n## Signs\n\nqueue alpha grows\n\n## Signs\n\nqueue beta grows\n", encoding="utf-8")
    load_runbooks(sources["knowledge_base"].path, tmp_path / "twice.md")

    report = run(
        sources, ask("knowledge", "api stopped", "c1"), call(("search_knowledge_base", {"query": "queue grows"})),
        call(("read_document", {"section": 2})),
        finding("inconclusive"), done())

    assert [c.quote for c in report.citations] == ["queue alpha grows", "queue beta grows"]
