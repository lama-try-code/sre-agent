"""The Gate (ADR-0003): code, not a model, decides whether a Hypothesis is supported."""

from sre_agent.report import Citation, Evidence, Finding, GateResult


def apply_gate(findings: list[Finding], board: list[Evidence], citations: list[Citation]) -> list[GateResult]:
    """One result per Hypothesis that has something behind it. Ids that are not on the board count for nothing."""
    evidence_on_board, citations_on_board = {e.id for e in board}, {c.id for c in citations}
    results = []
    for claim in dict.fromkeys(f.about for f in findings):
        about = [f for f in findings if f.about == claim]
        hypothesis = about[0].hypothesis
        refuted = any(f.verdict == "refuted" for f in about)
        evidence = _ids([f.evidence_ids for f in about if f.specialist != "knowledge" and f.verdict == "supported"], evidence_on_board)
        documented = _ids([f.citation_ids for f in about if f.specialist == "knowledge" and f.verdict == "supported"], citations_on_board)
        leads = _ids([f.citation_ids for f in about if f.specialist == "knowledge"], citations_on_board)
        if evidence and refuted:
            # asking until a Specialist agrees must not work: seen with qwen2.5:7b, which gave both Verdicts on one Runbook
            results.append(GateResult(hypothesis=hypothesis, verdict="inconclusive", label="contradicted, findings disagree",
                                      evidence_ids=evidence, citation_ids=_ids([f.citation_ids for f in about], citations_on_board)))
        elif evidence and documented:
            results.append(GateResult(hypothesis=hypothesis, verdict="supported", label="passed",
                                      evidence_ids=evidence, citation_ids=documented))
        elif evidence:
            results.append(GateResult(hypothesis=hypothesis, verdict="inconclusive", label="suspected, no documentation",
                                      evidence_ids=evidence, citation_ids=[]))
        elif leads and not refuted:
            results.append(GateResult(hypothesis=hypothesis, verdict="inconclusive", label="lead, no evidence",
                                      evidence_ids=[], citation_ids=leads))
    return results


def undocumented(findings: list[Finding]) -> list[Finding]:
    """The first Finding of each Hypothesis that Evidence supports and the Knowledge Specialist has not been asked about since."""
    first: dict[str, int] = {}
    for i, f in enumerate(findings):
        if f.specialist != "knowledge" and f.verdict == "supported":
            first.setdefault(f.about, i)
    return [findings[i] for claim, i in first.items()
            if not any(f.specialist == "knowledge" and f.about == claim for f in findings[i:])]


def _ids(groups: list[list[str]], on_board: set[str]) -> list[str]:
    return list(dict.fromkeys(i for group in groups for i in group if i in on_board))
