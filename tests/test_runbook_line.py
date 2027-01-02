"""The Runbook line behind a Knowledge Verdict exists and fits the Evidence (#31)."""

import json
from datetime import datetime
from pathlib import Path

import pytest
import test_infra_adapters as fx
from fake_logs import log_of
from fake_model import ask, done, scripted
from langchain_core.messages import AIMessage

from sre_agent.alert import alert_from_text
from sre_agent.gate import apply_gate
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.report import NO_USABLE_ANSWER, Citation, Evidence, Finding, OpenBranch
from sre_agent.runbook_line import fitting_lines, line_problem, settled_by
from sre_agent.tree import ENDED, standing, without_root_cause
from sre_agent.triage import TriageConfig, triage

RUNBOOK = (Path(__file__).parent / "fixtures/runbook_service_unreachable.md").read_text(encoding="utf-8")  # an earlier version, so that a new one does not change these tests
SECTION = RUNBOOK.split("## Troubleshooting\n\n")[1].split("\n## ")[0]
ORDERLY = "`Exited (0)`: it shut down in an orderly way, usually because it was asked to."
FORCED = "`Exited (137)`: it was killed by force."
LOOP = "**Restarting.** It starts and fails again and again."


def evidence(state, exit_code, **data):
    return Evidence(id="E1", specialist="infra", tool="service_status", args={"service": "api"}, timestamp=fx.ALERT_START, observed_at=fx.ALERT_START,
                    data={"state": state, "exit_code": exit_code} | data, symptoms={data.get("ended_as", state): "new"})


STOPPED, FORCE_STOPPED, OOM = evidence("stopped", 0), evidence("stopped", 137), evidence("oom_killed", 137)
CRASHED, LOOPING = evidence("crashed", 1), evidence("restarting", None, ended_as="crashed")


def check(sign, board, quote=SECTION, verdict="supported", claimed=None):
    claim = Finding(specialist="knowledge", hypothesis="", service="api", state_or_change=claimed or next(iter(board.symptoms)), verdict=verdict,
                    evidence_ids=["E1"], citation_ids=["C1"], rationale="")
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=quote)
    return line_problem(claim, sign, [section], [board])[0]


@pytest.mark.parametrize(("sign", "board"), [
    (ORDERLY, STOPPED),
    ("Exited (0): it shut down in an orderly way", STOPPED),  # without Markdown, not the whole line
    ("- **`EXITED (0)`:**  it shut\n down in an orderly way", STOPPED),
    ('"Exited (0)"', STOPPED),
    (FORCED, FORCE_STOPPED), (FORCED, OOM),
    (LOOP, LOOPING), ("2. Restarting. It starts and fails again and again.", LOOPING),
    ("Any other number: the program failed by itself.", CRASHED),
    # with the line that introduces the list, and what lies between them left out
    ("Exited. The number in brackets is how the process ended. It narrows the cause but does not prove it:\n- Any other number: the program failed by itself. The log should end with an error.", CRASHED),
    ("A crash ends with a stack trace.", CRASHED),  # free text: no code or state to compare
])
def test_a_line_that_is_there_and_fits_is_accepted(sign, board):
    assert check(sign, board) is None


@pytest.mark.parametrize(("sign", "board", "reason"), [
    (FORCED, LOOPING, "no exit code"),  # the case in #31
    (FORCED, CRASHED, "exit code 1"),
    ("it was killed by force", STOPPED, "exit code 137"),  # the code is in the rest of the line
    (ORDERLY, FORCE_STOPPED, "exit code 137"),
    (LOOP, STOPPED, "restarting"),
    ("Exited (137): out of memory", OOM, "not in a section"),  # reworded
    ("No Precedent", STOPPED, "not in a section"),
    ("the", STOPPED, "several lines"),
    ("Exited (137) the program failed by itself. The log should end with an error.", CRASHED, "not in a section"),  # two halves of two lines
    ("Exited. The number in brackets is how the process ended. It narrows the cause but does not prove it:", CRASHED, "introduces a list"),
    (None, STOPPED, "missing"), ("", STOPPED, "missing"), ({"line": 1}, STOPPED, "missing"),
])
def test_a_line_that_is_not_there_or_does_not_fit_is_refused(sign, board, reason):
    assert reason in check(sign, board)


@pytest.mark.parametrize(("line", "board", "fits"), [
    ("The container state is `stopped` with exit code 0.", STOPPED, True),
    ("The container state is stopped.", CRASHED, False),
    ("`exit_code` is 1 or 2: a bad setting.", CRASHED, True),
    ("Exit codes 125, 126 and 127: it never started.", CRASHED, False),
    ("It exited 5 minutes ago and was not stopped by a person.", CRASHED, True),
    ("An exit code other than 0 means it failed.", CRASHED, True),
    ("Exit code 1 to 127: the program chose it.", CRASHED, True),
    ("`OOMKilled=true`: the container ran out of memory.", FORCE_STOPPED, False),
    ("`OOMKilled=true`: the container ran out of memory.", OOM, True),
    ("Exit code 137 and `OOMKilled` is `false`: someone ended it.", FORCE_STOPPED, True),
    ("Exit code 137 and `OOMKilled` is `false`: someone ended it.", OOM, False),
    ("**Out of memory:** find what grew.", OOM, True),
    ("**Crashed:** save the log first.", STOPPED, False),
    ("`up` is 0 and `docker compose stop` was run.", STOPPED, True),
])
def test_the_sign_of_a_line_is_read_however_it_is_written(line, board, fits):
    assert (check(line, board, quote=line) is None) == fits


def test_a_wrong_line_cannot_refute_a_state_the_evidence_shows_but_can_refute_another():
    assert "no exit code" in check(FORCED, LOOPING, verdict="refuted")
    assert check(ORDERLY, STOPPED, verdict="refuted") is None
    assert check(FORCED, STOPPED, verdict="refuted", claimed="oom_killed") is None


def whole_runbook():
    parts = RUNBOOK.split("\n## ")
    return [Citation(id=f"C{i}", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading=part.splitlines()[0], quote=part)
            for i, part in enumerate(parts, 1)]


@pytest.mark.parametrize("sign", [
    "Owner: Claude, who keeps it up to date.",  # what a small model quoted: it is there and contradicts nothing
    "someone stopped the container, on purpose or by mistake",  # a list of causes tells none of them apart
])
def test_a_line_from_elsewhere_is_refused_when_the_runbook_tells_exit_codes_apart(sign):
    claim = Finding(specialist="knowledge", hypothesis="", service="api", state_or_change="stopped", verdict="supported",
                    evidence_ids=["E1"], citation_ids=["C1", "C2"], rationale="")

    assert "tells the causes apart" in line_problem(claim, sign, whole_runbook(), [STOPPED])[0]
    # another document that sorts nothing by exit code is not held to it
    assert line_problem(claim, sign, [c for c in whole_runbook() if "Troubleshooting" not in c.heading], [STOPPED])[0] is None


def test_any_other_number_is_not_a_number_the_section_names():
    other = "Any other number: the program failed by itself."

    assert "exit code 0" in check(other, STOPPED)
    assert "exit code 137" in check(other, FORCE_STOPPED)
    assert check(other, evidence("stopped", 143))  # it was asked to end, so it did not fail by itself


@pytest.mark.parametrize("sign", ["**Up, but the service does not answer.**", "**Not listed.** The container was removed, not stopped."])
def test_a_line_about_another_status_is_refused(sign):
    assert check(sign, STOPPED)


@pytest.mark.parametrize("sign", ["**The `api` crashed:** save its log, then start it once.", "- `api crashed`: the error below it says why."])
def test_a_state_after_the_name_of_the_service_is_its_sign_too(sign):
    assert "crashed" in check(sign, STOPPED, quote=sign)
    assert check(sign, CRASHED, quote=sign) is None
    assert check("**The `api` was not stopped.**", CRASHED, quote="**The `api` was not stopped.**") is None


@pytest.mark.parametrize(("sign", "board", "fits"), [
    ("Exited (137) the process was killed (signal 9). The number does not say by whom. Go through the table below.", FORCE_STOPPED, True),  # as qwen2.5:7b copied it
    ("Exited (0) the process ended in an orderly way.", STOPPED, True),
    ('"Exited (0):"', STOPPED, True),
    ("Exited (0) the process was killed (signal 9).", STOPPED, False),  # the words of another line
    ("Exited (138) the process was killed (signal 9).", FORCE_STOPPED, False),
])
def test_a_copied_line_may_miss_a_colon_but_no_word_or_number(sign, board, fits):
    section = "- `Exited (0)`: the process ended in an orderly way.\n- `Exited (137)`: the process was killed (signal 9). The number does not say by whom. Go through the table below."
    assert (check(sign, board, section) is None) == fits


def test_a_copy_may_run_over_a_line_break_after_a_full_stop():
    wrapped = "- `Exited (0)`: it ended in an orderly way.\n  Someone asked it to.\n- `Exited (137)`: it was killed."
    assert check("it ended in an orderly way. Someone asked", STOPPED, wrapped) is None


def test_the_runbooks_table_tells_a_stop_from_a_kill():
    runbook = (Path(__file__).parent.parent / "sandbox/runbooks/service-unreachable.md").read_text(encoding="utf-8")
    section = runbook.split("## Troubleshooting\n\n")[1].split("\n## ")[0]
    rows = {name: next(line for line in section.splitlines() if start in line) for name, start in (
        ("stop", "none of the lines below"), ("force", "then `failed to exit"), ("host", "CONSTRAINT_NONE"), ("open", "none of these"), ("kill", "**killed** directly"), ("memory", "CONSTRAINT_MEMCG`"))}

    assert check(rows["stop"], STOPPED, section) is None
    assert all(check(rows[name], STOPPED, section) for name in ("kill", "memory", "force", "host", "open"))
    assert check(rows["host"], OOM, section) and check(rows["open"], CRASHED, section)
    assert check(rows["memory"], OOM, section) is None and check(rows["stop"], OOM, section)


@pytest.mark.parametrize(("board", "there", "gone"), [
    (STOPPED, ["Exited (0)"], ["Exited (137)", "Any other number"]),  # a line that names the code or the state is the one
    (FORCE_STOPPED, ["Exited (137)"], ["Exited (0)"]),
    (CRASHED, ["Any other number"], ["Exited (0)", "Exited (137)", "Restarting", "The number in brackets"]),
    (LOOPING, ["Restarting"], ["Exited (0)", "Exited (137)", "Any other number"]),
])
def test_after_a_refusal_the_lines_that_can_fit_are_offered(board, there, gone):
    claim = Finding(specialist="knowledge", hypothesis="", service="api", state_or_change=next(iter(board.symptoms)), verdict="supported", rationale="")
    offered = "\n".join(fitting_lines(claim, whole_runbook(), [board])).replace("`", "")

    assert all(t in offered for t in there) and not any(g in offered for g in gone)


def run(tmp_path, *answers, runbook=RUNBOOK):
    (tmp_path / "r.md").write_text(runbook, encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "r.md", "Lam Do")
    docker = fx.docker("docker_inspect_api_stopped.json")
    sources = {"docker": docker, "prometheus": fx.was_up(), "logs": log_of(docker), "knowledge_base": KnowledgeSource(tmp_path / "kb.db")}

    def reply(**data):
        return AIMessage(content=json.dumps({"verdict": "supported", "evidence_ids": ["E1"], "rationale": ""} | data))

    def call(name, **args):
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

    troubleshooting = 2 + RUNBOOK.split("## Troubleshooting")[0].count("\n## ")  # the title and its text are the first section
    model = scripted(ask("infra", "api stopped", "c1"), reply(), call("search_knowledge_base", query="orderly shutdown"),
                     call("read_document", section=troubleshooting), *(reply(**a) if a else AIMessage(content="") for a in answers), done())
    alert = alert_from_text("api down").model_copy(update={"starts_at": fx.ALERT_START})
    return triage([alert], TriageConfig(), model=model, adapters=sources)


def test_a_refused_line_is_tried_once_more_and_the_reason_is_in_the_report(tmp_path):
    report = run(tmp_path, {"sign": FORCED, "citation_ids": ["C6"]}, {"sign": ORDERLY, "citation_ids": ["C6"]})

    assert report.root_cause == "api stopped"
    assert any("refused the Runbook line" in p and "exit code 137" in p for p in report.model_problems)


@pytest.mark.parametrize("verdict", ["inconclusive", "refuted"])
def test_the_gate_looks_the_exit_code_up_itself_whatever_the_model_makes_of_it(tmp_path, verdict):
    # Seen with a small model: every Verdict on the same line, and "stopped by force" given as the reason to refute "stopped"
    report = run(tmp_path, *[{"sign": ORDERLY, "verdict": verdict, "citation_ids": ["C1"]}] * 2)

    assert report.root_cause == "api stopped"
    assert [c.heading.split(": ")[-1] for c in report.citations if c.id in report.gate[0].citation_ids] == ["Troubleshooting"]


@pytest.mark.parametrize("answer", [
    {"sign": "No Precedent", "verdict": "inconclusive", "rationale": "No Precedent: about another service"},
    {"sign": "No Precedent", "verdict": "refuted", "rationale": "No Precedent: about another service"},  # refused, so the reason comes first
    {"sign": "No Precedent", "verdict": "inconclusive", "rationale": "This Runbook is about another service."},
    {"sign": "", "verdict": "inconclusive", "rationale": "no precedent: about another service"},
])
def test_a_document_the_model_finds_unrelated_is_not_looked_up(tmp_path, answer):
    assert run(tmp_path, *[answer | {"citation_ids": ["C6"]}] * 2).root_cause is None


@pytest.mark.parametrize("verdict", ["supported", "inconclusive", "refuted"])
def test_an_earlier_reading_that_a_later_one_disproves_is_no_root_cause(verdict):
    # 137 fits both. The first reading had no log and went by the platform's flag; the second found the stop request
    first = evidence("oom_killed", 137)
    later = evidence("stopped", 137).model_copy(update={"id": "E2", "symptoms": {"stopped": "new", "oom_killed": "unknown"}})
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=SECTION)

    def gate(state):
        said = [Finding(specialist=who, hypothesis=f"api {state}", service="api", state_or_change=state, verdict=v, evidence_ids=["E1", "E2"],
                        citation_ids=["C1"], rationale="") for who, v in (("infra", "supported"), ("knowledge", verdict))]
        return [g.label for g in apply_gate(said, [first, later], [section])]

    assert "passed" not in gate("oom_killed")
    assert gate("stopped") == ["passed"]


PROVEN_STOP = ({"state": "stopped", "log_events": {"stop_requested": "t", "force_killed": "t"}}, {"stopped": "new", "oom_killed": "unknown"})
STOP_WITHOUT_HISTORY = (PROVEN_STOP[0], {"stopped": "unknown", "oom_killed": "unknown"})
NOTHING_IN_A_COMPLETE_LOG = ({"state": "exited"}, {"exited": "new", "oom_killed": "unknown"})
FLAG_ALONE = ({"state": "oom_killed"}, {"oom_killed": "new"})
FLAG_BESIDE_AN_ERROR = ({"state": "oom_killed", "log_events": {"app_error": "t"}}, {"oom_killed": "new"})
CAME_BACK = ({"state": "running", "ended_as": "exited", "oom_killed": False}, {"exited": "new"})
KERNEL_LOG = ({"state": "oom_killed", "log_events": {"out_of_memory": "t"}}, {"oom_killed": "new"})


@pytest.mark.parametrize("latest_first", [False, True])
@pytest.mark.parametrize(("one", "other", "passing"), [
    (PROVEN_STOP, FLAG_ALONE, ["stopped"]),
    (PROVEN_STOP, FLAG_BESIDE_AN_ERROR, ["stopped"]),
    (STOP_WITHOUT_HISTORY, FLAG_ALONE, []),
    (NOTHING_IN_A_COMPLETE_LOG, FLAG_ALONE, []),
    (NOTHING_IN_A_COMPLETE_LOG, FLAG_BESIDE_AN_ERROR, []),
    (CAME_BACK, FLAG_ALONE, []),
    (KERNEL_LOG, FLAG_ALONE, ["oom_killed"]),
    (FLAG_ALONE, FLAG_ALONE, ["oom_killed"]),
])
def test_the_memory_flag_does_not_stand_against_a_reading_that_had_the_log(one, other, passing, latest_first):
    # one exit read twice, and a log failed on one of them: only then is the platform's flag taken for the cause
    board = [evidence(**{"exit_code": 137, "oom_killed": True, "finished_at": "t"} | data).model_copy(update={"id": i, "symptoms": symptoms, "confirmed": {data.get("ended_as", data["state"]): None}})
             for i, (data, symptoms) in zip(("E1", "E2"), (other, one) if latest_first else (one, other), strict=True)]
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=SECTION)

    def passes(state):
        said = [Finding(specialist=who, hypothesis=f"api {state}", service="api", state_or_change=state, verdict="supported",
                        evidence_ids=["E1", "E2"], citation_ids=["C1"], rationale="") for who in ("infra", "knowledge")]
        return [g.label for g in apply_gate(said, board, [section])] == ["passed"]

    assert [state for state in ("stopped", "oom_killed") if passes(state)] == passing
    # the report does not contradict the Gate
    assert {c.what for c in without_root_cause(board, {}).confirmed} == {one[0].get("ended_as", one[0]["state"])}


def test_a_restart_that_clears_the_memory_flag_is_no_proof_against_it():
    flag = evidence(exit_code=None, state="restarting", ended_as="oom_killed", oom_killed=True, finished_at="t")
    unread = [OpenBranch(service="api", what="out_of_memory", why="could not be read", next_check="")]
    back = evidence(exit_code=None, state="running", ended_as="exited", oom_killed=False, finished_at="t").model_copy(update={"id": "E2", "unknown": unread})

    assert standing([flag, back]) == [flag, back]


NO_LINE_FOR_IT = RUNBOOK.replace("Exited (0)", "Exited (3)")  # so the Gate has nothing to look up and the model's answer counts


def test_no_answer_after_a_refused_line_counts_as_a_silent_model(tmp_path):
    report = run(tmp_path, {"sign": FORCED, "citation_ids": ["C6"]}, *[None] * 3)

    assert report.root_cause is None and NO_USABLE_ANSWER in report.findings[-1].rationale


def test_a_second_wrong_line_is_downgraded(tmp_path):
    report = run(tmp_path, *[{"sign": FORCED, "citation_ids": ["C6"]}] * 2, runbook=NO_LINE_FOR_IT)

    assert report.root_cause is None
    assert report.findings[-1].verdict == "inconclusive" and "refused" in report.findings[-1].rationale


def test_the_citation_is_the_section_that_holds_the_line(tmp_path):
    report = run(tmp_path, {"sign": ORDERLY, "citation_ids": ["C1"]})

    assert report.root_cause == "api stopped"
    [c] = report.citations
    assert c.heading.endswith("Troubleshooting") and report.gate[0].citation_ids == [c.id]


BY_CODE = "- `Exited (0)`: orderly.\n- `Exited (137)`: killed.\n- Any other number: look for an error at the end of its own log."
WITHOUT_OTHERS = BY_CODE.rsplit("\n", 1)[0]
UNPROVEN = evidence("exited", 1)


@pytest.mark.parametrize(("board", "claimed", "quote", "rationale", "settled"), [
    (CRASHED, "crashed", BY_CODE, "", True),
    (LOOPING, "crashed", BY_CODE, "", False),  # without an exit code there is nothing to look up
    (UNPROVEN, "crashed", BY_CODE, "", False),  # the logs do not prove a crash
    (UNPROVEN, "exited", BY_CODE, "", False),
    (STOPPED, "crashed", BY_CODE, "", False),
    (CRASHED, "crashed", WITHOUT_OTHERS, "", False),
    (CRASHED, "crashed", BY_CODE + "\n- `Exited (1)`: a wrong setting.", "", True),  # its own line
    (CRASHED, "crashed", BY_CODE, "No Precedent.", False),
])
def test_a_proven_crash_fits_the_line_for_any_other_exit_code_whatever_the_model_concludes(board, claimed, quote, rationale, settled):
    # seen with qwen2.5:7b: it quoted this line, wrote that it fits exit code 1, and answered "refuted"
    said = Finding(specialist="knowledge", hypothesis="", service="api", state_or_change=claimed, verdict="refuted",
                   evidence_ids=["E1"], citation_ids=["C1"], rationale=rationale)
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=quote)

    assert settled_by(said, [section], [board]) == (["C1"] if settled else [])


@pytest.mark.parametrize(("line", "refused"), [
    ("`worker crashed`: the error below it says why.", True),
    ("`api crashed`: the error below it says why.", False),
    ("`api crashed` or `worker crashed`: the error below it says why.", False),
    ("`crashed`: the `worker` may wait for it.", False),
    ("`worker crashed`: the error below it says why. An error about `api` points there.", False),
])
def test_a_line_about_another_service_is_refused(line, refused):
    said = Finding(specialist="knowledge", hypothesis="", service="api", state_or_change="crashed", verdict="supported",
                   evidence_ids=["E1"], citation_ids=["C1"], rationale="")
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=line)

    problem, _ = line_problem(said, line, [section], [CRASHED], ["api", "worker"])

    assert (problem is not None and "about worker, not api" in problem) == refused


RUNNING_AGAIN = evidence("running", None).model_copy(update={"symptoms": {}})


@pytest.mark.parametrize(("later", "passing"), [
    (UNPROVEN, True),  # its log could not be read the second time
    (RUNNING_AGAIN, True),
    (STOPPED, False),  # disproves it
])
def test_a_later_reading_that_knows_less_does_not_take_the_proof_away(later, passing):
    board = [CRASHED, later.model_copy(update={"id": "E2"})]
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=BY_CODE)
    said = [Finding(specialist=who, hypothesis="api crashed", service="api", state_or_change="crashed", verdict=verdict, evidence_ids=["E1"],
                    citation_ids=["C1"], rationale="") for who, verdict in (("infra", "supported"), ("knowledge", "refuted"))]

    assert ("passed" in [g.label for g in apply_gate(said, board, [section])]) == passing


BEFORE, AFTER = "2026-12-28T09:00:00+00:00", "2026-12-28T09:30:00+00:00"
HELD_BACK = "suspected, a service it depends on failed first"
UNCLEAR = "suspected, which service failed first is not clear"


def reading_of(service, state, exit_code, finished_at, onset="new", **over):
    symptoms = {state if state in ENDED else "crashed": onset} if state != "running" else {}
    data = {"ended_as": "crashed"} if state == "restarting" else {}
    return evidence(state, exit_code, finished_at=finished_at, **data).model_copy(update={"id": "E2", "args": {"service": service}, "symptoms": symptoms} | over)


@pytest.mark.parametrize(("others", "label"), [
    ([reading_of("redis", "stopped", 0, BEFORE)], HELD_BACK),
    ([reading_of("redis", "exited", 1, BEFORE)], HELD_BACK),  # that it was down is enough
    ([reading_of("redis", "stopped", 0, BEFORE, "long before the Alert")], HELD_BACK),
    ([reading_of("redis", "stopped", 0, BEFORE, "unknown")], HELD_BACK),
    ([reading_of("redis", "stopped", 0, BEFORE), reading_of("redis", "exited", 0, BEFORE, id="E3")], HELD_BACK),  # its log failed the second time
    ([reading_of("redis", "stopped", 0, BEFORE), reading_of("redis", "running", None, BEFORE, id="E3")], HELD_BACK),  # started again since
    ([reading_of("redis", "stopped", 137, AFTER, confirmed={"stop_requested": datetime.fromisoformat(BEFORE)})], HELD_BACK),
    ([reading_of("redis", "restarting", 1, AFTER)], HELD_BACK),  # a loop, and nothing says when it began
    ([reading_of("redis", "restarting", 1, AFTER, began_at=datetime.fromisoformat(AFTER))], "passed"),
    ([reading_of("redis", "stopped", 0, AFTER)], "passed"),
    ([reading_of("redis", "running", None, BEFORE)], "passed"),
    ([reading_of("redis", "stopped", 0, None)], "passed"),
    ([reading_of("redis", "running", None, None), reading_of("worker", "stopped", 0, BEFORE, id="E3")], "passed"),  # api does not need the worker
    ([], UNCLEAR),  # nobody could read it
    ([reading_of("redis", "paused", 0, None, symptoms={"paused": "unknown"})], UNCLEAR),
    ([reading_of("redis", "running", None, None, symptoms={"unhealthy": "unknown"})], UNCLEAR),
])
def test_a_crash_is_not_the_root_cause_when_a_service_it_depends_on_failed_first(others, label):
    crash = evidence("crashed", 1, finished_at="2026-12-28T09:10:00+00:00")
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=BY_CODE)
    said = [Finding(specialist=who, hypothesis="api crashed", service="api", state_or_change="crashed", verdict="supported",
                    evidence_ids=["E1"], citation_ids=["C1"], rationale="") for who in ("infra", "knowledge")]

    assert [g.label for g in apply_gate(said, [crash, *others], [section], {"api": ["redis"]})] == [label]


@pytest.mark.parametrize(("redis_stopped", "labels"), [
    ("2026-12-28T08:50:00+00:00", [HELD_BACK, "passed"]),
    ("2026-12-28T09:10:00+00:00", [UNCLEAR, UNCLEAR]),  # the loop's record can begin with a restart that had another reason
    ("2026-12-28T09:40:00+00:00", ["passed", "passed"]),
])
def test_what_failed_during_a_crash_loop_is_neither_blamed_nor_cleared(redis_stopped, labels):
    loop = evidence("restarting", 1, ended_as="crashed", finished_at=AFTER).model_copy(update={"began_at": datetime.fromisoformat(BEFORE), "symptoms": {"crashed": "new"}})
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote="Read the log.")
    said = [Finding(specialist=who, hypothesis=f"{service} {state}", service=service, state_or_change=state, verdict="supported", evidence_ids=[e],
                    citation_ids=["C1"], rationale="") for service, state, e in (("api", "crashed", "E1"), ("redis", "stopped", "E2")) for who in ("infra", "knowledge")]

    gate = apply_gate(said, [loop, reading_of("redis", "stopped", 0, redis_stopped)], [section], {"api": ["redis"]})

    assert [g.label for g in gate] == labels


@pytest.mark.parametrize("quote", [BY_CODE, BY_CODE + "\n- `Exited (1)`: a wrong setting."])
def test_a_second_service_that_ended_leaves_the_crash_to_the_models_verdict(quote):
    said = Finding(specialist="knowledge", hypothesis="", service="api", state_or_change="crashed", verdict="refuted",
                   evidence_ids=["E1"], citation_ids=["C1"], rationale="")
    section = Citation(id="C1", tool="read_document", timestamp=fx.ALERT_START, kind="runbook", source="r.md", heading="h", quote=quote)

    assert settled_by(said, [section], [CRASHED, STOPPED.model_copy(update={"id": "E2", "args": {"service": "redis"}})]) == []
