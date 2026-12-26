"""Adapter contract (spec #6, seam 2): recorded Sandbox responses in, Evidence out."""

import http.client
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sre_agent.infra import DockerSource, PrometheusSource, build_infra_tools

FIXTURES = Path(__file__).parent / "fixtures"
ALERT_START = datetime(2026, 12, 26, 11, 42, 3, tzinfo=UTC)
# Expected PromQL -> recorded (before the Alert, after it) responses
UP = {'up{job="api"}': ("prometheus_up_api_before.json", "prometheus_up_api_after.json")}
RESTARTS = {'changes(process_start_time_seconds{job="api"}[15m])': ("prometheus_restarts_api_before.json", "prometheus_restarts_api_after_heal.json")}


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def docker(fixture: str) -> DockerSource:
    return DockerSource({"api": "sre-sandbox-api-1"}, inspect=lambda container: load(fixture))


def prometheus(recorded: dict[str, tuple[str, str]]) -> PrometheusSource:
    """Answers only the exact recorded queries; a baseline must be read five minutes before the Alert. Nothing was
    recorded an hour before it."""

    def fetch(query: str, at: datetime):
        assert query in recorded, query
        before, after = recorded[query]
        if at == ALERT_START - timedelta(hours=1):
            return load("prometheus_empty.json")
        if at < ALERT_START:
            assert at == ALERT_START - timedelta(minutes=5)
            payload = load(before)
            assert payload["data"]["result"][0]["value"][0] == at.timestamp()  # recorded at that very instant
            return payload
        return load(after)

    return PrometheusSource("http://prom", {"api": "api"}, fetch=fetch)


def was_up(value: str | None = "1") -> PrometheusSource:
    """`up` had this value before the Alert, whenever that was, and nothing restarted; None is a job with no history."""

    def fetch(query, at):
        result = [] if value is None else [{"metric": {"instance": "api:8000"}, "value": [0, "0" if query.startswith("changes(") else value]}]
        return {"status": "success", "data": {"resultType": "vector", "result": result}}

    return PrometheusSource("http://prom", {"api": "api"}, fetch=fetch)


def run(tools, name: str, **args):
    return next(t for t in tools if t.name == name).func(**args)


def test_stopped_container_reads_as_stopped_with_up_baseline_from_before_the_alert():
    tools = build_infra_tools(
        {"docker": docker("docker_inspect_api_stopped.json"),
         "prometheus": prometheus(UP)},
        ALERT_START,
    )

    ev = run(tools, "service_status", service="api")

    assert ev.data["state"] == "stopped"
    assert ev.data["exit_code"] == 0
    assert ev.data["oom_killed"] is False
    assert ev.data["finished_at"] == "2026-12-26T11:41:44.737506323Z"
    assert ev.data["health"] == "unhealthy"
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
        ({"Status": "exited", "ExitCode": 1, "OOMKilled": False}, "crashed"),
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
        {"prometheus": prometheus(RESTARTS)},
        ALERT_START,
    )

    ev = run(tools, "restart_count", service="api")

    assert ev.data == {"restarts_15m": 1.0}
    assert ev.baseline == {"restarts_15m": 0.0}


def test_a_metric_with_no_series_is_none_not_zero():
    tools = build_infra_tools({"prometheus": PrometheusSource("http://p", {"api": "api"}, fetch=lambda q, at: load("prometheus_empty.json"))}, ALERT_START)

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

    assert ev.data["state"] == "stopped"
    assert ev.baseline == {"error": "baseline unavailable: connection refused"}


def test_a_query_matching_several_instances_is_rejected():
    payload = load("prometheus_up_api_before.json")
    payload["data"]["result"] *= 2
    source = PrometheusSource("http://p", {"api": "api"}, fetch=lambda q, at: payload)

    with pytest.raises(ValueError, match="ambiguous"):
        source.value("up", ALERT_START)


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
        PrometheusSource("http://p", {"api": "api"}).value("up", ALERT_START)


def test_restart_count_rejects_a_baseline_from_another_instance():
    def fetch(query, at):
        payload = load("prometheus_restarts_api_before.json")
        if at < ALERT_START:
            payload["data"]["result"][0]["metric"]["instance"] = "api-2:8000"
        return payload

    tools = build_infra_tools({"prometheus": PrometheusSource("http://p", {"api": "api"}, fetch=fetch)}, ALERT_START)

    with pytest.raises(ValueError, match="different instances"):
        run(tools, "restart_count", service="api")


def test_a_restart_just_before_the_alert_is_seen_by_a_late_triage():
    restart = ALERT_START - timedelta(minutes=1)

    def fetch(query, at):
        value = str(int(at - timedelta(minutes=15) < restart <= at))
        return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {"instance": "i"}, "value": [0, value]}]}}

    tools = build_infra_tools({"prometheus": PrometheusSource("http://p", {"api": "api"}, fetch=fetch)}, ALERT_START)  # long ago

    assert run(tools, "restart_count", service="api").symptoms == {"restarted": "new"}


def test_a_prometheus_reply_that_is_not_an_object_is_an_adapter_error():
    with pytest.raises(ValueError, match="Prometheus"):
        PrometheusSource("http://p", {"api": "api"}, fetch=lambda q, at: None).value("up", ALERT_START)


def crash_loop(every: int, since: int, alert_start: datetime):
    """api exits every so many minutes, since that long before the Alert, and is back up 20 seconds later each time."""
    first = ALERT_START - timedelta(minutes=since)
    exits = [e for i in range(since // every + 1) if (e := first + i * timedelta(minutes=every)) <= alert_start]

    def fetch(query, at):
        if query.startswith("changes("):
            value = sum(at - timedelta(minutes=15) < e + timedelta(seconds=20) <= at for e in exits)
        else:
            value = not any(e <= at < e + timedelta(seconds=20) for e in exits)
        return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {"instance": "i"}, "value": [0, str(int(value))]}]}}

    [container] = load("docker_inspect_api_running.json")
    container["RestartCount"] = len(exits)
    container["State"]["FinishedAt"] = exits[-1].isoformat()
    return {"docker": DockerSource({"api": "api"}, inspect=lambda _: [container]), "prometheus": PrometheusSource("http://p", {"api": "api"}, fetch=fetch)}


@pytest.mark.parametrize("every", [3, 4, 6, 8])
def test_a_crash_loop_that_has_run_for_hours_is_never_new(every):
    for minute in range(60):  # wherever in the loop the Alert falls
        alert_start = ALERT_START + timedelta(minutes=minute)
        sources = crash_loop(every, 360 + minute, alert_start)
        tools = build_infra_tools(sources, alert_start)
        for name in ("service_status", "restart_count"):
            assert run(tools, name, service="api").symptoms.get("restarted") != "new", (minute, name)


def test_a_crash_loop_that_began_shortly_before_the_alert_is_new():
    # an alert rule on restarts waits a while, so the loop is older than the baseline
    tools = build_infra_tools(crash_loop(4, 20, ALERT_START), ALERT_START)

    assert run(tools, "service_status", service="api").symptoms == {"restarted": "new"}
