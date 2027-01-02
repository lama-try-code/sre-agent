"""The Gate (ADR-0003): code, not a model, decides whether a Hypothesis is supported."""

from datetime import UTC, datetime

from sre_agent.onset import ONSET_SLACK
from sre_agent.report import Citation, Evidence, Finding, GateResult, Onset
from sre_agent.runbook_line import PROVEN_ENDS, settled_by
from sre_agent.tree import ENDED, UNEXPLAINED, standing


def onset_on(board: list[Evidence], finding: Finding) -> Onset | None:
    """When the claimed state began, by every reading on the board; None when none shows it. One reading that shows it
    from before the Alert outweighs one that calls it new: in a restart loop each exit looks new by itself."""
    board = standing(board)
    readings = [e for e in board if e.args.get("service") == finding.service and "exit_code" in e.data]
    if readings and any(readings[-1].symptoms.get(s) == "new" for s in PROVEN_ENDS if s != finding.state_or_change) and readings[-1].onset_of(finding) != "new":
        return "unknown"  # it ended another way: an earlier reading had less of the log
    onsets = [onset for e in board if (onset := e.onset_of(finding))]
    return next((o for o in ("same before the Alert", "long before the Alert", "new") if o in onsets), onsets[0] if onsets else None)


def failed_first(board: list[Evidence], finding: Finding, depends_on: dict[str, list[str]]) -> dict[str, Evidence]:
    """The services this crashed one depends on, by the owner's configuration, that failed before it, with the reading that shows
    it. The crash is true, but why it happened may lie there, so it is not the Root Cause.

    shortcut: a bug of its own while a dependency is down is held back too; only the application's log could tell them apart."""
    needed = depends_on.get(finding.service, []) if finding.state_or_change == "crashed" else []
    crash = _crash_times(board, finding.service) if needed else None
    found: dict[str, Evidence] = {}
    for e in _failures(board, needed) if crash else ():
        name = e.args["service"]
        if _failed_at(e) < crash[0] and (name not in found or PROVEN_ENDS & e.symptoms.keys()):
            found[name] = e
    return found


def order_unclear(board: list[Evidence], finding: Finding, depends_on: dict[str, list[str]]) -> list[str]:
    """The services that failed together with this one, where one depends on the other and nothing says which was first.

    A loop's record can begin with a restart that had another reason, so a dependency that failed after it began may still be
    behind the crash. Nothing says since when a service is paused, unhealthy or not there. Neither side is the Root Cause then."""
    if finding.state_or_change not in ENDED:
        return []

    def during_the_loop(service: str, dependency: str) -> bool:
        crash = _crash_times(board, service)
        return bool(crash) and any(crash[0] <= _failed_at(e) < crash[1] for e in _failures(board, [dependency]))

    needed = depends_on.get(finding.service, []) if finding.state_or_change == "crashed" else []
    states = [e for e in board if "exit_code" in e.data]
    # it runs, or it ended at a known time; of any other state, and of one nobody could read, nothing says since when
    dated = {e.args["service"] for e in states} - {e.args["service"] for e in states if e.symptoms.keys() - {*ENDED, "restarted"}}
    return [*(d for d in needed if d not in dated or during_the_loop(finding.service, d)),
            *(s for s, needs in depends_on.items() if finding.service in needs and during_the_loop(s, finding.service))]


def _crash_times(board: list[Evidence], service: str) -> tuple[datetime, datetime] | None:
    """The first and the last crash; the same one unless it is in a loop."""
    crash = next((e for e in reversed(standing(board)) if e.args.get("service") == service and "crashed" in e.symptoms and e.data.get("finished_at")), None)
    if crash is None:
        return None
    last = datetime.fromisoformat(crash.data["finished_at"])
    return min(last, crash.began_at + ONSET_SLACK) if crash.data["state"] == "restarting" and crash.began_at else last, last


def _failures(board: list[Evidence], services: list[str]) -> list[Evidence]:
    """The readings that show one of these services ended: it is still down, or it runs again and ended in this incident."""
    return [e for e in standing(board) if e.args.get("service") in services and e.data.get("finished_at") and "exit_code" in e.data
            and (ended := [e.symptoms[s] for s in ENDED if s in e.symptoms]) and (e.data["exit_code"] is not None or "new" in ended)]


def _failed_at(e: Evidence) -> datetime:
    """When a service stopped being of use: from the request to stop, and in a loop from the first failure."""
    times = [datetime.fromisoformat(e.data["finished_at"]), e.confirmed.get("stop_requested")]
    if e.data["state"] == "restarting":  # nothing says when the loop began: it may have been first
        times.append(e.began_at or datetime.min.replace(tzinfo=UTC))
    return min(t for t in times if t)


def to_check_first(findings: list[Finding], board: list[Evidence], depends_on: dict[str, list[str]]) -> list[tuple[str, str]]:
    """The service and state of each such dependency that can be the Root Cause and that nobody was asked about."""
    asked = {(f.service, f.state_or_change) for f in findings}
    causes = [(name, s) for f in findings if f.verdict == "supported" for name, e in failed_first(board, f, depends_on).items()
              for s in ENDED if s in PROVEN_ENDS and e.symptoms.get(s) == "new"]
    return [c for c in dict.fromkeys(causes) if c not in asked]


def apply_gate(findings: list[Finding], board: list[Evidence], citations: list[Citation],
               depends_on: dict[str, list[str]] | None = None) -> list[GateResult]:
    """One result per Hypothesis that has something behind it. Ids that are not on the board count for nothing."""
    citations_on_board = {c.id for c in citations}
    results = []
    for claim in dict.fromkeys(f.about for f in findings):
        about = [f for f in findings if f.about == claim]
        claimed = {"hypothesis": about[0].hypothesis, "service": about[0].service, "state": about[0].state_or_change}
        settled = {id(f): ids for f in about if f.specialist == "knowledge" and (ids := settled_by(f, citations, board))}
        refuted = any(f.verdict == "refuted" and id(f) not in settled for f in about)
        shown = {e.id for e in board if e.onset_of(about[0])}  # the claimed state, not just anything about the service
        new = onset_on(board, about[0]) == "new"
        # Evidence counts by what it shows, whichever Specialist cites it: the Knowledge Specialist may be asked first
        evidence = _ids([f.evidence_ids for f in about if f.verdict == "supported"], shown) if new else []
        documented = _ids([settled.get(id(f), f.citation_ids) for f in about if id(f) in settled or (f.specialist == "knowledge" and f.verdict == "supported")],
                          citations_on_board)
        not_new = [] if new else _ids([f.evidence_ids for f in about], shown)
        leads = _ids([f.citation_ids for f in about if f.specialist == "knowledge"], citations_on_board)
        if evidence and refuted:
            # asking until a Specialist agrees must not work: seen with qwen2.5:7b, which gave both Verdicts on one Runbook
            results.append(GateResult(**claimed, verdict="inconclusive", label="contradicted, findings disagree",
                                      evidence_ids=evidence, citation_ids=_ids([f.citation_ids for f in about], citations_on_board)))
        elif evidence and (about[0].state_or_change == "exited" or (documented and about[0].state_or_change in UNEXPLAINED)):
            # that it ended is a clue: without Evidence of why, no documentation makes it a Root Cause
            results.append(GateResult(**claimed, verdict="inconclusive", label="suspected, why it ended is not proven",
                                      evidence_ids=evidence, citation_ids=leads))
        elif evidence and failed_first(board, about[0], depends_on or {}):
            results.append(GateResult(**claimed, verdict="inconclusive", label="suspected, a service it depends on failed first",
                                      evidence_ids=evidence, citation_ids=leads))
        elif evidence and order_unclear(board, about[0], depends_on or {}):
            results.append(GateResult(**claimed, verdict="inconclusive", label="suspected, which service failed first is not clear",
                                      evidence_ids=evidence, citation_ids=leads))
        elif evidence and documented:
            results.append(GateResult(**claimed, verdict="supported", label="passed",
                                      evidence_ids=evidence, citation_ids=documented))
        elif evidence:
            results.append(GateResult(**claimed, verdict="inconclusive", label="suspected, not confirmed by documentation" if leads else "suspected, no documentation",
                                      evidence_ids=evidence, citation_ids=leads))
        elif not_new and not refuted:
            results.append(GateResult(**claimed, verdict="inconclusive", label="suspected, not shown to be new",
                                      evidence_ids=not_new, citation_ids=leads))
        elif leads and not refuted:
            results.append(GateResult(**claimed, verdict="inconclusive", label="lead, no evidence",
                                      evidence_ids=[], citation_ids=leads))
    return results


def undocumented(findings: list[Finding]) -> list[Finding]:
    """The first Finding of each Hypothesis that Evidence supports and the Knowledge Specialist has not been asked about since.
    Not of "exited": no documentation can make that pass."""
    first: dict[str, int] = {}
    for i, f in enumerate(findings):
        if f.specialist != "knowledge" and f.verdict == "supported" and f.state_or_change != "exited":
            first.setdefault(f.about, i)
    return [findings[i] for claim, i in first.items()
            if not any(f.specialist == "knowledge" and f.about == claim for f in findings[i:])]


def _ids(groups: list[list[str]], on_board: set[str]) -> list[str]:
    return list(dict.fromkeys(i for group in groups for i in group if i in on_board))
