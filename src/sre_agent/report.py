import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, computed_field


def _literal(text: str) -> str:
    """Alert titles can come from a file (--alert): one line, Markdown characters escaped."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~])", r"\\\1", " ".join(text.split()))


Verdict = Literal["supported", "refuted", "inconclusive"]
# When a symptom began: "new" is after a baseline without it and before the Alert, so only that can explain the Alert.
Onset = Literal["new", "same before the Alert", "long before the Alert", "after the Alert", "unknown"]


def split_words(identifier: str) -> str:
    """oom_killed, OOMKilled -> "oom killed": tools, models and Runbooks join an identifier's words differently."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|_+", " ", identifier).strip().lower()


class Finding(BaseModel):
    specialist: str
    hypothesis: str
    service: str = ""  # the Hypothesis's own parts; a state a tool can show is written as in Evidence.symptoms
    state_or_change: str = ""
    signal: str = ""  # what the Supervisor wants read; the model's own words, so never part of a conclusion
    verdict: Verdict
    evidence_ids: list[str] = []
    citation_ids: list[str] = []
    rationale: str

    @property
    def about(self) -> str:
        """What the Hypothesis claims, whatever the signal used to test it."""
        return f"{self.service} {self.state_or_change}".strip().casefold() or self.hypothesis.casefold()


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
    symptoms: dict[str, Onset] = {}  # each thing data shows to be wrong, and when it began
    began_at: datetime | None = None  # when the failure behind the symptoms began, as far as the history shows

    @computed_field
    @property
    def symptom(self) -> bool:
        return bool(self.symptoms)

    def onset_of(self, finding: Finding) -> Onset | None:
        """When the state the Hypothesis claims began; None when this Evidence does not show that state."""
        return self.symptoms.get(finding.state_or_change) if self.args.get("service") == finding.service else None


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
    service: str  # the Hypothesis's own parts, as in Finding
    state: str
    verdict: Verdict
    label: Literal["passed", "suspected, no documentation", "suspected, not confirmed by documentation",
                   "suspected, not shown to be new", "lead, no evidence", "contradicted, findings disagree"]
    evidence_ids: list[str]
    citation_ids: list[str]


class TriageReport(BaseModel):
    """One report, two renderings: model_dump_json() and to_markdown() carry the same fields."""

    alert_titles: list[str]
    verdict: Verdict
    root_cause: str | None = None
    root_cause_service: str | None = None  # the same Root Cause in parts, so that score() does not split text
    root_cause_state: str | None = None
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
            f"baseline {compact(e.baseline)} at {when(e.baseline_at)}"
            + (f", symptoms: {', '.join(f'{_literal(s)} ({onset})' for s, onset in e.symptoms.items())}" if e.symptoms else "")
            + (f", began at {when(e.began_at)}" if e.began_at else "") for e in self.evidence
        ) or "- none"
        gate = bullets([
            f"{_literal(g.hypothesis)}: {g.verdict} ({g.label}). Evidence: {', '.join(g.evidence_ids) or 'none'}. "
            f"Citations: {', '.join(g.citation_ids) or 'none'}." for g in self.gate])
        citations = bullets([
            f"{c.id} ({c.kind}, `{c.source.replace('`', "'")}`, {_literal(c.heading)}, reviewed by {_literal(c.reviewer or 'not recorded')}):\n\n"
            + "\n".join(f"  > {line}" for line in c.quote.splitlines()) + "\n" for c in self.citations])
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
            f"## Checks made\n\n{bullets([_literal(c) for c in self.checks_made])}\n\n"
            f"## Sources not checked\n\n{bullets(self.sources_not_checked)}\n\n"
            f"## Suggested next checks\n\n{bullets([_literal(c) for c in self.suggested_next_checks])}\n"
        )
