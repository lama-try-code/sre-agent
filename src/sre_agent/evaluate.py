"""`make eval`: inject each Scenario's Fault into the Sandbox, triage it, score the report, heal. Never imported by the assistant.

Run from the repo folder; the Makefile passes the commit, as this file starts nothing but `make`."""

import argparse
import hashlib
import json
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
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import ToolMessage

from sre_agent.alert import alerts_from_alertmanager
from sre_agent.cli import build_adapters, triage_config
from sre_agent.infra import HistorySource, StateSource, build_infra_tools, onset_limits
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.model import build_chat_model
from sre_agent.onset import History
from sre_agent.report import TriageReport
from sre_agent.scoring import Scenario, load_scenarios, score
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


class Meter(BaseCallbackHandler):
    """Counts from outside triage() what the agents ask of the model."""

    def __init__(self) -> None:
        self.asked = 0
        self.answers: dict[str, str] = {}  # by tool call: every model call sends the whole history again
        self.usage: list[Any] = []

    def on_chat_model_start(self, serialized: Any, messages: Any, **kwargs: Any) -> None:
        self.answers.update({m.tool_call_id: str(m.content) for batch in messages for m in batch if isinstance(m, ToolMessage)})

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        message = response.generations[0][0].message
        self.usage.append(message.usage_metadata)
        # ask_* are the Supervisor's calls, counted as steps. shortcut: a tool it calls by mistake is counted here;
        # model_problems shows it. Tell the agents apart when that happens often.
        self.asked += sum(not c["name"].startswith("ask_") for c in message.tool_calls)

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        self.usage.append(None)

    def tool_calls(self) -> dict[str, int]:
        # a reply with only unknown tools is asked again and has no answer: it is in the report's model_problems
        return {"asked": self.asked, "failed": sum(a.startswith("Error:") for a in self.answers.values()),
                "repeated": sum(a.startswith("Already read") for a in self.answers.values())}

    def tokens(self) -> dict[str, int] | None:
        """None when any reply came without its usage: a sum of the others would be too low."""
        if not self.usage or not all(self.usage):
            return None
        return {"input": sum(u["input_tokens"] for u in self.usage), "output": sum(u["output_tokens"] for u in self.usage)}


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
        alert_start = _inject(scenario, entry, adapters)
        entry["restarts_before_fault"] = _restarts_before(alert_start, scenario.service, config, adapters)
        payload = scenario.alert | {"alerts": [a | {"startsAt": alert_start.isoformat()} for a in scenario.alert["alerts"]]}
        meter, crash = Meter(), None
        model.callbacks = [meter]
        with trace(entry["run_id"]):  # sends the trace when it ends, which is not triage time
            started = time.perf_counter()
            try:
                report = triage(alerts_from_alertmanager(payload), config, model=model, adapters=adapters)
            except Exception as e:  # noqa: BLE001 - a crash is a result of the assistant too, and must not end the other runs
                report, crash = None, e
            duration = time.perf_counter() - started
        entry |= {"triage_duration_s": round(duration, 1), "tool_calls": meter.tool_calls(), "tokens": meter.tokens(),
                  "steps": len(report.findings) if report else None, "report": report and report.model_dump(mode="json")}
        state = _status(adapters, scenario.service)
        if state.state == "running" or not state.ended_at or datetime.fromisoformat(state.ended_at) != alert_start:
            raise EnvironmentFailure(f"the Fault did not last: {scenario.service} is {state.state}, last exit {state.ended_at}")
        if report and (failed := _source_failures(report)):
            raise EnvironmentFailure(f"a source failed during the triage: {'; '.join(failed)}")
        entry |= asdict(score(scenario, report)) if report else {"result": "inconclusive", "reason": f"the triage crashed: {crash!r}"}
    except EnvironmentFailure as e:
        entry |= {"result": "invalid", "reason": str(e)}
    finally:
        print("healing the Sandbox; if this is interrupted, run `make heal`", flush=True)
        try:
            make("heal")
        except EnvironmentFailure as e:
            entry["heal_error"] = "make heal failed"  # not its output: that can hold this PC's paths, and the file may be published
            print(f"warning: {e}", file=sys.stderr)


def _source_failures(report: TriageReport) -> list[str]:
    """Without its state or history a service cannot be diagnosed, however good the assistant is."""
    return [p for p in report.model_problems if p.startswith(SOURCE_FAILED)] + [
        f"{e.tool} {e.args.get('service')}: {e.baseline['error']}" for e in report.evidence if e.baseline and "error" in e.baseline]


def _inject(scenario: Scenario, entry: dict[str, Any], adapters: dict[str, Any]) -> datetime:
    """Returns when the service went down, by the platform's clock: the PC's can differ, and the Evidence uses the platform's."""
    before = datetime.now(UTC)
    make(scenario.fault)
    after = datetime.now(UTC)
    time.sleep(FAULT_VISIBLE_AFTER_S)
    state = _status(adapters, scenario.service)
    # shortcut: only a Fault that ends a process has such a time; a network cut (#17) needs another source for it
    if state.state == "running" or not state.ended_at:
        raise EnvironmentFailure(f"the Fault did not take: {scenario.service} is {state.state}")
    down_at = datetime.fromisoformat(state.ended_at)
    entry |= {"alert_started_at": down_at.isoformat(), "fault_returned_at_pc_clock": after.isoformat(),
              "fault_minus_pc_clock_s": round((down_at - after).total_seconds(), 1)}
    if not before - MAX_CLOCK_DIFFERENCE <= down_at <= after + MAX_CLOCK_DIFFERENCE:
        raise EnvironmentFailure(f"{scenario.service} went down at {down_at}, but the Fault ran from {before} to {after}: "
                                 "an older failure, or the clocks differ by more than a minute")
    return down_at


def _wait_until_healthy(adapters: dict[str, Any]) -> None:
    for _ in range(HEALTHY_TIMEOUT_S // 5):
        unhealthy = _unhealthy(adapters)
        if not unhealthy:
            return
        time.sleep(5)
    raise EnvironmentFailure(f"not healthy for {HEALTHY_FOR.seconds} s in a row: {', '.join(unhealthy)}")


def _unhealthy(adapters: dict[str, Any]) -> list[str]:
    now = datetime.now(UTC)
    out = []
    for service, source in _by_service(adapters, HistorySource).items():
        state = _status(adapters, service)
        history = _history(source, service, now - HEALTHY_FOR, now)
        covered = history.up and history.up[0][0] <= now - HEALTHY_FOR + timedelta(seconds=30)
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


def results(*, eval_id: str, commit: str, dirty: bool, traced: bool, interrupted: bool, runs_per_scenario: int, model: dict[str, Any],
            config: TriageConfig, knowledge_base_sha256: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    prompts = {name: getattr(config, f"{name}_prompt") for name in ("supervisor", "infra", "knowledge")}
    return {
        "eval_id": eval_id, "commit": commit, "dirty": dirty, "traced": traced, "interrupted": interrupted,
        # an invalid run says nothing about the assistant, so with one a Scenario has too few runs that count
        "publishable": traced and not dirty and not interrupted and runs_per_scenario >= MIN_RUNS and all(r["result"] != "invalid" for r in runs),
        "model": {k: v for k, v in model.items() if k not in ("base_url", "api_key_env")},  # the address may be private
        "prompt_sha256": {name: text and hashlib.sha256(text.encode()).hexdigest() for name, text in prompts.items()},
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
            result = super().export(spans)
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
        provider.force_flush()

    return Traced(trace, failed_exports)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="make eval")
    parser.add_argument("--runs", type=int, default=MIN_RUNS, help=f"runs per Scenario; fewer than {MIN_RUNS} may not be published")
    parser.add_argument("--no-trace", action="store_true", help="run without Phoenix; the results may not be published")
    parser.add_argument("--commit", default="unknown")
    parser.add_argument("--clean", action="store_true", help="the working tree has no changes; without this the results are marked dirty")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")

    for stream in (sys.stdout, sys.stderr):  # a name or message this console cannot show must not end the eval
        stream.reconfigure(errors="backslashreplace")

    cfg = tomllib.loads(Path("sre-agent.toml").read_text(encoding="utf-8"))
    config, model = triage_config(cfg), build_chat_model(cfg["model"])
    adapters = build_adapters({k: v for k, v in cfg["sources"].items() if k != "knowledge_base"})
    services = _by_service(adapters, StateSource).keys() & _by_service(adapters, HistorySource).keys()
    started_at = datetime.now(UTC)
    try:
        scenarios = load_scenarios(Path("scenarios"), services=services, tools={t.name for t in build_infra_tools(adapters, started_at)})
        down = [s for s in sorted(services) if _status(adapters, s).state != "running"]
    except (ValueError, EnvironmentFailure) as e:
        sys.exit(f"error: {e}")
    if down:
        sys.exit(f"error: not running: {', '.join(down)}; start the Sandbox with `make up`")
    if not args.no_trace and not phoenix_answers():
        sys.exit(f"error: Phoenix does not answer at {PHOENIX}. Start it (`phoenix serve`), or use `make eval ARGS=--no-trace` "
                 "for results that may not be published.")
    trace = None if args.no_trace else _phoenix_trace()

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


if __name__ == "__main__":
    main()
