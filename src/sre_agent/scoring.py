"""score(): code, not a model, compares a Triage Report with the owner's answer key (ADR-0007). No I/O but reading Scenarios."""

import json
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sre_agent.alert import alerts_from_alertmanager
from sre_agent.infra import SYMPTOMS
from sre_agent.report import TriageReport

# "inconclusive" is honest: no Root Cause was named. "not_trustworthy" is the one that would mislead an SRE.
Result = Literal["pass", "evidence_missing", "not_trustworthy", "inconclusive"]


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)  # a misspelled key must not be ignored


class RootCause(_File):
    service: str
    state: str


class RequiredEvidence(_File):
    tool: str
    service: str
    symptom: str


class AnswerKey(_File):
    root_cause: RootCause
    required_evidence: list[RequiredEvidence] = Field(min_length=1)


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
    expected = scenario.answer.root_cause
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
    missing = [f"{r.tool} {r.service} {r.symptom}" for r in scenario.answer.required_evidence
               if not any(e.tool == r.tool and e.args.get("service") == r.service and r.symptom in e.symptoms for e in cited)]
    if missing:
        return Score("evidence_missing", f"right Root Cause, but the Gate result does not cite: {', '.join(missing)}")
    return Score("pass", "right Root Cause, passed by the Gate, with all required Evidence")


def load_scenarios(root: Path, *, services: set[str], tools: set[str]) -> list[Scenario]:
    """Every Scenario of every Scenario Pack. ValueError names the file: a typo found after a run would look like a
    wrong conclusion of the assistant."""
    scenarios = []
    for pack_file in sorted(root.glob("*/pack.toml")):
        pack = _read(pack_file, lambda text: Pack(**tomllib.loads(text)))
        for folder in sorted(f for f in pack_file.parent.iterdir() if f.is_dir()):
            setup = _read(folder / "scenario.toml", lambda text: _ScenarioFile(**tomllib.loads(text)))
            answer = _read(folder / "answer.toml", lambda text: AnswerKey(**tomllib.loads(text)))
            _known(folder / "scenario.toml", "service", [setup.service], services)
            _known(folder / "answer.toml", "service", [answer.root_cause.service, *(r.service for r in answer.required_evidence)], services)
            _known(folder / "answer.toml", "state or symptom", [answer.root_cause.state, *(r.symptom for r in answer.required_evidence)], set(SYMPTOMS))
            _known(folder / "answer.toml", "tool", [r.tool for r in answer.required_evidence], tools)
            scenarios.append(Scenario(f"{pack_file.parent.name}/{folder.name}", pack, _read(folder / "alert.json", _alert),
                                      setup.fault, setup.service, answer))
    if not scenarios:
        raise ValueError(f"no Scenarios in {root}")
    return scenarios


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
