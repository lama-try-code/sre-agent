"""Infra Specialist sources and tools (ADR-0004): typed, read-only, queries kept in adapter code.

Each tool returns a Reading: compact data, a baseline from before the Alert, and the raw responses.
Interpreting raw output (e.g. Docker "stopped") happens here, not in the prompt."""

import http.client
import json
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from pydantic import create_model

from sre_agent.report import Onset

# Baseline is read this long before the Alert started, so the symptom's own onset is not in it.
BASELINE_BEFORE_ALERT = timedelta(minutes=5)
RESTART_WINDOW = "15m"
SOURCE_TIMEOUT_S = 10
RESTART_WINDOW_TD = timedelta(minutes=15)
# A symptom that began longer than this before the Alert is not what the Alert is about. Alert rules wait (`for:`)
# and people report late, so it is not zero.
ONSET_LOOKBACK = timedelta(hours=1)
# Every state a tool below can report as wrong. A Hypothesis about anything else cannot be supported by these tools.
SYMPTOMS = ("stopped", "crashed", "oom_killed", "restarted", "unhealthy", "paused", "created", "dead", "removing")
# What happens later than this after the Alert started did not cause it; a cause can show up one scrape late.
ONSET_SLACK = timedelta(minutes=1)


@dataclass(frozen=True)
class Reading:
    data: dict[str, Any]
    baseline: dict[str, Any] | None
    raw: dict[str, Any]
    observed_at: datetime  # the instant data describes; a metric window ends here
    baseline_at: datetime | None  # the same for baseline
    symptoms: dict[str, Onset] = field(default_factory=dict)  # each thing data shows to be wrong, and when it began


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
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ValueError(f"Prometheus query failed: {payload}")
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


def build_infra_tools(adapters: dict[str, Any], alert_start: datetime, last_alert_start: datetime | None = None) -> list[StructuredTool]:
    """Register a tool only when its source is configured; service is an enum of configured services.
    With several Alerts, a cause may lie between the first and the last one's start."""
    # isinstance, not just the key: test stand-ins that only name a Specialist back no tool
    docker = d if isinstance(d := adapters.get("docker"), DockerSource) else None
    prom = p if isinstance(p := adapters.get("prometheus"), PrometheusSource) else None
    baseline_at = alert_start - BASELINE_BEFORE_ALERT
    latest_onset = (last_alert_start or alert_start) + ONSET_SLACK

    def restarts(service: str, at: datetime) -> tuple[float | None, Any]:
        return prom.value(f'changes(process_start_time_seconds{{job="{prom.jobs[service]}"}}[{RESTART_WINDOW}])', at)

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
            running = data["state"] == "running"
            # the last exit; Docker writes year 1 when there was none. Other states (paused, created) have no time.
            exited_at = t if (t := datetime.fromisoformat(s["FinishedAt"])).year > 1 else None
            down_since = exited_at if s["Status"] in ("exited", "restarting") else None
            too_old = down_since is not None and down_since < alert_start - ONSET_LOOKBACK
            # the baseline must be from before the symptom, and the Alert may have fired or been typed long after it
            compared_at = min(baseline_at, down_since - BASELINE_BEFORE_ALERT) if down_since and down_since <= baseline_at and not too_old else baseline_at
            # Docker restarted it before this exit too, so this exit may be one of a loop
            in_loop = data["restart_count"] > running and data["state"] != "stopped"
            baseline, up_at_alert, restarts_long_before = None, None, None
            if prom and service in prom.jobs:
                up_query = f'up{{job="{prom.jobs[service]}"}}'
                try:
                    up, raw["prometheus_up_baseline"] = prom.value(up_query, compared_at)
                    if down_since and down_since < alert_start - ONSET_SLACK:
                        up_at_alert, raw["prometheus_up_at_alert"] = prom.value(up_query, min(observed_at, latest_onset))
                    if in_loop:
                        restarts_long_before, raw["prometheus_restarts_long_before"] = restarts(service, alert_start - ONSET_LOOKBACK)
                    baseline = {"up": up}
                except (ValueError, KeyError, OSError) as e:  # keep the Docker reading without its history
                    baseline = {"error": f"baseline unavailable: {e}"}
            up_before = (baseline or {}).get("up")

            def exit_onset() -> Onset:
                """When the container's last exit happened, as far as `up` before the Alert and the finish time tell."""
                # `up` cannot answer this: a service in a crash loop is up between two crashes
                if too_old or restarts_long_before:
                    return "long before the Alert"
                if up_before is None or up_at_alert == 1:  # up at the Alert: another container serves this job now
                    return "unknown"
                if in_loop and restarts_long_before is None:
                    return "unknown"
                if up_before != 1 or (running and exited_at and exited_at <= baseline_at):  # it was up again by then
                    return "same before the Alert"
                if exited_at is None or exited_at <= latest_onset:
                    return "new"
                # in a restart loop only the last exit has a time, and the first may have caused the Alert
                return "unknown" if data["restart_count"] > running else "after the Alert"

            symptoms: dict[str, Onset] = {}
            if s["Status"] == "exited":
                symptoms[data["state"]] = exit_onset()
            elif data["state"] == "restarting":  # exit code and OOM flag still describe the exit it restarts from
                if data["oom_killed"] or exit_code != 0:
                    symptoms["oom_killed" if data["oom_killed"] else "crashed"] = exit_onset()
                symptoms["restarted"] = exit_onset()
            elif not running:  # paused, created, dead: Docker does not say since when
                symptoms[data["state"]] = "unknown"
            # Docker's restart count covers the container's whole life; only a restart near the Alert is a symptom
            elif data["restart_count"] > 0 and exited_at and exited_at >= alert_start - RESTART_WINDOW_TD:
                symptoms["restarted"] = exit_onset()
            # neither `up` nor the finish time says since when these hold
            if data["health"] == "unhealthy":
                symptoms["unhealthy"] = "unknown"
            if data["oom_killed"]:
                symptoms.setdefault("oom_killed", "unknown")
            return Reading(data, baseline, raw, observed_at, compared_at if baseline else None, symptoms)

        tools.append(StructuredTool.from_function(
            service_status, name="service_status", args_schema=args_for(docker.services),
            description="The service's container state (running, stopped, crashed, oom_killed, restarting) "
            "with exit code, signal, OOMKilled, restart count and finish time; baseline is whether it was up before the Alert.",
        ))

    if prom:

        def restart_count(service: str) -> Reading:
            # The window ends at the Alert, not now: a late triage still sees what led to it, and not what came after.
            observed_at = min(datetime.now(UTC), latest_onset)
            now, raw_now = restarts(service, observed_at)
            before, raw_before = restarts(service, baseline_at)
            long_before, raw_long_before = restarts(service, alert_start - ONSET_LOOKBACK)
            instances = {r["metric"].get("instance") for raw in (raw_now, raw_before) for r in raw["data"]["result"]}
            if len(instances) > 1:
                raise ValueError(f"current and baseline come from different instances: {sorted(map(str, instances))}")
            key = f"restarts_{RESTART_WINDOW}"
            # shortcut: one restart shortly before the baseline hides one new restart (1 and 1); read the restart times
            # themselves when a planned restart next to an incident turns out to be common
            onset: Onset = "unknown" if before is None else "new" if (now or 0) > before else "same before the Alert"
            if long_before:  # a steady loop counts 3 in one window and 4 in the next, which is no change
                onset = "long before the Alert"
            return Reading({key: now}, {key: before}, {"now": raw_now, "baseline": raw_before, "long_before": raw_long_before}, observed_at, baseline_at,
                           {"restarted": onset} if now else {})

        tools.append(StructuredTool.from_function(
            restart_count, name="restart_count", args_schema=args_for(prom.jobs),
            description=f"How many times the service's process start time changed within the {RESTART_WINDOW} up to the Alert, "
            "with the same count for a window that ended before it. Restarts between two scrapes can be missed.",
        ))
    return tools
