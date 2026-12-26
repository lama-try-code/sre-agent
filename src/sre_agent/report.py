import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel


def _literal(text: str) -> str:
    """Alert titles can come from a file (--alert): one line, Markdown characters escaped."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~])", r"\\\1", " ".join(text.split()))


Verdict = Literal["supported", "refuted", "inconclusive"]


class Finding(BaseModel):
    specialist: str
    hypothesis: str
    service: str = ""  # the Hypothesis's own parts, as the Supervisor sent them
    state_or_change: str = ""
    verdict: Verdict
    evidence_ids: list[str] = []
    citation_ids: list[str] = []
    rationale: str

    @property
    def about(self) -> str:
        """What the Hypothesis claims, whatever its case, spacing or the signal used to test it."""
        return " ".join((f"{self.service} {self.state_or_change}".strip() or self.hypothesis).casefold().split())


class Evidence(BaseModel):
    """An Evidence Board entry: compact data plus its pre-Alert baseline. Raw tool output is kept apart,
    in graph state, under the same id, so the board stays small enough to hand to every Specialist."""

    id: str
    specialist: Literal["infra", "app", "knowledge"]
    tool: str
    args: dict[str, Any]  # validated tool arguments: which service this is about
    timestamp: datetime
    data: dict[str, Any]
    baseline: dict[str, Any] | None = None
    observed_at: datetime  # the instant data describes; a metric window ends here
    baseline_at: datetime | None = None  # the same for baseline
    symptom: bool = False  # data shows something wrong by itself, whatever the baseline
    changed: bool | None = None  # the symptom was not there at the baseline; None: nothing to compare with


class Citation(BaseModel):
    """An Evidence Board entry: a passage of Reviewed Documentation, quoted exactly."""

    id: str
    specialist: Literal["knowledge"] = "knowledge"
    tool: str
    timestamp: datetime
    kind: Literal["runbook", "postmortem", "web_doc", "advisory"]
    source: str
    heading: str
    quote: str
    reviewer: str | None = None


class GateResult(BaseModel):
    """What the Gate made of one Hypothesis, and the ids it rests on."""

    hypothesis: str
    verdict: Verdict
    label: Literal["passed", "suspected, no documentation", "lead, no evidence", "contradicted, findings disagree"]
    evidence_ids: list[str]
    citation_ids: list[str]


class TriageReport(BaseModel):
    """One report, two renderings: model_dump_json() and to_markdown() carry the same fields."""

    alert_titles: list[str]
    verdict: Verdict
    root_cause: str | None = None
    stop_reason: Literal["gate_passed", "supervisor_done", "supervisor_failed", "specialist_call_limit", "time_limit", "no_verifiable_source"]
    findings: list[Finding] = []
    gate: list[GateResult] = []
    evidence: list[Evidence] = []
    citations: list[Citation] = []
    model_problems: list[str] = []  # agent turns that went wrong, and why
    checks_made: list[str] = []
    sources_not_checked: list[str] = []
    suggested_next_checks: list[str] = []

    def to_markdown(self) -> str:
        def bullets(items: list[str]) -> str:
            return "\n".join(f"- {i}" for i in items) or "- none"

        root = _literal(self.root_cause) if self.root_cause else "No root cause determined."
        findings = "\n".join(
            f"- **{f.specialist}**: {_literal(f.hypothesis)} -> {f.verdict}. {_literal(f.rationale)} Evidence: {', '.join(f.evidence_ids) or 'none'}."
            + (f" Citations: {', '.join(f.citation_ids)}." if f.citation_ids else "") for f in self.findings
        ) or "- none"
        def compact(value: object) -> str:
            return "`" + json.dumps(value).replace("`", "'") + "`"  # tool output: kept inside a code span

        def when(at: datetime | None) -> str:
            return at.isoformat(timespec="seconds") if at else "n/a"

        evidence = "\n".join(
            f"- {e.id} ({e.specialist}, {e.tool} {compact(e.args)}): {compact(e.data)} at {when(e.observed_at)}, "
            f"baseline {compact(e.baseline)} at {when(e.baseline_at)}{', symptom' if e.symptom else ''}" for e in self.evidence
        ) or "- none"
        gate = bullets([
            f"{_literal(g.hypothesis)}: {g.verdict} ({g.label}). Evidence: {', '.join(g.evidence_ids) or 'none'}. "
            f"Citations: {', '.join(g.citation_ids) or 'none'}." for g in self.gate])
        cited = {i for f in self.findings for i in f.citation_ids}  # a document is read whole; the JSON report keeps the rest
        citations = bullets([
            f"{c.id} ({c.kind}, `{c.source.replace('`', "'")}`, {_literal(c.heading)}, reviewed by {_literal(c.reviewer or 'not recorded')}):\n\n"
            + "\n".join(f"  > {line}" for line in c.quote.splitlines()) + "\n" for c in self.citations if c.id in cited])
        return (
            "# Triage Report\n\n"
            f"**Alerts:** {', '.join(map(_literal, self.alert_titles))}\n\n"
            f"**Verdict:** {self.verdict}\n\n"
            f"**Root cause:** {root}\n\n"
            f"**Stopped because:** {self.stop_reason}\n\n"
            f"## Findings\n\n{findings}\n\n"
            f"## Gate\n\n{gate}\n\n"
            f"## Evidence\n\n{evidence}\n\n"
            f"## Citations\n\n{citations}\n\n"
            f"## Model problems\n\n{bullets([_literal(p) for p in self.model_problems])}\n\n"
            f"## Checks made\n\n{bullets(self.checks_made)}\n\n"
            f"## Sources not checked\n\n{bullets(self.sources_not_checked)}\n\n"
            f"## Suggested next checks\n\n{bullets([_literal(c) for c in self.suggested_next_checks])}\n"
        )
