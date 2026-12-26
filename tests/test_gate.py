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
READ = ("read_document_section", {"section": 1})


@pytest.fixture
def sources(tmp_path):
    (tmp_path / "stopped.md").write_text(RUNBOOK, encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "stopped.md", reviewer="Lam Do")
    return {"docker": fx.docker("docker_inspect_api_stopped.json"), "knowledge_base": KnowledgeSource(tmp_path / "kb.db")}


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
