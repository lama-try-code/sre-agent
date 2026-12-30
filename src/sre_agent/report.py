import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, computed_field, model_validator


def _literal(text: str) -> str:
    """Alert titles can come from a file (--alert): one line, Markdown characters escaped."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~])", r"\\\1", " ".join(text.split()))


Verdict = Literal["supported", "refuted", "inconclusive"]
# When a symptom began: "new" is after a baseline without it and before the Alert, so only that can explain the Alert.
Onset = Literal["new", "same before the Alert", "long before the Alert", "after the Alert", "unknown"]
# What a log can say happened to a service, in no provider's words (ADR-0008). Each is one branch of the diagnostic tree.
LogEventKind = Literal[
    "stop_requested",  # asked to end, with time to do so
    "force_killed",  # the platform ended it by force, as it had not ended in time after a stop request
    "kill_requested",  # someone had it ended at once, without time to end by itself
    "out_of_memory",  # the kernel killed it at its own memory limit
    "host_out_of_memory",  # the kernel killed it because the whole host had no memory left
    "app_error",  # the application itself logged an error
]
# What the host's own logs can show; an application's log cannot, so finding nothing there rules none of these out.
HOST_EVENTS: frozenset[LogEventKind] = frozenset(
    {"stop_requested", "force_killed", "kill_requested", "out_of_memory", "host_out_of_memory"})
# The words of the three-part report. "exited": it ended and nothing read so far proves why. "began": when it began.
ServiceFact = LogEventKind | Literal[
    "running", "exited", "stopped", "killed", "crashed", "oom_killed", "restarting", "restarted", "unhealthy",
    "paused", "created", "dead", "removing", "began"]
# Why a branch is neither confirmed nor ruled out.
WhyOpen = Literal["not connected", "not allowed to read", "could not be read", "does not reach back far enough", "not checked", "no trace found", "holds a line that is not clear", "may not have arrived yet"]


def split_words(identifier: str) -> str:
    """oom_killed, OOMKilled -> "oom killed": tools, models and Runbooks join an identifier's words differently."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|_+", " ", identifier).strip().lower()


NO_USABLE_ANSWER = "The Specialist's reply was not a readable Finding."  # a silent or failed model, which scoring has to see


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


class OpenBranch(BaseModel):
    """A branch that is neither confirmed nor ruled out."""

    service: str
    what: ServiceFact
    why: WhyOpen
    next_check: str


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
    # What this reading adds to a report without a Root Cause. confirmed: when it happened, or for a state that
    # still holds (running, unhealthy, paused) when it was read.
    confirmed: dict[ServiceFact, datetime | None] = {}
    ruled_out: list[ServiceFact] = []
    unknown: list[OpenBranch] = []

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


class LogEvent(BaseModel):
    """One thing a log says happened to a service. The adapter filters and masks; the log itself goes no further."""

    kind: LogEventKind
    at: datetime
    detail: str = ""  # a short masked excerpt for people; nothing is concluded from it


class Confirmed(BaseModel):
    """Something a tool read."""

    service: str
    what: ServiceFact
    at: datetime | None  # None when no source says when
    evidence_id: str


class RuledOut(BaseModel):
    """A branch that was checked, and the reading that excludes it."""

    service: str
    what: ServiceFact
    evidence_id: str


class WithoutRootCause(BaseModel):
    """What a report says when it names no Root Cause. Written by code from Evidence, never by a model."""

    confirmed: list[Confirmed] = []
    ruled_out: list[RuledOut] = []
    unknown: list[OpenBranch] = []

    def to_markdown(self) -> str:
        def section(title: str, lines: list[str]) -> str:
            return f"## {title}\n\n" + ("\n".join(f"- {line}" for line in lines) or "- none") + "\n\n"

        return (
            section("Confirmed", [f"{_literal(c.service)}: {split_words(c.what)}"
                                  + (f" at {c.at.isoformat(timespec='seconds')}" if c.at else "") + f" ({c.evidence_id})" for c in self.confirmed])
            + section("Ruled out", [f"{_literal(r.service)}: {split_words(r.what)} ({r.evidence_id})" for r in self.ruled_out])
            + section("Unknown", [f"{_literal(u.service)}: {split_words(u.what)}, {u.why}. Next: {_literal(u.next_check)}" for u in self.unknown]))


class GateResult(BaseModel):
    """What the Gate made of one Hypothesis, and the ids it rests on."""

    hypothesis: str
    service: str  # the Hypothesis's own parts, as in Finding
    state: str
    verdict: Verdict
    label: Literal["passed", "suspected, no documentation", "suspected, not confirmed by documentation",
                   "suspected, not shown to be new", "suspected, why it ended is not proven", "suspected, a service it depends on failed first",
                   "suspected, which service failed first is not clear", "lead, no evidence", "contradicted, findings disagree"]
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
    without_root_cause: WithoutRootCause | None = None

    @model_validator(mode="after")
    def _root_cause_or_three_parts(self):
        if self.root_cause and self.without_root_cause:
            raise ValueError("a report names a Root Cause or says what is known without one, not both")
        return self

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
        def gate(results: list[GateResult]) -> str:
            return bullets([
                f"{_literal(g.hypothesis)}: {g.verdict} ({g.label}). Evidence: {', '.join(g.evidence_ids) or 'none'}. "
                f"Citations: {', '.join(g.citation_ids) or 'none'}." for g in results])

        not_new = {(e.args.get("service"), s): f"{_literal(str(e.args.get('service')))}: {split_words(s)}, {onset}"
                   + (f", at {when(at)}" if (at := e.began_at or e.confirmed.get(s)) else "") + f" ({e.id})"
                   for e in self.evidence for s, onset in e.symptoms.items() if onset not in ("new", "unknown")}
        asked = {f"{f.specialist}: {f.hypothesis}" for f in self.findings}
        citations = bullets([
            f"{c.id} ({c.kind}, `{c.source.replace('`', "'")}`, {_literal(c.heading)}, reviewed by {_literal(c.reviewer or 'not recorded')}):\n\n"
            + "\n".join(f"  > {line}" for line in c.quote.splitlines()) + "\n" for c in self.citations])
        return (
            "# Triage Report\n\n"
            f"**Alerts:** {', '.join(map(_literal, self.alert_titles))}\n\n"
            f"**Verdict:** {self.verdict}\n\n"
            f"**Root cause:** {root}\n\n"
            f"**Stopped because:** {self.stop_reason}\n\n"
            f"{self.without_root_cause.to_markdown() if self.without_root_cause else ''}"
            f"## Not new at the Alert\n\n{bullets(list(not_new.values()))}\n\n"
            f"## Gate\n\n{gate([g for g in self.gate if g.evidence_ids])}\n\n"
            f"## Evidence\n\n{evidence}\n\n"
            f"## Citations\n\n{citations}\n\n"
            f"## Model problems\n\n{bullets([_literal(p) for p in self.model_problems])}\n\n"
            f"## Checks made\n\n{bullets([_literal(c) for c in self.checks_made if c not in asked])}\n\n"
            f"## Sources not checked\n\n{bullets(self.sources_not_checked)}\n\n"
            "## Unverified: the model's own words\n\nNothing above rests on this section.\n\n"
            f"### Findings\n\n{findings}\n\n"
            f"### Hypotheses without Evidence\n\n{gate([g for g in self.gate if not g.evidence_ids])}\n\n"
            f"### Suggested next checks\n\n{bullets([_literal(c) for c in self.suggested_next_checks])}\n"
        )
