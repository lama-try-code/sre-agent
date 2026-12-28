"""`make eval`: inject each Scenario's Fault into the Sandbox, triage it, score the report, heal. Never imported by the assistant.
`make eval-matrix`: the stress matrix (issue #32), where one injected Fault is triaged many times, each time with another Alert.

Run from the repo folder; the Makefile passes the commit, as this file starts nothing but `make`."""

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

from langchain_core.language_models import BaseChatModel

from sre_agent.alert import alerts_from_alertmanager
from sre_agent.cli import build_adapters, triage_config
from sre_agent.infra import (
    HistorySource,
    LogSource,
    StateSource,
    build_infra_tools,
    onset_limits,
)
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.measure import PERCENTILE_METHOD, Meter, percentiles, timed_tools
from sre_agent.model import build_chat_model
from sre_agent.onset import ONSET_SLACK, History
from sre_agent.report import HOST_EVENTS, TriageReport
from sre_agent.scoring import (
    Scenario,
    Situation,
    load_matrix,
    load_scenarios,
    read_matrix,
    score,
    score_report,
)
from sre_agent.triage import SOURCE_FAILED, TriageConfig, triage

OUT = Path("reports/eval")  # gitignored, and inside the repo: a Citation shows the Runbook's path from here
PHOENIX = "http://127.0.0.1:6006"
MAKE_TIMEOUT_S = 180
MIN_RUNS = 3  # per Scenario, ADR-0007
# A service that fails again within about a minute of its recovery reads "same before the Alert".
HEALTHY_FOR = timedelta(minutes=2)
HEALTHY_TIMEOUT_S = 300
FAULT_VISIBLE_AFTER_S = 15  # the metrics platform samples every few seconds
MAX_CLOCK_DIFFERENCE = timedelta(minutes=1)  # onset.py allows no more either
MATRIX = Path("scenarios/stress-matrix")
MAX_RERUNS = 3  # per situation of the matrix, after a failure of the Sandbox
# The tools read up to ONSET_SLACK after the Alert, and the last sample arrives a few seconds later. An earlier triage
# would see less than the ones after it.
SETTLED_AFTER = ONSET_SLACK + timedelta(seconds=FAULT_VISIBLE_AFTER_S)
NOT_SCORED = ["whether a Citation quotes the right passage (#31)"]


class EnvironmentFailure(Exception):
    """The Sandbox did not do its part, so the run says nothing about the assistant."""


def make(target: str) -> None:
    if not re.fullmatch(r"heal|fault-[a-z0-9-]+", target):
        raise ValueError(f"only `heal` and `fault-*` may be run, not {target!r}")
    # a file, not a pipe: after a time-out Python would wait for the pipe until make's children end too
    # shortcut: those children are left running; end the whole process tree if a stuck docker compose ever blocks a heal
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as output:
        try:
            out = subprocess.run(["make", "-f", "Makefile", target], stdout=output, stderr=output, check=False, timeout=MAKE_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise EnvironmentFailure(f"make {target}: {e}") from e
        if out.returncode != 0:
            output.seek(0)
            raise EnvironmentFailure(f"make {target} failed: {output.read().strip()}")


def evaluate(scenarios: list[Scenario], *, eval_id: str, runs: int, config: TriageConfig, model: BaseChatModel, adapters: dict[str, Any],
             trace: Callable[[str], AbstractContextManager] = nullcontext) -> tuple[list[dict[str, Any]], bool]:
    """Every run in order, and whether Ctrl+C ended them early."""
    done: list[dict[str, Any]] = []
    try:
        for scenario in scenarios:
            for n in range(1, runs + 1):
                run_id = f"{eval_id}-{scenario.id.replace('/', '-')}-{n}"
                print(f"{run_id}: waiting until every service has been healthy for {HEALTHY_FOR.seconds} s", flush=True)
                entry = {"run_id": run_id, "scenario": scenario.id, "incident_category": scenario.pack.incident_category, "report": None}
                try:
                    _run(scenario, entry, config, model, adapters, trace)
                finally:
                    if "result" in entry:  # also when Ctrl+C comes during the heal
                        done.append(entry)
                print(f"{run_id}: {entry['result']}: {entry['reason']}", flush=True)
    except KeyboardInterrupt:
        return done, True
    return done, False


def _run(scenario: Scenario, entry: dict[str, Any], config: TriageConfig, model: BaseChatModel, adapters: dict[str, Any],
         trace: Callable[[str], AbstractContextManager]) -> None:
    """Fills in entry. Whatever happens, Ctrl+C included, the Sandbox is healed."""
    try:
        _wait_until_healthy(adapters)
        alert_start = _inject(scenario.fault, scenario.service, entry, adapters)
        entry["restarts_before_fault"] = _restarts_before(alert_start, scenario.service, config, adapters)
        report, crash = _triage(scenario.alert, alert_start, entry, config, model, adapters, trace)
        state = _status(adapters, scenario.service)
        if state.state == "running" or not state.ended_at or datetime.fromisoformat(state.ended_at) != alert_start:
            raise EnvironmentFailure(f"the Fault did not last: {scenario.service} is {state.state}, last exit {state.ended_at}")
        if report and (failed := _source_failures(report)):
            raise EnvironmentFailure(f"a source failed during the triage: {'; '.join(failed)}")
        entry |= asdict(score(scenario, report)) if report else _crashed(crash)
    except EnvironmentFailure as e:
        entry |= {"result": "invalid", "reason": str(e)}
    finally:
        print("healing the Sandbox; if this is interrupted, run `make heal`", flush=True)
        try:
            make("heal")
        except EnvironmentFailure as e:
            entry["heal_error"] = "make heal failed"  # not its output: that can hold this PC's paths, and the file may be published
            print(f"warning: {e}", file=sys.stderr)


def _triage(payload: dict[str, Any], alert_start: datetime, entry: dict[str, Any], config: TriageConfig, model: BaseChatModel,
            adapters: dict[str, Any], trace: Callable[[str], AbstractContextManager]) -> tuple[TriageReport | None, Exception | None]:
    """One triage of an Alert that started then. Fills in what was measured; the exception when it crashed."""
    payload = payload | {"alerts": [a | {"startsAt": alert_start.isoformat()} for a in payload["alerts"]]}
    meter, crash, tool_calls_s = Meter(), None, {}
    model.callbacks = [meter]
    with trace(entry["run_id"]), timed_tools(tool_calls_s):  # trace sends when it ends, which is not triage time
        started = time.perf_counter()
        try:
            report = triage(alerts_from_alertmanager(payload), config, model=model, adapters=adapters)
        except Exception as e:  # noqa: BLE001 - a crash is a result of the assistant too, and must not end the other runs
            report, crash = None, e
        duration = time.perf_counter() - started
    entry |= {"triage_duration_s": round(duration, 1), "tool_calls": meter.tool_calls(), "tokens": meter.tokens(),
              "steps": len(report.findings) if report else None, "model_calls_s": meter.model_calls_s, "tool_calls_s": tool_calls_s,
              "report": report and report.model_dump(mode="json")}
    return report, crash


def _crashed(crash: Exception | None) -> dict[str, str]:
    return {"result": "inconclusive", "reason": f"the triage crashed: {crash!r}"}


def _source_failures(report: TriageReport) -> list[str]:
    """Without its state or history a service cannot be diagnosed, however good the assistant is."""
    return [p for p in report.model_problems if p.startswith(SOURCE_FAILED)] + [
        f"{e.tool} {e.args.get('service')}: {e.baseline['error']}" for e in report.evidence if e.baseline and "error" in e.baseline]


def _inject(fault: str, service: str, entry: dict[str, Any], adapters: dict[str, Any]) -> datetime:
    """Returns when the service went down, by the platform's clock: the PC's can differ, and the Evidence uses the platform's."""
    before = datetime.now(UTC)
    make(fault)
    after = datetime.now(UTC)
    time.sleep(FAULT_VISIBLE_AFTER_S)
    state = _status(adapters, service)
    # shortcut: only a Fault that ends a process has such a time; a network cut (#17) needs another source for it
    if state.state == "running" or not state.ended_at:
        raise EnvironmentFailure(f"the Fault did not take: {service} is {state.state}")
    down_at = datetime.fromisoformat(state.ended_at)
    entry |= {"alert_started_at": down_at.isoformat(), "fault_returned_at_pc_clock": after.isoformat(),
              "fault_minus_pc_clock_s": round((down_at - after).total_seconds(), 1)}
    if not before - MAX_CLOCK_DIFFERENCE <= down_at <= after + MAX_CLOCK_DIFFERENCE:
        raise EnvironmentFailure(f"{service} went down at {down_at}, but the Fault ran from {before} to {after}: "
                                 "an older failure, or the clocks differ by more than a minute")
    return down_at


def _wait_until_healthy(adapters: dict[str, Any], healthy_for: timedelta = HEALTHY_FOR) -> None:
    for _ in range(int(HEALTHY_TIMEOUT_S + (healthy_for - HEALTHY_FOR).total_seconds()) // 5):
        unhealthy = _unhealthy(adapters, healthy_for)
        if not unhealthy:
            return
        time.sleep(5)
    raise EnvironmentFailure(f"not healthy for {healthy_for.seconds} s in a row: {', '.join(unhealthy)}")


def _unhealthy(adapters: dict[str, Any], healthy_for: timedelta = HEALTHY_FOR) -> list[str]:
    now = datetime.now(UTC)
    out = []
    for service, source in _by_service(adapters, HistorySource).items():
        state = _status(adapters, service)
        history = _history(source, service, now - healthy_for, now)
        covered = history.up and history.up[0][0] <= now - healthy_for + timedelta(seconds=30)
        if state.state != "running" or state.health == "unhealthy" or not covered or not all(up for _, up in history.up) or len(history.starts) > 1:
            out.append(service)
    return out


def _restarts_before(fault_at: datetime, failed: str, config: TriageConfig, adapters: dict[str, Any]) -> dict[str, float]:
    """The circumstances of this run. Earlier runs leave restarts behind that the tools count as the same incident; they
    stay, as no real incident starts from a clean history, but a reader must see that the runs were not alike."""
    sources = _by_service(adapters, HistorySource)
    limits = onset_limits(config.onset, set(sources))
    return {"within_min": limits[failed].same_incident_gap_min} | {
        service: len(_history(source, service, fault_at - limits[service].lookback, fault_at).restarts(fault_at - limits[failed].gap, fault_at))
        for service, source in sources.items()}


def _history(source: HistorySource, service: str, start: datetime, end: datetime) -> History:
    try:
        return source.history(service, start, end)[0]
    except (ValueError, KeyError, OSError) as e:
        raise EnvironmentFailure(f"history of {service}: {e}") from e


def _status(adapters: dict[str, Any], service: str) -> Any:
    try:
        return _by_service(adapters, StateSource)[service].status(service)
    except (ValueError, KeyError, OSError) as e:
        raise EnvironmentFailure(f"state of {service}: {e}") from e


def _by_service(adapters: dict[str, Any], kind: type) -> dict[str, Any]:
    return {name: a for a in adapters.values() if isinstance(a, kind) for name in a.services}


class CannotGoOn(EnvironmentFailure):
    """Going on would only use up the Alerts: Phoenix is gone, so no run counts, or the Sandbox does not get healthy again."""


def run_matrix(situations: list[Situation], data: dict[str, Any], save: Callable[[dict[str, Any]], None], *, config: TriageConfig,
               model: BaseChatModel, adapters: dict[str, Any], trace: "Traced", short_waits: bool = False) -> bool:
    """Every run that data does not have yet, saved one by one. True when it was ended early and can be continued."""
    try:
        for s in situations:
            while todo := [n for n in range(1, s.runs + 1) if n not in _counted(data, s.id)]:
                if (failed := _failures(data, s.number)) > MAX_RERUNS:
                    print(f"{s.id}: given up after {failed} failures of the Sandbox, {len(todo)} runs are missing", flush=True)
                    break
                _hold(s, todo, data, save, config, model, adapters, trace, short_waits)
    except CannotGoOn as e:
        print(f"stopped: {e}", file=sys.stderr)
        return True
    except KeyboardInterrupt:
        return True
    return False


def _counted(data: dict[str, Any], situation_id: str) -> set[int]:
    return {r["alert_number"] for r in data["runs"] if r["situation_id"] == situation_id and r["result"] != "invalid"}


def _failures(data: dict[str, Any], situation: int) -> int:
    return sum(r["situation"] == situation and r["result"] == "invalid" and not r.get("without_phoenix") for r in data["runs"])


def _hold(s: Situation, todo: list[int], data: dict[str, Any], save: Callable[[dict[str, Any]], None], config: TriageConfig,
          model: BaseChatModel, adapters: dict[str, Any], trace: "Traced", short_waits: bool) -> None:
    """Injects once and triages every Alert of todo, until the first failure of the Sandbox. Whatever happens, it is healed."""
    config, given = _limits(s, config), without_sources(adapters, s.without)
    injection: dict[str, Any] = {"situation_id": s.id}
    data["injections"].append(injection)
    entry: dict[str, Any] = {}

    def begin(n: int) -> None:
        nonlocal entry
        attempt = 1 + sum(r["situation_id"] == s.id and r["alert_number"] == n for r in data["runs"])
        entry = {"run_id": f"{data['eval_id']}-{s.id}-{n}" + (f"-again{attempt - 1}" if attempt > 1 else ""), "situation": s.number,
                 "situation_id": s.id, "alert_number": n, "injection": len(data["injections"]) - 1, "report": None}

    def finish() -> None:
        data["runs"].append(entry)
        save(data)
        print(f"{entry['run_id']}: {entry['result']}: {entry['reason']}", flush=True)

    try:
        begin(todo[0])
        # what an earlier situation left behind within this time would be read as part of this one
        quiet = HEALTHY_FOR if short_waits and s.fault else _quiet_time(config, adapters)
        print(f"{s.id}: waiting until every service has been healthy for {quiet.seconds} s", flush=True)
        try:
            _wait_until_healthy(adapters, quiet)
        except EnvironmentFailure as e:  # nothing was injected or triaged yet, so this is no failed run
            raise CannotGoOn(f"{e}. Run `make heal`, then continue") from e
        alert_start, down = _inject_situation(s, injection, config, adapters)
        injection |= {"alert_started_at": alert_start.isoformat(), "readings": (first := _readings(given, alert_start, config))}
        for n in todo:
            begin(n)
            report, crash = _triage({"alerts": [s.alerts[n - 1]]}, alert_start, entry, config, model, given, trace)
            entry |= asdict(score_report(s.answer, report)) if report else _crashed(crash)
            _check_same_situation(down, first, given, alert_start, config, adapters)
            if report and (failed := _source_failures(report)):
                raise EnvironmentFailure(f"a source failed during the triage: {'; '.join(failed)}")
            if entry["run_id"] in trace.lost:
                if not phoenix_answers():
                    entry["without_phoenix"] = True
                    raise CannotGoOn(f"Phoenix does not answer at {PHOENIX}")
                raise EnvironmentFailure("its trace did not reach Phoenix completely")
            finish()
    except EnvironmentFailure as e:
        if isinstance(e, CannotGoOn) and not entry.get("result"):
            raise
        # what the run would have scored stays visible, so that nobody can lose a bad run by breaking the Sandbox
        entry |= {"result": "invalid", "reason": str(e), "would_have_been": entry.get("result")}
        finish()
        if isinstance(e, CannotGoOn):
            raise
    finally:
        print("healing the Sandbox; if this is interrupted, run `make heal`", flush=True)
        try:
            make("heal")
        except EnvironmentFailure as e:
            injection["heal_error"] = "make heal failed"  # not its output, as in _run
            print(f"warning: {e}", file=sys.stderr)
        save(data)


def _limits(s: Situation, config: TriageConfig) -> TriageConfig:
    if s.lookback_min is None:
        return config
    own = {k: v | {"lookback_min": s.lookback_min} for k, v in config.onset.items() if isinstance(v, dict)}
    return replace(config, onset=config.onset | own | {"lookback_min": s.lookback_min})


def without_sources(adapters: dict[str, Any], what: str | None) -> dict[str, Any]:
    """By what a source can tell, not by its product (ADR-0008)."""
    def hidden(a: Any) -> bool:
        if what == "history":
            return isinstance(a, HistorySource)
        return what == "host_logs" and isinstance(a, LogSource) and bool(a.covers & HOST_EVENTS)

    left = {name: a for name, a in adapters.items() if not hidden(a)}
    if what and len(left) == len(adapters):
        raise ValueError(f"a situation is about a missing source ({what}), but none is configured that could be taken away")
    return left


def _quiet_time(config: TriageConfig, adapters: dict[str, Any]) -> timedelta:
    return max(limit.gap for limit in onset_limits(config.onset, set(_by_service(adapters, StateSource))).values()) + ONSET_SLACK


def _inject_situation(s: Situation, injection: dict[str, Any], config: TriageConfig, adapters: dict[str, Any]) -> tuple[datetime, dict[str, datetime]]:
    """When the Alert starts, and since when each service is down that has to be."""
    down: dict[str, datetime] = {}
    if s.earlier_fault:
        service = s.earlier_fault.service
        down[service] = _inject(s.earlier_fault.target, service, injection.setdefault("earlier_fault", {}), adapters)
        lookback = onset_limits(config.onset, set(_by_service(adapters, StateSource)))[service].lookback
        print(f"{s.id}: waiting until {service} has been down for longer than {lookback}", flush=True)
        _sleep_until(down[service] + lookback + ONSET_SLACK)
    if s.fault:
        start = down[s.fault.service] = _inject(s.fault.target, s.fault.service, injection, adapters)
    else:
        start = datetime.now(UTC)
    _sleep_until(start + SETTLED_AFTER)
    _check_down(down, adapters)
    return start, down


def _sleep_until(at: datetime) -> None:
    time.sleep(max(0.0, (at - datetime.now(UTC)).total_seconds()))


def _check_down(down: dict[str, datetime], adapters: dict[str, Any]) -> None:
    for service in _by_service(adapters, StateSource):
        state = _status(adapters, service)
        if service not in down:
            if state.state != "running":
                raise EnvironmentFailure(f"{service} is {state.state}, but this situation needs it running")
        elif state.state == "running" or not state.ended_at or datetime.fromisoformat(state.ended_at) != down[service]:
            raise EnvironmentFailure(f"the Fault did not last: {service} is {state.state}, last exit {state.ended_at}")


def _check_same_situation(down: dict[str, datetime], first: dict[str, Any], given: dict[str, Any], alert_start: datetime,
                          config: TriageConfig, adapters: dict[str, Any]) -> None:
    """Minutes pass between the first and the last triage of one Fault: a limit can be crossed, or a log can lose its oldest lines."""
    _check_down(down, adapters)
    now = _readings(given, alert_start, config)
    if changed := [f"{name}: {first.get(name)} became {now.get(name)}" for name in first | now if first.get(name) != now.get(name)]:
        raise EnvironmentFailure(f"no longer the same situation: {'; '.join(changed)}")


def _readings(adapters: dict[str, Any], alert_start: datetime, config: TriageConfig) -> dict[str, Any]:
    """What code concludes from the sources for this Alert: each symptom and when it began, and what the logs show."""
    out: dict[str, Any] = {}
    try:
        for tool in build_infra_tools(adapters, alert_start, onset=config.onset):
            if tool.name not in ("service_status", "restart_count"):
                continue  # logs are read below, whatever their tool looks like
            for service in get_args(tool.args_schema.model_fields["service"].annotation):
                r = tool.func(service=service)
                if r.baseline and "error" in r.baseline:
                    raise EnvironmentFailure(f"{tool.name} {service}: {r.baseline['error']}")
                out[f"{tool.name} {service}"] = {"symptoms": dict(r.symptoms), "began_at": r.began_at and r.began_at.isoformat()}
        limits = onset_limits(config.onset, {name for a in adapters.values() for name in getattr(a, "services", ())})
        for name, source in adapters.items():
            for service in source.services if isinstance(source, LogSource) else ():
                start = alert_start - limits[service].lookback
                try:
                    read = source.log_events(service, start, alert_start + ONSET_SLACK)
                except PermissionError:
                    out[f"{name} {service}"] = "not allowed to read"
                    continue
                out[f"{name} {service}"] = {"events": [f"{e.kind} {e.at.isoformat()}" for e in read.events],
                                            "complete": read.complete_since is not None and read.complete_since <= start}
    except (ValueError, KeyError, OSError) as e:
        raise EnvironmentFailure(f"a source could not be read: {e}") from e
    return out


def summarize(data: dict[str, Any], situations: list[Situation], *, interrupted: bool) -> dict[str, Any]:
    """data with everything that follows from its runs. Only counted runs are measured: an invalid one says nothing about the assistant."""
    counted = [r for r in data["runs"] if r["result"] != "invalid"]
    needed = sum(s.runs for s in situations)
    per_situation = {}
    for number in sorted({s.number for s in situations}):
        results_ = Counter(r["result"] for r in counted if r["situation"] == number)
        runs = sum(s.runs for s in situations if s.number == number)
        per_situation[str(number)] = {"runs_needed": runs, "counted": results_.total(), "counts": dict(results_), "sandbox_failures": _failures(data, number),
                                      "explain_from_traces": results_["pass"] < math.ceil(0.8 * runs)}  # 40 of 50
    passes, untrustworthy = (sum(r["result"] == kind for r in counted) for kind in ("pass", "not_trustworthy"))
    complete = len(counted) == needed
    tools = sorted({name for r in counted for name in r.get("tool_calls_s", {})})
    tokens = [r["tokens"] for r in counted if r["tokens"]]
    identity = data["identity"]
    return data | {
        "interrupted": interrupted, "complete": complete,
        # code and prompts were written with the development Alerts in view, so these prove nothing
        "publishable": complete and not interrupted and not identity["dirty"] and not identity["short_waits"]
                       and identity["runs_limit"] is None and identity["alerts"] != "development",
        "counts": dict(Counter(r["result"] for r in data["runs"])),
        "situations": per_situation,
        # #32: at least 270 passes of 300, and none that would mislead
        "criteria": {"passes": passes, "passes_needed": math.ceil(0.9 * needed), "not_trustworthy": untrustworthy,
                     # the third criterion, no mismatched Citation, is for a person: see NOT_SCORED
                     "met_apart_from_citations": complete and passes >= math.ceil(0.9 * needed) and untrustworthy == 0},
        "performance": {
            "percentile_method": PERCENTILE_METHOD,
            "triage_s": percentiles(r["triage_duration_s"] for r in counted),
            "model_call_s": percentiles(s for r in counted for s in r["model_calls_s"]),
            "tool_call_s": {name: percentiles(s for r in counted for s in r["tool_calls_s"].get(name, [])) for name in tools},
            "tokens_input": percentiles((t["input"] for t in tokens), 50, 95),  # n is lower when a reply came without its usage
            "tokens_output": percentiles((t["output"] for t in tokens), 50, 95),
            "steps": percentiles((r["steps"] for r in counted if r["steps"] is not None), 50, 95),
            "errors": percentiles((_errors(r) for r in counted), 50, 95),
        },
    }


def _errors(run: dict[str, Any]) -> int:
    """Failed tool calls and unusable model replies; a crash is one."""
    return run["tool_calls"]["failed"] + (len(run["report"]["model_problems"]) if run["report"] else 1)


def save_results(file: Path, data: dict[str, Any]) -> None:
    """All or nothing: an interruption must not leave half a file. shortcut: writes every report again after each run,
    about 5 MB at the end of 300; one file per run when that takes noticeable time."""
    temporary = file.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    for attempt in range(60):
        try:
            os.replace(temporary, file)
            return
        except PermissionError:  # Windows, while another program has the file open
            if attempt == 59:
                raise
            time.sleep(1)


def _sha256(*files: Path) -> str:
    return hashlib.sha256("".join(f"{f.as_posix()} {hashlib.sha256(f.read_bytes()).hexdigest()}\n" for f in sorted(files)).encode()).hexdigest()


def _files(folder: Path) -> list[Path]:
    return [f for f in folder.rglob("*") if f.is_file() and "__pycache__" not in f.parts]


def matrix_identity(*, commit: str, dirty: bool, model: dict[str, Any], config: TriageConfig, knowledge_base_sha256: str, alerts: str,
                    runs_limit: int | None, short_waits: bool) -> dict[str, Any]:
    """What has to be the same for two parts of one eval. shortcut: a model is known by its name; one that is replaced
    under the same name is not noticed. Ask the provider for its digest when that can happen between two parts."""
    return {
        "commit": commit, "dirty": dirty, "code_sha256": _sha256(*_files(Path("src/sre_agent")), Path("uv.lock"), Path("Modelfile")),
        "sandbox_sha256": _sha256(*(f for f in _files(Path("sandbox")) if f.suffix != ".md"), Path("Makefile")), "config_sha256": _sha256(Path("sre-agent.toml")),
        "model": _public(model), "prompt_sha256": _prompts_sha256(config), "knowledge_base_sha256": knowledge_base_sha256,
        "alerts": alerts, "matrix_sha256": _sha256(*(f for f in _files(MATRIX) if f.suffix == ".toml" or f.name == f"alerts.{alerts}.json")),
        "runs_limit": runs_limit, "short_waits": short_waits,
    }


def _public(model: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in model.items() if k not in ("base_url", "api_key_env")}  # the address may be private


def _prompts_sha256(config: TriageConfig) -> dict[str, str | None]:
    prompts = {name: getattr(config, f"{name}_prompt") for name in ("supervisor", "infra", "knowledge")}
    return {name: text and hashlib.sha256(text.encode()).hexdigest() for name, text in prompts.items()}


def results(*, eval_id: str, commit: str, dirty: bool, traced: bool, interrupted: bool, runs_per_scenario: int, model: dict[str, Any],
            config: TriageConfig, knowledge_base_sha256: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "eval_id": eval_id, "commit": commit, "dirty": dirty, "traced": traced, "interrupted": interrupted,
        # an invalid run says nothing about the assistant, so with one a Scenario has too few runs that count
        "publishable": traced and not dirty and not interrupted and runs_per_scenario >= MIN_RUNS and all(r["result"] != "invalid" for r in runs),
        "model": _public(model),
        "prompt_sha256": _prompts_sha256(config),
        "knowledge_base_sha256": knowledge_base_sha256,
        "runs_per_scenario": runs_per_scenario,
        "counts": dict(Counter(r["result"] for r in runs)),
        "not_scored": NOT_SCORED,
        "runs": runs,
    }


def knowledge_sha256(db: Path) -> str:
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute("SELECT heading, body, kind, source, reviewer FROM sections ORDER BY source, rowid").fetchall()
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def phoenix_answers() -> bool:
    try:
        with urllib.request.urlopen(PHOENIX, timeout=3):
            return True
    except OSError:
        return False


class Traced:
    """Opens a trace per run and remembers the runs that lost spans, or after which Phoenix was gone."""

    def __init__(self, trace: Callable[[str], AbstractContextManager], failed_exports: list[Any]) -> None:
        self.trace, self.failed_exports = trace, failed_exports
        self.lost: list[str] = []

    @contextmanager
    def __call__(self, run_id: str):
        try:
            with self.trace(run_id):
                yield
        finally:
            if self.failed_exports or not phoenix_answers():
                self.lost.append(run_id)
            self.failed_exports.clear()


def _phoenix_trace() -> Traced:
    # only in the `eval` dependency group, and not needed with --no-trace
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from phoenix.otel import BatchSpanProcessor, HTTPSpanExporter, register

    failed_exports: list[Any] = []

    class Exporter(HTTPSpanExporter):
        def export(self, spans: Any) -> Any:  # the processor drops spans that could not be sent, and tells nobody
            try:
                result = super().export(spans)
            except Exception:
                failed_exports.append("raised")
                raise
            if result.name != "SUCCESS":
                failed_exports.append(result)
            return result

    provider = register(project_name="sre-agent-eval", endpoint=f"{PHOENIX}/v1/traces", verbose=False)
    # batch: sent in the background, as a Phoenix that is gone would otherwise use up the triage's time limit
    provider.add_span_processor(BatchSpanProcessor(Exporter(endpoint=f"{PHOENIX}/v1/traces")))  # replaces register()'s own
    LangChainInstrumentor().instrument(tracer_provider=provider)
    tracer = provider.get_tracer("sre-agent-eval")

    @contextmanager
    def trace(run_id: str):
        with tracer.start_as_current_span(run_id) as span:
            span.set_attribute("openinference.span.kind", "AGENT")
            yield
        if not provider.force_flush():  # gave up waiting, so spans are missing
            failed_exports.append("time-out")

    return Traced(trace, failed_exports)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="make eval")
    parser.add_argument("--runs", type=int, help=f"runs per Scenario, by default {MIN_RUNS}; fewer may not be published. With --matrix: at "
                                                 "most this many per folder, by default all")
    parser.add_argument("--no-trace", action="store_true", help="run without Phoenix; the results may not be published")
    parser.add_argument("--commit", default="unknown")
    parser.add_argument("--clean", action="store_true", help="the working tree has no changes; without this the results are marked dirty")
    parser.add_argument("--matrix", action="store_true", help="the stress matrix instead of the Scenarios")
    parser.add_argument("--alerts", default="development", help="with --matrix: which set, alerts.<set>.json in each folder")
    parser.add_argument("--continue", dest="continued", metavar="EVAL_ID", help="with --matrix: go on with an eval that was interrupted")
    parser.add_argument("--short-waits", action="store_true", help="with --matrix, for development: a Fault does not wait until the one before it is out of reach")
    args = parser.parse_args(argv)
    if args.runs is not None and args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.matrix and args.no_trace:
        parser.error("--matrix needs Phoenix: a run without its trace does not count")
    if not args.matrix and (args.continued or args.short_waits):
        parser.error("--continue and --short-waits belong to --matrix")
    if not re.fullmatch(r"[a-z0-9-]+", args.alerts) or not re.fullmatch(r"[0-9TZ]+", args.continued or "0"):
        parser.error("--alerts is a name like `development`, --continue an id like 20261228T100000Z")

    for stream in (sys.stdout, sys.stderr):  # a name or message this console cannot show must not end the eval
        stream.reconfigure(errors="backslashreplace")

    cfg = tomllib.loads(Path("sre-agent.toml").read_text(encoding="utf-8"))
    config, model = triage_config(cfg), build_chat_model(cfg["model"])
    adapters = build_adapters({k: v for k, v in cfg["sources"].items() if k != "knowledge_base"})
    services = _by_service(adapters, StateSource).keys() & _by_service(adapters, HistorySource).keys()
    started_at = datetime.now(UTC)
    names = {"services": services, "tools": {t.name for t in build_infra_tools(adapters, started_at)}}
    try:
        scenarios = [] if args.matrix else load_scenarios(Path("scenarios"), **names)
        situations = load_matrix(MATRIX, alerts=args.alerts, runs=args.runs, **names) if args.matrix else []
        for s in situations:
            without_sources(adapters, s.without)
        down = [s for s in sorted(services) if _status(adapters, s).state != "running"]
    except (ValueError, EnvironmentFailure) as e:
        sys.exit(f"error: {e}")
    if down:
        sys.exit(f"error: not running: {', '.join(down)}; start the Sandbox with `make up`, or `make heal` after an eval that was cut off")
    if not args.no_trace and not phoenix_answers():
        sys.exit(f"error: Phoenix does not answer at {PHOENIX}. Start it (`phoenix serve`), or use `make eval ARGS=--no-trace` "
                 "for results that may not be published.")
    trace = None if args.no_trace else _phoenix_trace()

    if args.matrix:
        _main_matrix(args, situations, cfg, config, model, adapters, trace, started_at)
        return

    args.runs = args.runs or MIN_RUNS
    eval_id = started_at.strftime("%Y%m%dT%H%M%SZ")
    OUT.mkdir(parents=True, exist_ok=True)
    db = OUT / f"{eval_id}.db"  # this eval's own, so nothing loaded meanwhile changes it
    try:
        for pack in dict.fromkeys(s.pack for s in scenarios):
            load_runbooks(db, pack.runbooks, pack.reviewer)
    except ValueError as e:
        sys.exit(f"error: {e}")
    adapters["knowledge_base"] = KnowledgeSource(db)

    runs, interrupted = evaluate(scenarios, eval_id=eval_id, runs=args.runs, config=config, model=model, adapters=adapters, trace=trace or nullcontext)

    data = results(eval_id=eval_id, commit=args.commit, dirty=not args.clean, traced=trace is not None and not trace.lost,
                   interrupted=interrupted, runs_per_scenario=args.runs, model=cfg["model"], config=config,
                   knowledge_base_sha256=knowledge_sha256(db), runs=runs)
    file = OUT / f"{eval_id}.json"
    file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{data['counts']}, publishable: {data['publishable']}. Not scored: {'; '.join(NOT_SCORED)}. Wrote {file}")
    if interrupted:
        sys.exit(130)


def _main_matrix(args: argparse.Namespace, situations: list[Situation], cfg: dict[str, Any], config: TriageConfig, model: BaseChatModel,
                 adapters: dict[str, Any], trace: Traced, started_at: datetime) -> None:
    eval_id = args.continued or started_at.strftime("%Y%m%dT%H%M%SZ")
    file, db = OUT / f"matrix-{eval_id}.json", OUT / f"matrix-{eval_id}.db"
    new_db = db.with_suffix(".new")
    OUT.mkdir(parents=True, exist_ok=True)
    if args.continued and not file.exists():
        sys.exit(f"error: no {file} to continue")
    new_db.unlink(missing_ok=True)  # made again, so that it holds the Runbooks of now, and those have to be the same
    matrix = read_matrix(MATRIX)
    try:
        load_runbooks(new_db, matrix.runbooks, matrix.reviewer)
    except ValueError as e:
        sys.exit(f"error: {e}")
    identity = matrix_identity(commit=args.commit, dirty=not args.clean, model=cfg["model"], config=config, knowledge_base_sha256=knowledge_sha256(new_db),
                               alerts=args.alerts, runs_limit=args.runs, short_waits=args.short_waits)
    data: dict[str, Any] = {"eval_id": eval_id, "identity": identity, "not_scored": NOT_SCORED, "injections": [], "runs": []}
    if args.continued:
        data = json.loads(file.read_text(encoding="utf-8"))
        if changed := [name for name in identity if data["identity"].get(name) != identity[name]]:
            sys.exit(f"error: {eval_id} cannot be continued, these are not the same: {', '.join(changed)}")
    os.replace(new_db, db)
    adapters = adapters | {"knowledge_base": KnowledgeSource(db)}
    try:
        # also loads the model, so that the first triage does not measure that. No Alert is used up when it does not answer.
        model.invoke("Reply with OK.")
    except Exception as e:  # noqa: BLE001 - each provider has its own errors
        sys.exit(f"error: the model does not answer: {e!r}")

    interrupted = run_matrix(situations, data, lambda d: save_results(file, summarize(d, situations, interrupted=True)), config=config,
                             model=model, adapters=adapters, trace=trace, short_waits=args.short_waits)

    data = summarize(data, situations, interrupted=interrupted)
    save_results(file, data)
    print(f"{data['counts']}, criteria: {data['criteria']}, publishable: {data['publishable']}. Not scored: {'; '.join(NOT_SCORED)}. Wrote {file}")
    if interrupted:
        print(f"continue with --continue {eval_id}")
        sys.exit(130)


if __name__ == "__main__":
    main()
