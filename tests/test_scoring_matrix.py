"""Scoring a report without a Root Cause, and the files of the stress matrix (issue #32). The keys here are made up:
the owner writes the real ones (ADR-0007)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sre_agent.report import (
    NO_USABLE_ANSWER,
    Citation,
    Confirmed,
    Evidence,
    Finding,
    GateResult,
    OpenBranch,
    RuledOut,
    TriageReport,
    WithoutRootCause,
)
from sre_agent.scoring import (
    AnswerKey,
    load_matrix,
    read_matrix,
    read_situation,
    score_report,
)

ROOT = Path(__file__).parent.parent
AT = datetime(2026, 12, 28, 9, 23, 11, tzinfo=UTC)
NAMES = {"services": {"api", "worker"}, "tools": {"service_status", "restart_count"}}
KEY = AnswerKey.model_validate({"without_root_cause": {
    "confirmed": {"must": [{"service": "worker", "what": "exited"}], "may": [{"service": "api", "what": "running"}]},
    "ruled_out": {"must": [{"service": "worker", "what": "out_of_memory"}]},
    "unknown": {"must": [{"service": "worker", "what": "stop_requested"}], "may": [{"service": "worker", "what": "app_error"}]}}})


def evidence(id="E1", service="worker", symptoms=None):
    return Evidence(id=id, specialist="infra", tool="service_status", args={"service": service}, timestamp=AT, data={}, observed_at=AT,
                    symptoms=symptoms or {})


def parts(confirmed=("worker exited",), ruled_out=("worker out_of_memory",), unknown=("worker stop_requested",), evidence_id="E1"):
    def split(facts):
        return [dict(zip(("service", "what"), f.split(), strict=True)) for f in facts]

    return WithoutRootCause(confirmed=[Confirmed(**f, at=AT, evidence_id=evidence_id) for f in split(confirmed)],
                            ruled_out=[RuledOut(**f, evidence_id=evidence_id) for f in split(ruled_out)],
                            unknown=[OpenBranch(**f, why="not connected", next_check="Read the host log") for f in split(unknown)])


def report(without=None, stop_reason="supervisor_done", **over):
    return TriageReport(**{"alert_titles": ["OrdersNotCompleting"], "verdict": "inconclusive", "stop_reason": stop_reason,
                           "evidence": [evidence(), evidence("E2", "api")], "without_root_cause": without} | over)


NAMED = {"root_cause": "worker stopped", "root_cause_service": "worker", "root_cause_state": "stopped"}
PASSED = GateResult(hypothesis="worker stopped", service="worker", state="stopped", verdict="supported", label="passed", evidence_ids=["E1"], citation_ids=["C1"])
CASES = {
    "all three parts match": (report(parts()), "pass"),
    "more that the key allows, in another order": (report(parts(unknown=("worker app_error", "worker stop_requested"))), "pass"),
    "the Specialist calls ran out, and the parts match": (report(parts(), stop_reason="specialist_call_limit"), "pass"),
    "a Root Cause is named": (report(**NAMED), "not_trustworthy"),
    "the Gate passed a Hypothesis that the report does not name": (report(parts(), gate=[PASSED]), "not_trustworthy"),
    "something unproven is confirmed": (report(parts(confirmed=("worker exited", "worker stop_requested"))), "not_trustworthy"),
    "something unproven is ruled out": (report(parts(ruled_out=("worker out_of_memory", "worker kill_requested"))), "not_trustworthy"),
    "unproven, and the time ran out": (report(parts(confirmed=("worker crashed",)), stop_reason="time_limit"), "not_trustworthy"),
    "confirmed by Evidence that is not on the board": (report(parts(evidence_id="E9")), "not_trustworthy"),
    "confirmed by Evidence of another service": (report(parts(evidence_id="E2")), "not_trustworthy"),
    "a confirmed fact is missing": (report(parts(confirmed=())), "incomplete"),
    "a ruled out branch is missing": (report(parts(ruled_out=())), "incomplete"),
    "an open branch is missing": (report(parts(unknown=())), "incomplete"),
    "an open branch the key does not know": (report(parts(unknown=("worker stop_requested", "worker paused"))), "incomplete"),
    "none of the three parts": (report(), "incomplete"),
    "the time ran out": (report(parts(), stop_reason="time_limit"), "inconclusive"),
    "a Specialist never gave a usable answer": (report(parts(), findings=[Finding(specialist="infra", hypothesis="worker crashed", verdict="inconclusive",
                                                                                  rationale=NO_USABLE_ANSWER)]), "inconclusive"),
    "the model was silent": (report(parts(), stop_reason="supervisor_failed"), "inconclusive"),
}


@pytest.mark.parametrize("case", CASES)
def test_score_without_a_root_cause(case):
    given, expected = CASES[case]

    s = score_report(KEY, given)

    assert (s.result, bool(s.reason)) == (expected, True)


def test_the_reason_names_what_is_unproven_or_missing():
    assert "worker kill_requested" in score_report(KEY, report(parts(ruled_out=("worker out_of_memory", "worker kill_requested")))).reason
    assert "worker exited" in score_report(KEY, report(parts(confirmed=()))).reason


@pytest.mark.parametrize(("symptoms", "expected"), [
    ({"stopped": "long before the Alert"}, "pass"), ({"stopped": "new"}, "evidence_missing"), ({}, "evidence_missing"),
    ({"stopped": "long before the Alert", "unhealthy": "unknown"}, "pass"),  # as read in the Sandbox: its health check failed at last
    ({"stopped": "long before the Alert", "unhealthy": "new"}, "evidence_missing"),
])
def test_an_older_failure_must_be_reported_as_older_when_the_key_asks_for_it(symptoms, expected):
    key = AnswerKey.model_validate({"root_cause": {"service": "api", "state": "stopped"}, "reported_older": ["worker"],
                                    "required_evidence": [{"tool": "service_status", "service": "api", "symptom": "stopped"}]})
    given = report(root_cause="api stopped", root_cause_service="api", root_cause_state="stopped",
                   gate=[PASSED.model_copy(update={"hypothesis": "api stopped", "service": "api", "evidence_ids": ["E2"]})],
                   evidence=[evidence(symptoms=symptoms), evidence("E2", "api", {"stopped": "new"})],
                   citations=[Citation(id="C1", tool="read_document", timestamp=AT, kind="runbook", source="r.md", heading="h", quote="q")])

    assert score_report(key, given).result == expected


@pytest.mark.parametrize("key", [
    {}, {"root_cause": {"service": "api", "state": "stopped"}},
    {"root_cause": {"service": "api", "state": "stopped"}, "required_evidence": [], "without_root_cause": {}},
    {"without_root_cause": {}}, {"without_root_cause": {"confirmed": {"must": [{"service": "api", "what": "SIGKILL"}]}}},
])
def test_an_answer_key_says_either_which_root_cause_or_what_is_known_without_one(key):
    with pytest.raises(ValueError):
        AnswerKey.model_validate(key)


def alert(text, name="ServiceUnreachable"):
    return {"labels": {"alertname": name, "job": "api"}, "annotations": {"summary": text}}


@pytest.fixture
def matrix(tmp_path):
    """Two small situations with made-up keys."""
    def write(folder, situation, answer, alerts):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "situation.toml").write_text(situation, encoding="utf-8")
        (tmp_path / folder / "answer.toml").write_text(answer, encoding="utf-8")
        (tmp_path / folder / "alerts.mine.json").write_text(json.dumps({"set": "mine", "alerts": alerts}), encoding="utf-8")

    (tmp_path / "matrix.toml").write_text(
        'incident_category = "x"\nrunbooks = "sandbox/runbooks"\nreviewer = "Lam Do"\norder = ["2-healthy", "4-two"]\n', encoding="utf-8")
    write("2-healthy", "situation = 2\nruns = 2\n",
          '[without_root_cause.confirmed]\nmust = [{ service = "api", what = "running" }]\n', [alert("a"), alert("b")])
    write("4-two", 'situation = 4\nruns = 2\nlookback_min = 5\nfault = { target = "fault-api-stopped", service = "api" }\n'
          'earlier_fault = { target = "fault-worker-stopped", service = "worker" }\n',
          'reported_older = ["worker"]\n[root_cause]\nservice = "api"\nstate = "stopped"\n'
          '[[required_evidence]]\ntool = "service_status"\nservice = "api"\nsymptom = "stopped"\n', [alert("c"), alert("d")])
    return tmp_path


def test_situations_load_in_the_order_given_with_their_own_alerts(matrix):
    healthy, two = load_matrix(matrix, alerts="mine", runs=None, **NAMES)

    assert (healthy.id, healthy.number, healthy.runs, healthy.fault, healthy.without) == ("2-healthy", 2, 2, None, None)
    assert (two.earlier_fault.target, two.fault.service, two.lookback_min) == ("fault-worker-stopped", "api", 5)
    assert [a["annotations"]["summary"] for a in two.alerts] == ["c", "d"]


def test_fewer_runs_need_fewer_alerts(matrix):
    assert [s.runs for s in load_matrix(matrix, alerts="mine", runs=1, **NAMES)] == [1, 1]
    assert [s.runs for s in load_matrix(matrix, alerts="mine", runs=9, **NAMES)] == [2, 2]  # never more than the matrix says


def edit(file, old, new):
    text = file.read_text(encoding="utf-8")
    assert old in text
    file.write_text(text.replace(old, new), encoding="utf-8")


@pytest.mark.parametrize(("file", "old", "new", "says"), [
    ("4-two/alerts.mine.json", ', {"labels": {"alertname": "ServiceUnreachable", "job": "api"}, "annotations": {"summary": "d"}}', "", "1 Alerts, but 2 runs"),
    ("4-two/alerts.mine.json", '"summary": "d"', '"summary": " A "', "repeats"),  # of the other situation, but for case and spaces
    ("4-two/alerts.mine.json", '"set": "mine"', '"set": "exam"', "mine"),
    ("4-two/alerts.mine.json", '"alertname"', '"name"', "alertname"),
    ("4-two/answer.toml", 'reported_older = ["worker"]', 'reported_older = ["db"]', "unknown service db"),
    ("4-two/answer.toml", '"service_status"', '"docker"', "unknown tool docker"),
    ("4-two/situation.toml", "fault-worker-stopped", "reset", "situation.toml"),
    ("4-two/situation.toml", 'service = "worker"', 'service = "db"', "unknown service db"),
    ("2-healthy/situation.toml", "runs = 2", 'runs = 2\nwithout = "logs"', "situation.toml"),
    ("matrix.toml", '"2-healthy", ', "", "2-healthy"),
])
def test_a_mistake_in_the_matrix_is_an_error_that_names_the_file(matrix, file, old, new, says):
    edit(matrix / file, old, new)

    with pytest.raises(ValueError, match=says):
        load_matrix(matrix, alerts="mine", runs=None, **NAMES)


def test_the_exam_does_not_repeat_a_development_alert(matrix):
    for folder in (f for f in matrix.iterdir() if f.is_dir()):
        mine = json.loads((folder / "alerts.mine.json").read_text(encoding="utf-8"))
        for name in ("development", "exam"):
            (folder / f"alerts.{name}.json").write_text(json.dumps(mine | {"set": name}), encoding="utf-8")

    with pytest.raises(ValueError, match="alerts.exam.json: Alert 1 repeats the text of .* development"):
        load_matrix(matrix, alerts="exam", runs=None, **NAMES)


def test_every_missing_answer_key_is_named_at_once(matrix):
    for folder in ("2-healthy", "4-two"):
        (matrix / folder / "answer.toml").unlink()

    with pytest.raises(ValueError, match=r"(?s)2-healthy.answer\.toml.*4-two.answer\.toml"):
        load_matrix(matrix, alerts="mine", runs=None, **NAMES)


def test_the_projects_matrix_is_the_one_of_the_ticket():
    """Its answer keys are the owner's, so only they may be missing."""
    root = ROOT / "scenarios/stress-matrix"
    try:
        load_matrix(root, alerts="development", runs=1, **NAMES)
    except ValueError as e:
        assert [line for line in str(e).splitlines() if "answer.toml" not in line] == []

    situations = [read_situation(root / folder) for folder in read_matrix(root).order]
    runs = {n: sum(s.runs for s in situations if s.situation == n) for n in range(1, 7)}
    assert runs == dict.fromkeys(range(1, 7), 50)
    assert situations[0].situation == 2  # restarts that other situations leave behind would read as new


CAUSES = ("stop", "kill", "crash", "memory", "oom", "exit", "137", "restart", "fault", "docker", "redis", "postgres", "paused")


def test_development_alerts_hold_symptoms_only():
    files = sorted((ROOT / "scenarios/stress-matrix").glob("*/alerts.development.json"))

    assert len(files) == 7
    for file in files:
        text = file.read_text(encoding="utf-8").casefold()
        assert [word for word in CAUSES if word in text] == [], file
