"""T1: measure tool calling of candidate models on this project's tool signatures.

Tools here are stubs: only their names, docstrings and typed arguments matter, nothing runs.
Run: uv run python -m sre_agent.benchmark [config.toml]
"""

import sys
import time
import tomllib
from dataclasses import dataclass
from statistics import mean
from typing import Literal

import openai
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from pydantic import ValidationError

from sre_agent.model import build_chat_model

Service = Literal["api", "worker", "postgres", "redis"]


@tool
def service_status(service: Service) -> str:
    """Check whether a service container is up, healthy and running."""


@tool
def restart_count(service: Service, window_minutes: int = 30) -> str:
    """Count container restarts of a service over the last window, with the pre-alert baseline."""


@tool
def error_rate(service: Service, window_minutes: int = 15) -> str:
    """HTTP 5xx error rate of a service over the last window, with the pre-alert baseline."""


@tool
def queue_depth(queue: Literal["jobs"], window_minutes: int = 15) -> str:
    """Depth of a job queue over the last window, with the pre-alert baseline."""


@tool
def search_logs(
    service: Service,
    level: Literal["error", "warning", "info"] = "error",
    text: str = "",
    window_minutes: int = 15,
) -> str:
    """Search a service's logs by level and text over the last window."""


@tool
def recent_changes(hours: int = 24) -> str:
    """List pull requests merged and deploys made in the last hours."""


@tool
def pr_diff(pr_number: int, paths: list[str] | None = None) -> str:
    """Read the diff of a pull request, optionally only for some paths."""


@tool
def component_map() -> str:
    """Read the map of which service depends on which."""


@tool
def service_config(service: Service) -> str:
    """Read a service's running configuration, with secret values masked."""


@tool
def search_knowledge_base(query: str) -> str:
    """Search runbooks and accepted postmortems for passages matching the query."""


@tool
def read_document_section(document_id: str, section: str) -> str:
    """Read one section of a knowledge base document."""


TOOLS = [
    service_status, restart_count, error_rate, queue_depth, search_logs, recent_changes,
    pr_diff, component_map, service_config, search_knowledge_base, read_document_section,
]
TOOLS_BY_NAME = {t.name: t for t in TOOLS}


@dataclass(frozen=True)
class Case:
    prompt: str
    tool: str
    args: dict  # only these keys are checked; other arguments may take any valid value


@dataclass(frozen=True)
class CaseResult:
    tool_correct: bool
    args_valid: bool
    malformed: bool


CASES = [
    Case("Alert: api is not responding. Check whether the api service is running.",
         "service_status", {"service": "api"}),
    Case("The worker container may be crash looping. How many times did worker restart in the last 60 minutes?",
         "restart_count", {"service": "worker", "window_minutes": 60}),
    Case("Users report failed requests. What is the error rate of the api service?",
         "error_rate", {"service": "api"}),
    Case("Jobs are piling up. Check the depth of the jobs queue.",
         "queue_depth", {"queue": "jobs"}),
    Case("Find error log lines from the api containing 'connection refused'.",
         "search_logs", {"service": "api", "level": "error", "text": "connection refused"}),
    Case("Which pull requests were merged or deployed in the last 6 hours?",
         "recent_changes", {"hours": 6}),
    Case("Show me the diff of pull request 42, only the files under migrations/.",
         "pr_diff", {"pr_number": 42, "paths": ["migrations/"]}),
    Case("Which services does the api depend on?",
         "component_map", {}),
    Case("The worker may have a bad DATABASE_URL. Read the worker's running configuration.",
         "service_config", {"service": "worker"}),
    Case("Find a runbook for the log line 'column \"user_name\" does not exist'.",
         "search_knowledge_base", {}),
]

SYSTEM = (
    "You are an SRE assistant. Answer each request by calling exactly one of the given tools "
    "with the right arguments. Do not answer in text."
)


def score_case(case: Case, reply: AIMessage) -> CaseResult:
    # malformed: no parseable tool call at all; more than one call breaks "exactly one" and is wrong
    if not reply.tool_calls:
        return CaseResult(tool_correct=False, args_valid=False, malformed=True)
    call = reply.tool_calls[0]
    if call["name"] != case.tool or len(reply.tool_calls) + len(reply.invalid_tool_calls) > 1:
        return CaseResult(tool_correct=False, args_valid=False, malformed=False)
    try:
        # compare validated values, so "60" == 60 and an omitted default counts as given
        given = TOOLS_BY_NAME[case.tool].args_schema.model_validate(call["args"]).model_dump()
    except ValidationError:
        return CaseResult(tool_correct=True, args_valid=False, malformed=False)
    matches = all(given.get(k) == v for k, v in case.args.items())
    return CaseResult(tool_correct=True, args_valid=matches, malformed=False)


def run_candidate(cfg: dict) -> dict:
    model = build_chat_model(cfg).bind_tools(TOOLS)
    results, latencies = [], []
    for case in CASES:
        start = time.perf_counter()
        try:
            reply = model.invoke([SystemMessage(SYSTEM), HumanMessage(case.prompt)])
            results.append(score_case(case, reply))
        except openai.APIConnectionError:
            raise  # an unreachable endpoint is a setup error, not a model score
        except Exception as e:  # noqa: BLE001 -- an endpoint that rejects tool calls counts as malformed, not a crash
            print(f"  {cfg['name']}: {case.tool} failed: {e}", file=sys.stderr)
            results.append(CaseResult(tool_correct=False, args_valid=False, malformed=True))
        latencies.append(time.perf_counter() - start)
    n = len(results)
    return {
        "name": cfg["name"],
        "tool_correct": sum(r.tool_correct for r in results) / n,
        "args_valid": sum(r.args_valid for r in results) / n,
        "malformed": sum(r.malformed for r in results) / n,
        "latency_s": mean(latencies),
    }


def main(config_path: str = "sre-agent.toml") -> None:
    with open(config_path, "rb") as f:
        candidates = tomllib.load(f)["benchmark"]["candidates"]
    print(f"{len(CASES)} cases per model\n")
    print("| model | correct tool | args correct | malformed | mean latency (s) |")
    print("|---|---|---|---|---|")
    for cfg in candidates:
        r = run_candidate(cfg)
        print(f"| {r['name']} | {r['tool_correct']:.0%} | {r['args_valid']:.0%} "
              f"| {r['malformed']:.0%} | {r['latency_s']:.2f} |")


if __name__ == "__main__":
    main(*sys.argv[1:])
