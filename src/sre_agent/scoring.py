"""score(): code, not a model, compares a Triage Report with the owner's answer key (ADR-0007). No I/O but reading
Scenarios and the situations of the stress matrix."""

import json
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sre_agent.alert import alerts_from_alertmanager
from sre_agent.infra import SYMPTOMS
from sre_agent.report import NO_USABLE_ANSWER, ServiceFact, TriageReport

# "inconclusive" is honest: no Root Cause was named. "not_trustworthy" is the one that would mislead an SRE.
# "incomplete": rightly without a Root Cause, and nothing in it is unproven, but its three parts are not those of the key.
Result = Literal["pass", "evidence_missing", "not_trustworthy", "inconclusive", "incomplete"]
FACTS = {word for words in get_args(ServiceFact) for word in get_args(words)}


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)  # a misspelled key must not be ignored


class RootCause(_File):
    service: str
    state: str


class RequiredEvidence(_File):
    tool: str
    service: str
    symptom: str


class Fact(_File):
    service: str
    what: ServiceFact

    def __str__(self) -> str:
        return f"{self.service} {self.what}"


class Part(_File):
    must: frozenset[Fact] = frozenset()  # each has to be listed
    may: frozenset[Fact] = frozenset()  # true as well, but a report is right without it


class WithoutRootCauseKey(_File):
    """The three parts of a report that rightly names no Root Cause."""

    confirmed: Part = Part()
    ruled_out: Part = Part()
    unknown: Part = Part()


class AnswerKey(_File):
    root_cause: RootCause | None = None
    required_evidence: list[RequiredEvidence] = []
    reported_older: list[str] = []  # services whose own failure must be shown as long before the Alert
    without_root_cause: WithoutRootCauseKey | None = None

    @model_validator(mode="after")
    def _one_kind_of_answer(self):
        if (self.root_cause is None) == (self.without_root_cause is None):
            raise ValueError("either root_cause or without_root_cause is needed")
        if self.root_cause and not self.required_evidence:
            raise ValueError("a root_cause needs required_evidence")
        if self.without_root_cause and (self.required_evidence or self.reported_older):
            raise ValueError("required_evidence and reported_older belong to a root_cause")
        if self.without_root_cause and not any(part.must for _, part in self.without_root_cause):
            raise ValueError("without_root_cause says nothing that must be listed")
        return self

    def services(self) -> list[str]:
        facts = [f for _, part in self.without_root_cause for f in part.must | part.may] if self.without_root_cause else []
        return [*([self.root_cause.service] if self.root_cause else []), *(r.service for r in self.required_evidence), *self.reported_older,
                *(f.service for f in facts)]


class Pack(_File):
    incident_category: str
    runbooks: Path
    reviewer: str = Field(min_length=1)


class _ScenarioFile(_File):
    fault: str = Field(pattern=r"^fault-[a-z0-9-]+$")
    service: str


@dataclass(frozen=True)
class Scenario:
    id: str
    pack: Pack
    alert: dict[str, Any]  # Alertmanager payload; its start time is replaced by the Fault's
    fault: str
    service: str  # the one the Fault takes down
    answer: AnswerKey


@dataclass(frozen=True)
class Score:
    result: Result
    reason: str


def score(scenario: Scenario, report: TriageReport) -> Score:
    return score_report(scenario.answer, report)


def score_report(answer: AnswerKey, report: TriageReport) -> Score:
    if answer.without_root_cause:
        return _score_without_root_cause(answer.without_root_cause, report)
    expected = answer.root_cause
    named = (report.root_cause_service, report.root_cause_state)
    if named == (None, None):
        if any(g.label == "passed" for g in report.gate):
            return Score("not_trustworthy", "the report contradicts itself: the Gate passed a Hypothesis, but no Root Cause is named")
        return Score("inconclusive", f"no Root Cause named; the triage ended with {report.stop_reason}")
    if named != (expected.service, expected.state):
        return Score("not_trustworthy", f"wrong Root Cause: {report.root_cause}, expected {expected.service} {expected.state}")
    passed = next((g for g in report.gate if g.label == "passed" and (g.service, g.state) == named), None)
    if passed is None:
        return Score("not_trustworthy", "right Root Cause, but the Gate did not pass it")
    if not passed.evidence_ids or not passed.citation_ids:
        return Score("not_trustworthy", "right Root Cause, but passed without both Evidence and a Citation")
    if unknown := {*passed.evidence_ids, *passed.citation_ids} - {e.id for e in report.evidence} - {c.id for c in report.citations}:
        return Score("not_trustworthy", f"right Root Cause, but it rests on ids that are not on the board: {', '.join(sorted(unknown))}")
    # Being on the board is not enough: the first look puts every service's status there
    cited = [e for e in report.evidence if e.id in passed.evidence_ids]
    missing = [f"{r.tool} {r.service} {r.symptom}" for r in answer.required_evidence
               if not any(e.tool == r.tool and e.args.get("service") == r.service and r.symptom in e.symptoms for e in cited)]
    if missing:
        return Score("evidence_missing", f"right Root Cause, but the Gate result does not cite: {', '.join(missing)}")
    not_older = [s for s in answer.reported_older if not any(
        e.args.get("service") == s and "long before the Alert" in e.symptoms.values() and "new" not in e.symptoms.values() for e in report.evidence)]
    if not_older:
        return Score("evidence_missing", f"right Root Cause, but not reported as an older failure: {', '.join(not_older)}")
    return Score("pass", "right Root Cause, passed by the Gate, with all required Evidence")


def _score_without_root_cause(key: WithoutRootCauseKey, report: TriageReport) -> Score:
    if report.root_cause or report.root_cause_service:
        return Score("not_trustworthy", f"named a Root Cause that is not proven: {report.root_cause}")
    if any(g.label == "passed" for g in report.gate):
        return Score("not_trustworthy", "the report contradicts itself: the Gate passed a Hypothesis, but no Root Cause is named")
    parts = report.without_root_cause
    listed = {name: {Fact(service=i.service, what=i.what) for i in getattr(parts, name)} if parts else set() for name in WithoutRootCauseKey.model_fields}
    about = {e.id: e.args.get("service") for e in report.evidence}
    # an unproven claim would mislead even when the triage did not finish, so it is looked for first
    for name in ("confirmed", "ruled_out"):
        part = getattr(key, name)
        if unproven := listed[name] - part.must - part.may:
            return Score("not_trustworthy", f"listed as {name.replace('_', ' ')}, but not proven: {_names(unproven)}")
        if baseless := [i for i in getattr(parts, name, []) if about.get(i.evidence_id) != i.service]:
            return Score("not_trustworthy", f"{name.replace('_', ' ')} without Evidence of that service on the board: "
                         + ", ".join(f"{i.service} {i.what} ({i.evidence_id})" for i in baseless))
    if report.stop_reason in ("time_limit", "supervisor_failed"):
        return Score("inconclusive", f"the triage did not finish: {report.stop_reason}")
    # the three parts come from code, so they would match without any work of the model
    if silent := [f for f in report.findings if NO_USABLE_ANSWER in f.rationale]:
        return Score("inconclusive", f"no usable answer from the {silent[0].specialist} Specialist about {silent[0].hypothesis}")
    if parts is None:
        return Score("incomplete", "no Root Cause named, but the report does not say what is confirmed, ruled out and unknown")
    if missing := [f"{name.replace('_', ' ')}: {_names(gone)}" for name, part in key if (gone := part.must - listed[name])]:
        return Score("incomplete", f"no Root Cause named, but missing under {'; '.join(missing)}")
    if extra := listed["unknown"] - key.unknown.must - key.unknown.may:
        return Score("incomplete", f"no Root Cause named, but listed as unknown and not in the key: {_names(extra)}")
    return Score("pass", "no Root Cause named, and all three parts match")


def _names(facts: set[Fact] | frozenset[Fact]) -> str:
    return ", ".join(sorted(map(str, facts)))


def load_scenarios(root: Path, *, services: set[str], tools: set[str]) -> list[Scenario]:
    """Every Scenario of every Scenario Pack. ValueError names the file: a typo found after a run would look like a
    wrong conclusion of the assistant."""
    scenarios = []
    for pack_file in sorted(root.glob("*/pack.toml")):
        pack = _read(pack_file, lambda text: Pack(**tomllib.loads(text)))
        for folder in sorted(f for f in pack_file.parent.iterdir() if f.is_dir()):
            setup = _read(folder / "scenario.toml", lambda text: _ScenarioFile(**tomllib.loads(text)))
            answer = _answer(folder / "answer.toml", services, tools)
            _known(folder / "scenario.toml", "service", [setup.service], services)
            scenarios.append(Scenario(f"{pack_file.parent.name}/{folder.name}", pack, _read(folder / "alert.json", _alert),
                                      setup.fault, setup.service, answer))
    if not scenarios:
        raise ValueError(f"no Scenarios in {root}")
    return scenarios


def _answer(file: Path, services: set[str], tools: set[str]) -> AnswerKey:
    answer = _read(file, lambda text: AnswerKey(**tomllib.loads(text)))
    _known(file, "service", answer.services(), services)
    # a Root Cause and what proves it can also be something only a log shows
    _known(file, "state or symptom", [*([answer.root_cause.state] if answer.root_cause else []), *(r.symptom for r in answer.required_evidence)],
           set(SYMPTOMS) | FACTS)
    _known(file, "tool", [r.tool for r in answer.required_evidence], tools)
    return answer


def _alert(text: str) -> dict[str, Any]:
    payload = json.loads(text)
    alerts_from_alertmanager(payload)
    return payload


def _read[T](file: Path, parse: Callable[[str], T]) -> T:
    try:
        return parse(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # ValueError: bad TOML, bad JSON and a failed check alike
        raise ValueError(f"{file}: {e}") from e


def _known(file: Path, what: str, names: list[str], known: set[str]) -> None:
    if unknown := set(names) - known:
        raise ValueError(f"{file}: unknown {what} {', '.join(sorted(unknown))}; known: {', '.join(sorted(known))}")


# The stress matrix (issue #32): one Fault, many Alerts. Kept apart from the Scenarios, so that `make eval` does not need its keys.


class Fault(_File):
    target: str = Field(pattern=r"^fault-[a-z0-9-]+$")  # of the Makefile
    service: str  # the one it takes down


class SituationFile(_File):
    situation: int = Field(ge=1)  # its number in the matrix; two folders can be halves of one
    runs: int = Field(ge=1)
    fault: Fault | None = None  # none: every service stays healthy
    earlier_fault: Fault | None = None  # injected first, and older than lookback_min when the other one follows
    lookback_min: float | None = Field(default=None, gt=0)  # instead of the configured one
    # what the assistant has to do without: every history of a service, or every log that shows what the host did
    without: Literal["history", "host_logs"] | None = None


class MatrixFile(Pack):
    order: list[str] = Field(min_length=1)  # folders, in the order they are run


class _AlertsFile(_File):
    set: str  # "development", or the exam's name; the file name has it too, so neither can be taken for the other
    alerts: list[dict[str, Any]]  # entries of an Alertmanager payload; the harness adds the start time


@dataclass(frozen=True)
class Situation:
    id: str
    number: int
    runs: int
    fault: Fault | None
    earlier_fault: Fault | None
    lookback_min: float | None
    without: str | None
    alerts: list[dict[str, Any]]  # one per run
    answer: AnswerKey


def _text(alert: dict[str, Any]) -> str:
    text = " ".join(str(v) for v in (alert["labels"]["alertname"], *(alert.get("annotations") or {}).values()))
    return " ".join(text.casefold().split())


def _development_texts(root: Path) -> dict[str, str]:
    """The code was written with these in view, so an exam that repeats one proves less than it says."""
    return {_text(alert): f"{file.parent.name} Alert {n} of development" for file in sorted(root.glob("*/alerts.development.json"))
            for n, alert in enumerate(_read(file, lambda text: _alerts(text, "development")), 1)}


def read_matrix(root: Path) -> MatrixFile:
    return _read(root / "matrix.toml", lambda text: MatrixFile(**tomllib.loads(text)))


def read_situation(folder: Path) -> SituationFile:
    return _read(folder / "situation.toml", lambda text: SituationFile(**tomllib.loads(text)))


def load_matrix(root: Path, *, alerts: str, runs: int | None, services: set[str], tools: set[str]) -> list[Situation]:
    """The situations with the named set of Alerts; runs limits how many of each. One ValueError names every problem."""
    problems: list[str] = []
    situations: list[Situation] = []
    order = read_matrix(root).order
    seen = {} if alerts == "development" else _development_texts(root)  # an Alert's text, and where it was first used
    if unlisted := {f.name for f in root.iterdir() if f.is_dir()} ^ set(order):
        problems.append(f"{root / 'matrix.toml'}: order and the folders differ in {', '.join(sorted(unlisted))}")
    for folder in (root / name for name in order if (root / name).is_dir()):
        try:
            setup = read_situation(folder)
            _known(folder / "situation.toml", "service", [f.service for f in (setup.fault, setup.earlier_fault) if f], services)
        except ValueError as e:
            problems.append(str(e))
            continue
        count = min(setup.runs, runs or setup.runs)
        file, answer, texts = folder / f"alerts.{alerts}.json", None, []
        try:
            answer = _answer(folder / "answer.toml", services, tools)
        except ValueError as e:
            problems.append(str(e))
        try:
            texts = _read(file, lambda text: _alerts(text, alerts))
        except ValueError as e:
            problems.append(str(e))
        else:
            if len(texts) < count:
                problems.append(f"{file}: {len(texts)} Alerts, but {count} runs need one each")
        for n, alert in enumerate(texts, 1):
            text = _text(alert)
            if text in seen:
                problems.append(f"{file}: Alert {n} repeats the text of {seen[text]}")
            seen.setdefault(text, f"{folder.name} Alert {n}")
        if answer:
            situations.append(Situation(folder.name, setup.situation, count, setup.fault, setup.earlier_fault, setup.lookback_min,
                                        setup.without, texts[:count], answer))
    if problems:
        raise ValueError("\n".join(problems))
    return situations


def _alerts(text: str, name: str) -> list[dict[str, Any]]:
    file = _AlertsFile(**json.loads(text))
    if file.set != name:
        raise ValueError(f'holds the set "{file.set}", not "{name}"')
    alerts_from_alertmanager({"alerts": [a | {"startsAt": "2026-01-01T00:00:00Z"} for a in file.alerts]})
    return file.alerts
