"""Seam 3 (spec #6): score() over hand-written Triage Reports, and the Scenario files it scores against."""

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sre_agent.report import Citation, Evidence, GateResult, TriageReport
from sre_agent.scoring import load_scenarios, score

ROOT = Path(__file__).parent.parent
AT = datetime(2026, 12, 27, 6, 44, 25, tzinfo=UTC)
NAMES = {"services": {"api", "worker"}, "tools": {"service_status", "restart_count"}}


@pytest.fixture
def scenario():
    return next(s for s in load_scenarios(ROOT / "scenarios", **NAMES) if s.id == "infra-outage/api-stopped")


def evidence(id="E1", tool="service_status", service="api", symptom="stopped"):
    return Evidence(id=id, specialist="infra", tool=tool, args={"service": service}, timestamp=AT, data={}, observed_at=AT,
                    symptoms={symptom: "new"} if symptom else {})


def gate(service="api", state="stopped", label="passed", evidence_ids=("E1",), citation_ids=("C1",)):
    return GateResult(hypothesis=f"{service} {state}", service=service, state=state, label=label, evidence_ids=list(evidence_ids),
                      citation_ids=list(citation_ids), verdict="supported" if label == "passed" else "inconclusive")


def report(cause=("api", "stopped"), gates=None, board=None):
    service, state = cause or (None, None)
    return TriageReport(
        alert_titles=["ServiceUnreachable"], verdict="supported" if cause else "inconclusive", stop_reason="gate_passed",
        root_cause=f"{service} {state}" if cause else None, root_cause_service=service, root_cause_state=state,
        gate=[gate()] if gates is None else gates, evidence=[evidence()] if board is None else board,
        citations=[Citation(id="C1", tool="read_document", timestamp=AT, kind="runbook", source="r.md", heading="h", quote="q")])


REFUSED = gate(label="suspected, no documentation", citation_ids=())
CASES = {
    "right, documented and proven": (report(), "pass"),
    "the required reading is on the board, but the Gate passed on another one":
        (report(gates=[gate(evidence_ids=["E2"])], board=[evidence(), evidence("E2", tool="restart_count")]), "evidence_missing"),
    "the cited reading is of another service": (report(board=[evidence(service="worker")]), "evidence_missing"),
    "the cited reading shows another symptom": (report(board=[evidence(symptom="crashed")]), "evidence_missing"),
    "right, but the Gate refused it": (report(gates=[REFUSED]), "not_trustworthy"),
    "right, but the Gate passed something else": (report(gates=[gate("worker")]), "not_trustworthy"),
    "right, but an Evidence id is not on the board": (report(gates=[gate(evidence_ids=["E1", "E9"])]), "not_trustworthy"),
    "right, but the Citation id is not on the board": (report(gates=[gate(citation_ids=["C9"])]), "not_trustworthy"),
    "right, but passed without a Citation": (report(gates=[gate(citation_ids=())]), "not_trustworthy"),
    "wrong service": (report(("worker", "stopped"), [gate("worker")], [evidence(service="worker")]), "not_trustworthy"),
    "wrong state": (report(("api", "crashed"), [gate(state="crashed")], [evidence(symptom="crashed")]), "not_trustworthy"),
    "no Root Cause, and nothing passed": (report(None, [REFUSED]), "inconclusive"),
    "no Root Cause at all": (report(None, []), "inconclusive"),
    "no Root Cause, though the Gate passed one": (report(None), "not_trustworthy"),
}


@pytest.mark.parametrize("case", CASES)
def test_score(scenario, case):
    given, expected = CASES[case]

    s = score(scenario, given)

    assert s.result == expected
    assert s.reason


@pytest.mark.parametrize(("cause", "passed", "proven", "expected"), [
    ("right", True, True, "pass"),
    ("right", True, False, "evidence_missing"),
    ("right", False, True, "not_trustworthy"),
    ("right", False, False, "not_trustworthy"),
    ("wrong", True, True, "not_trustworthy"),
    ("wrong", True, False, "not_trustworthy"),
    ("wrong", False, True, "not_trustworthy"),
    ("wrong", False, False, "not_trustworthy"),
    ("none", False, True, "inconclusive"),
    ("none", False, False, "inconclusive"),
    ("none", True, True, "not_trustworthy"),
    ("none", True, False, "not_trustworthy"),
])
def test_every_combination_scores_as_the_owner_decided(scenario, cause, passed, proven, expected):
    service = "worker" if cause == "wrong" else "api"
    given = gate(service, label="passed" if passed else "suspected, no documentation", evidence_ids=["E1" if proven else "E2"])

    s = score(scenario, report((service, "stopped") if cause != "none" else None, [given], [evidence(), evidence("E2", tool="restart_count")]))

    assert s.result == expected


def test_the_reason_names_the_missing_evidence(scenario):
    assert "service_status api stopped" in score(scenario, report(board=[evidence(service="worker")])).reason


@pytest.fixture
def copy(tmp_path):
    shutil.copytree(ROOT / "scenarios", tmp_path / "scenarios")
    return tmp_path / "scenarios"


def test_a_scenario_carries_its_alert_fault_and_pack(scenario):
    assert (scenario.fault, scenario.service, scenario.pack.reviewer) == ("fault-api-stopped", "api", "Lam Do")
    assert scenario.alert["alerts"][0]["labels"]["job"] == "api"


@pytest.mark.parametrize(("file", "old", "new"), [
    ("answer.toml", 'service = "api"', 'service = "apii"'),
    ("answer.toml", 'state = "stopped"', 'state = "stoped"'),
    ("answer.toml", 'symptom = "stopped"', 'symptom = "down"'),
    ("answer.toml", 'tool = "service_status"', 'tool = "docker_status"'),
    ("answer.toml", 'state = "stopped"', 'state = "stopped"\nstat = "x"'),
    ("answer.toml", "[[required_evidence]]", "[[evidence]]"),
    ("scenario.toml", '"api"', '"apii"'),
    ("scenario.toml", "fault-api-stopped", "reset"),
    ("alert.json", "alertname", "name"),
])
def test_a_mistake_in_a_scenario_is_an_error_that_names_the_file(copy, file, old, new):
    path = copy / "infra-outage/api-stopped" / file
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")

    with pytest.raises(ValueError, match=file.replace(".", r"\.")):
        load_scenarios(copy, **NAMES)


def test_a_missing_answer_key_or_an_empty_folder_is_an_error(copy, tmp_path):
    (copy / "infra-outage/api-stopped/answer.toml").unlink()

    with pytest.raises(ValueError, match="answer.toml"):
        load_scenarios(copy, **NAMES)
    with pytest.raises(ValueError, match="no Scenarios"):
        load_scenarios(tmp_path / "nothing", **NAMES)
