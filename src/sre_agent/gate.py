"""The Gate (ADR-0003): code, not a model, decides whether a Hypothesis is supported."""

from sre_agent.report import Citation, Evidence, Finding, GateResult, Onset
from sre_agent.runbook_line import settled_by
from sre_agent.tree import ENDED, UNEXPLAINED, standing

PROVEN_ENDS = set(ENDED) - set(UNEXPLAINED)


def onset_on(board: list[Evidence], finding: Finding) -> Onset | None:
    """When the claimed state began, by every reading on the board; None when none shows it. One reading that shows it
    from before the Alert outweighs one that calls it new: in a restart loop each exit looks new by itself."""
    board = standing(board)
    readings = [e for e in board if e.args.get("service") == finding.service and "exit_code" in e.data]
    if readings and any(readings[-1].symptoms.get(s) == "new" for s in PROVEN_ENDS if s != finding.state_or_change) and readings[-1].onset_of(finding) != "new":
        return "unknown"  # it ended another way: an earlier reading had less of the log
    onsets = [onset for e in board if (onset := e.onset_of(finding))]
    return next((o for o in ("same before the Alert", "long before the Alert", "new") if o in onsets), onsets[0] if onsets else None)


def apply_gate(findings: list[Finding], board: list[Evidence], citations: list[Citation]) -> list[GateResult]:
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
