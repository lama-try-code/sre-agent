"""Infra Specialist sources and tools (ADR-0004): typed, read-only, queries kept in adapter code.

Each tool returns a Reading: compact data, a baseline from before the Alert, and the raw responses.
Interpreting raw output (e.g. Docker "stopped") happens here, not in the prompt."""

import http.client
import json
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from pydantic import create_model

# Baseline is read this long before the Alert started, so the symptom's own onset is not in it.
BASELINE_BEFORE_ALERT = timedelta(minutes=5)
RESTART_WINDOW = "15m"
SOURCE_TIMEOUT_S = 10
RESTART_WINDOW_TD = timedelta(minutes=15)
# How a Hypothesis words a state that is nothing wrong; true or not, it explains no Alert.
NORMAL_STATES = {"running", "is running", "healthy", "is healthy"}


@dataclass(frozen=True)
class Reading:
    data: dict[str, Any]
    baseline: dict[str, Any] | None
    raw: dict[str, Any]
    observed_at: datetime  # the instant data describes; a metric window ends here
    baseline_at: datetime | None  # the same for baseline
    symptom: bool = False  # data shows something wrong by itself, whatever the baseline
    changed: bool | None = None  # the symptom was not there at the baseline; None: nothing to compare with


def _docker_inspect(container: str) -> Any:
    # utf-8: the Windows default codepage breaks on non-ASCII output
    try:
        out = subprocess.run(
            ["docker", "inspect", container],
            capture_output=True, encoding="utf-8", check=False, timeout=SOURCE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        raise ValueError(f"docker inspect {container} timed out after {SOURCE_TIMEOUT_S}s") from e
    if out.returncode != 0:
        raise ValueError(f"docker inspect {container} failed: {out.stderr.strip()}")
    return json.loads(out.stdout)


@dataclass
class DockerSource:
    """services maps a configured service name to its container name."""

    services: dict[str, str]
    inspect: Callable[[str], Any] = _docker_inspect
    specialist: Literal["infra"] = "infra"


def _prometheus_fetch(base_url: str) -> Callable[[str, datetime], Any]:
    def fetch(query: str, at: datetime) -> Any:
        url = f"{base_url}/api/v1/query?" + urllib.parse.urlencode({"query": query, "time": at.timestamp()})
        try:
            with urllib.request.urlopen(url, timeout=SOURCE_TIMEOUT_S) as resp:
                return json.load(resp)
        except http.client.HTTPException as e:  # e.g. a truncated body; not an OSError
            raise ValueError(f"Prometheus response could not be read: {e!r}") from e

    return fetch


@dataclass
class PrometheusSource:
    """jobs maps a configured service name to its Prometheus job label."""

    base_url: str
    jobs: dict[str, str]
    fetch: Callable[[str, datetime], Any] | None = None
    specialist: Literal["infra"] = "infra"

    def value(self, query: str, at: datetime) -> tuple[float | None, Any]:
        """Instant query; None when no series matches (a missing target is not a zero)."""
        payload = (self.fetch or _prometheus_fetch(self.base_url))(query, at)
        if payload.get("status") != "success":
            raise ValueError(f"Prometheus query failed: {payload.get('error', payload)}")
        result = payload["data"]["result"]
        # shortcut: one instance per job; aggregate over instances when a multi-replica service is needed.
        if len(result) > 1:
            raise ValueError(f"Prometheus query is ambiguous: {len(result)} series match {query}")
        return (float(result[0]["value"][1]) if result else None), payload


def container_state(state: dict[str, Any]) -> str:
    status = state["Status"]
    if status != "exited":
        return status  # running, restarting, paused, created, dead
    if state["OOMKilled"]:
        return "oom_killed"
    # shortcut: any non-zero exit reads as crashed, though an app may exit non-zero on purpose; the raw
    # exit_code stays in the data so a reader can tell.
    return "crashed" if state["ExitCode"] != 0 else "stopped"


def build_infra_tools(adapters: dict[str, Any], alert_start: datetime) -> list[StructuredTool]:
    """Register a tool only when its source is configured; service is an enum of configured services."""
    # isinstance, not just the key: test stand-ins that only name a Specialist back no tool
    docker = d if isinstance(d := adapters.get("docker"), DockerSource) else None
    prom = p if isinstance(p := adapters.get("prometheus"), PrometheusSource) else None
    baseline_at = alert_start - BASELINE_BEFORE_ALERT
    tools = []

    def args_for(services: dict[str, str]):
        return create_model("ServiceArgs", service=(Literal[tuple(services)], ...))

    if docker:

        def service_status(service: str) -> Reading:
            observed_at = datetime.now(UTC)
            [container] = docker.inspect(docker.services[service])
            s = container["State"]
            exit_code = s["ExitCode"]
            data = {
                "state": container_state(s),
                "exit_code": exit_code,
                "signal": exit_code - 128 if exit_code > 128 else None,
                "health": s.get("Health", {}).get("Status"),  # None when the image defines no healthcheck
                "oom_killed": s["OOMKilled"],
                "restart_count": container["RestartCount"],
                "finished_at": s["FinishedAt"],
            }
            raw = {"docker_inspect": container}
            baseline = None
            if prom and service in prom.jobs:
                try:
                    up, raw["prometheus_up_baseline"] = prom.value(f'up{{job="{prom.jobs[service]}"}}', baseline_at)
                    baseline = {"up": up}
                except (ValueError, KeyError, OSError) as e:  # keep the Docker reading without its history
                    baseline = {"error": f"baseline unavailable: {e}"}
            # Docker's restart count covers the container's whole life; only a restart near the Alert is a symptom
            restarted = (data["restart_count"] > 0
                         and datetime.fromisoformat(s["FinishedAt"]) >= alert_start - RESTART_WINDOW_TD)
            symptom = data["state"] != "running" or data["health"] == "unhealthy" or data["oom_killed"] or restarted
            # `up` can only tell that a stop or restart is new; it says nothing about an unhealthy but running container
            up_before = (baseline or {}).get("up")
            changed = up_before == 1 if up_before is not None and (data["state"] != "running" or restarted) else None
            return Reading(data, baseline, raw, observed_at, baseline_at if baseline else None, symptom, changed)

        tools.append(StructuredTool.from_function(
            service_status, name="service_status", args_schema=args_for(docker.services),
            description="The service's container state (running, stopped, crashed, oom_killed, restarting) "
            "with exit code, signal, OOMKilled, restart count and finish time; baseline is whether it was up before the Alert.",
        ))

    if prom:

        def restart_count(service: str) -> Reading:
            query = f'changes(process_start_time_seconds{{job="{prom.jobs[service]}"}}[{RESTART_WINDOW}])'
            # Window anchored on the Alert, not the wall clock, so a late triage still sees restarts near it.
            observed_at = min(datetime.now(UTC), alert_start + RESTART_WINDOW_TD)
            now, raw_now = prom.value(query, observed_at)
            before, raw_before = prom.value(query, baseline_at)
            instances = {r["metric"].get("instance") for raw in (raw_now, raw_before) for r in raw["data"]["result"]}
            if len(instances) > 1:
                raise ValueError(f"current and baseline come from different instances: {sorted(map(str, instances))}")
            key = f"restarts_{RESTART_WINDOW}"
            return Reading({key: now}, {key: before}, {"now": raw_now, "baseline": raw_before}, observed_at, baseline_at,
                           bool(now), None if now is None or before is None else now > before)

        tools.append(StructuredTool.from_function(
            restart_count, name="restart_count", args_schema=args_for(prom.jobs),
            description=f"How many times the service's process start time changed within {RESTART_WINDOW} around the Alert, "
            "with the same count for the window before it. Restarts between two scrapes can be missed.",
        ))
    return tools
