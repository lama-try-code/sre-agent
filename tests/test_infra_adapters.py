"""Adapter contract (spec #6, seam 2): recorded Sandbox responses in, Evidence out."""

import http.client
import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_logs import log_of

from sre_agent.docker import DockerSource
from sre_agent.infra import build_infra_tools
from sre_agent.prometheus import PrometheusSource

FIXTURES = Path(__file__).parent / "fixtures"
ALERT_START = datetime(2026, 12, 26, 11, 42, 3, tzinfo=UTC)
def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def docker(fixture: str) -> DockerSource:
    return DockerSource({"api": "sre-sandbox-api-1"}, inspect=lambda container: load(fixture))


def prometheus(up=lambda at: True, starts=(), since: datetime | None = None, no_data: bool = False, not_recorded=None) -> PrometheusSource:
    """Answers a range query as Prometheus does: the samples it scraped, every 15 seconds, with their own times.
    up says whether the service answered at an instant; starts are its restarts; recording began at since and
    paused between the two instants of not_recorded."""

    def fetch(query: str, at: datetime):
        metric, seconds = re.fullmatch(r'(up|process_start_time_seconds)\{job="api"\}\[(\d+)s\]', query).groups()
        values = []
        for i in reversed(range(0, int(seconds), 15)):
            t = at - timedelta(seconds=i)
            if no_data or (since and t < since) or (not_recorded and not_recorded[0] <= t < not_recorded[1]):
                continue
            if metric == "up":
                values.append([t.timestamp(), "1" if up(t) else "0"])
            elif up(t):  # a service that does not answer reports no metric of its own
                values.append([t.timestamp(), str(max((s for s in starts if s <= t), default=ALERT_START - timedelta(days=9)).timestamp())])
        result = [{"metric": {"instance": "api:8000"}, "values": values}] if values else []
        return {"status": "success", "data": {"resultType": "matrix", "result": result}}

    return PrometheusSource("http://prom", {"api": "api"}, fetch=fetch)


def was_up(value: str | None = "1") -> PrometheusSource:
    """`up` had this value before the Alert, whenever that was, and nothing restarted; None is a job with no history."""
    return prometheus(lambda at: value == "1", no_data=value is None)


def run(tools, name: str, **args):
    return next(t for t in tools if t.name == name).func(**args)


def test_stopped_container_reads_as_stopped_with_up_baseline_from_before_the_alert():
    tools = build_infra_tools(
        {"docker": docker("docker_inspect_api_stopped.json"), "logs": log_of(docker("docker_inspect_api_stopped.json")),
         "prometheus": was_up()},
        ALERT_START,
    )

    ev = run(tools, "service_status", service="api")

    assert ev.data["state"] == "stopped"
    assert ev.data["exit_code"] == 0
    assert ev.data["oom_killed"] is False
    assert ev.data["finished_at"] == "2026-12-26T11:41:44.737506323Z"
    assert ev.data["health"] is None  # Docker keeps the last one, "unhealthy"; a small model took it for a contradiction
    assert ev.baseline == {"up": 1.0}


def test_running_container_reads_as_running():
    tools = build_infra_tools({"docker": docker("docker_inspect_api_running.json")}, ALERT_START)

    ev = run(tools, "service_status", service="api")

    assert ev.data["state"] == "running"
    assert ev.baseline is None  # no Prometheus configured, so no history to compare with


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"Status": "exited", "ExitCode": 137, "OOMKilled": True}, "oom_killed"),
        ({"Status": "exited", "ExitCode": 1, "OOMKilled": False}, "exited"),  # why is not Docker's to say
        ({"Status": "restarting", "ExitCode": 1, "OOMKilled": False}, "restarting"),
    ],
)
def test_container_state_is_derived_from_status_exit_code_and_oom(state, expected):
    source = DockerSource({"api": "c"}, inspect=lambda c: [{"RestartCount": 3, "State": {"FinishedAt": "2026-12-26T11:41:44.737506323Z", **state}}])

    ev = run(build_infra_tools({"docker": source}, ALERT_START), "service_status", service="api")

    assert ev.data["state"] == expected
    assert ev.data["signal"] == (9 if expected == "oom_killed" else None)


def test_restart_count_compares_the_window_ending_now_with_the_one_before_the_alert():
    tools = build_infra_tools(
        {"prometheus": prometheus(starts=[ALERT_START - timedelta(minutes=1)])},
        ALERT_START,
    )

    ev = run(tools, "restart_count", service="api")

    assert ev.data == {"restarts_15m": 1.0}
    assert ev.baseline == {"restarts_15m": 0.0}


def test_a_metric_with_no_series_is_none_not_zero():
    tools = build_infra_tools({"prometheus": was_up(None)}, ALERT_START)

    ev = run(tools, "restart_count", service="api")

    assert ev.data == {"restarts_15m": None}


def test_tools_register_only_for_configured_sources_and_constrain_service_to_configured_names():
    source = DockerSource({"api": "a", "worker": "w"}, inspect=lambda c: load("docker_inspect_api_running.json"))
    only_docker = build_infra_tools({"docker": source}, ALERT_START)

    assert [t.name for t in only_docker] == ["service_status"]
    schema = only_docker[0].args_schema.model_json_schema()
    assert schema["properties"]["service"]["enum"] == ["api", "worker"]
    with pytest.raises(ValueError, match="service"):
        only_docker[0].args_schema.model_validate({"service": "billing"})


def test_docker_reading_survives_an_unavailable_baseline_source():
    def refuse(query, at):
        raise ConnectionRefusedError("connection refused")

    tools = build_infra_tools(
        {"docker": docker("docker_inspect_api_stopped.json"), "prometheus": PrometheusSource("http://p", {"api": "api"}, fetch=refuse)},
        ALERT_START,
    )

    ev = run(tools, "service_status", service="api")

    assert ev.data["state"] == "exited"
    assert ev.baseline == {"error": "baseline unavailable: connection refused"}


def test_a_query_matching_several_instances_is_rejected():
    series = [{"metric": {"instance": f"api-{i}:8000"}, "values": [[0, "1"]]} for i in range(2)]
    source = PrometheusSource("http://p", {"api": "api"}, fetch=lambda q, at: {"status": "success", "data": {"result": series}})

    with pytest.raises(ValueError, match="ambiguous"):
        source.history("api", ALERT_START - timedelta(hours=1), ALERT_START)
    with pytest.raises(ValueError, match="different instances"):
        run(build_infra_tools({"prometheus": source}, ALERT_START), "restart_count", service="api")


def test_a_stalled_docker_and_a_truncated_prometheus_reply_are_adapter_errors(monkeypatch):
    def stall(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    def truncate(url, timeout):
        raise http.client.IncompleteRead(b"{")

    monkeypatch.setattr("subprocess.run", stall)
    monkeypatch.setattr("urllib.request.urlopen", truncate)

    with pytest.raises(ValueError, match="timed out"):
        DockerSource({"api": "c"}).inspect("c")
    with pytest.raises(ValueError, match="could not be read"):
        PrometheusSource("http://p", {"api": "api"}).history("api", ALERT_START - timedelta(hours=1), ALERT_START)


def test_a_restart_just_before_the_alert_is_seen_by_a_late_triage():
    tools = build_infra_tools({"prometheus": prometheus(starts=[ALERT_START - timedelta(minutes=1)])}, ALERT_START)  # long ago

    assert run(tools, "restart_count", service="api").symptoms == {"restarted": "new"}


def test_a_prometheus_reply_that_is_not_an_object_is_an_adapter_error():
    with pytest.raises(ValueError, match="Prometheus"):
        PrometheusSource("http://p", {"api": "api"}, fetch=lambda q, at: None).history("api", ALERT_START - timedelta(hours=1), ALERT_START)


def failing(exits, down_for: float = 20, recorded: float = 600, restart_count: int | None = None, extra_down=(), alert_start=ALERT_START):
    """api exits at these minutes before the Alert and is back so many seconds later. extra_down: (from, to) minutes
    before the Alert when it was stopped on purpose. Prometheus has `recorded` minutes of history."""
    at = [alert_start - timedelta(minutes=m) for m in exits]
    down = [(e, e + timedelta(seconds=down_for)) for e in at] + [tuple(alert_start - timedelta(minutes=m) for m in d) for d in extra_down]
    [container] = load("docker_inspect_api_running.json")
    container["RestartCount"] = len(exits) if restart_count is None else restart_count
    container["State"]["FinishedAt"] = at[-1].isoformat()
    if alert_start < down[len(at) - 1][1]:
        container["State"] |= {"Status": "restarting", "Restarting": True, "ExitCode": 1}
    history = prometheus(lambda t: not any(a <= t < b for a, b in down), sorted(b for _, b in down), alert_start - timedelta(minutes=recorded))
    source = DockerSource({"api": "api"}, inspect=lambda _: [container])
    return {"docker": source, "prometheus": history, "logs": log_of(source)}  # the log is what shows that it crashed


def every(minutes: float, since: float, until: float = 0) -> list[float]:
    return [since - i * minutes for i in range(int((since - until) / minutes) + 1)]


NEW, OLD, SAME = {"new"}, {"long before the Alert"}, {"same before the Alert"}


@pytest.mark.parametrize(("incident", "expected"), [
    # began within the hour, and the service was fine before
    ({"exits": [1]}, NEW),
    ({"exits": every(4, 22, 2)}, NEW),
    ({"exits": every(8, 22, 6)}, NEW),
    ({"exits": every(3, 22, 1)}, NEW),
    ({"exits": every(1, 30), "down_for": 55}, NEW),  # hardly ever up since it began
    ({"exits": [3, 2, 1], "recorded": 20}, NEW),  # `make up` 20 minutes ago
    ({"exits": every(1, 10), "down_for": 55, "recorded": 20}, NEW),
    ({"exits": [1], "recorded": 30}, NEW),  # the computer was off until 30 minutes ago
    ({"exits": [1], "extra_down": [(80, 30)]}, NEW),  # stopped on purpose, then started again
    ({"exits": [3, 1], "extra_down": [(66, 65.5)]}, NEW),  # a deploy about an hour ago
    # already so long before the Alert
    ({"exits": every(4, 361, 1)}, OLD),
    ({"exits": every(4, 361, 1), "restart_count": 1}, OLD),  # someone restarted it, which resets Docker's count
    ({"exits": every(14, 361, 1)}, OLD),
    # one restart, and fine again before the Alert
    ({"exits": [10]}, SAME),
])
def test_when_a_failure_began_is_read_from_the_history(incident, expected):
    tools = build_infra_tools(failing(**incident), ALERT_START)

    for name in ("service_status", "restart_count"):  # both tools give the same answer
        assert set(run(tools, name, service="api").symptoms.values()) in (expected, set()), name
    assert run(tools, "service_status", service="api").symptoms


@pytest.mark.parametrize("minutes", [3, 4, 6, 8])
def test_a_crash_loop_that_has_run_for_hours_is_never_new(minutes):
    for shift in range(0, minutes * 60, 20):  # wherever in the loop the Alert falls
        tools = build_infra_tools(failing(every(minutes, 360 + shift / 60)), ALERT_START)
        for name in ("service_status", "restart_count"):
            assert run(tools, name, service="api").symptoms.get("restarted") != "new", (shift, name)


def test_a_container_that_never_ran_properly_is_not_new():
    tools = build_infra_tools(failing(every(1, 40), down_for=55, recorded=40), ALERT_START)

    assert "new" not in run(tools, "service_status", service="api").symptoms.values()


def test_a_real_crash_loop_is_dated_to_its_first_crash():
    # recorded in the Sandbox: Redis was stopped and the worker's log shows its first crash at 20:14:44.39.
    # `up` first missed an answer 31 seconds later, and `make down` with `make up` had restarted it at 20:07
    files = {"up": "prometheus_up_worker_crash_loop.json", "process_start_time_seconds": "prometheus_process_start_worker_crash_loop.json"}
    source = PrometheusSource("http://p", {"worker": "worker"}, fetch=lambda query, at: load(files[query.partition("{")[0]]))
    tools = build_infra_tools({"prometheus": source}, datetime(2026, 12, 26, 20, 17, tzinfo=UTC), onset={"same_incident_gap_min": 5})

    reading = run(tools, "restart_count", service="worker")

    assert reading.symptoms == {"restarted": "new"}
    assert reading.began_at.isoformat(timespec="seconds") == "2026-12-26T20:14:44+00:00"


def test_a_service_can_have_its_own_onset_limits():
    slow_loop = failing(every(20, 361, 1))  # further apart than the default gap, so each crash looks like a new incident

    def onset(config):
        return run(build_infra_tools(slow_loop, ALERT_START, onset=config), "service_status", service="api").symptoms

    assert onset({}) == {"crashed": "new", "restarted": "new"}
    assert onset({"api": {"same_incident_gap_min": 30}}) == dict.fromkeys(("crashed", "restarted"), "long before the Alert")


@pytest.mark.parametrize("config", [{"wroker": {"lookback_min": 5}}, {"lookback": 5}, {"lookback_min": 0}, {"api": {"lookback_min": "1h"}}])
def test_a_mistake_in_the_onset_limits_is_an_error_not_ignored(config):
    with pytest.raises(ValueError, match="onset"):
        build_infra_tools({"prometheus": was_up()}, ALERT_START, onset=config)
