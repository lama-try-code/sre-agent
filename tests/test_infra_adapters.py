"""Adapter contract (spec #6, seam 2): recorded Sandbox responses in, Evidence out."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sre_agent.infra import DockerSource, PrometheusSource, build_infra_tools

FIXTURES = Path(__file__).parent / "fixtures"
ALERT_START = datetime(2026, 12, 17, 18, 24, 30, tzinfo=UTC)


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def docker(fixture: str) -> DockerSource:
    return DockerSource({"api": "sre-sandbox-api-1"}, inspect=lambda container: load(fixture))


def prometheus(before: str, after: str) -> PrometheusSource:
    """Answers a query timed before the Alert with one recorded response, any later query with the other."""
    return PrometheusSource("http://prom", {"api": "api"}, fetch=lambda query, at: load(before if at < ALERT_START else after))


def run(tools, name: str, **args):
    return next(t for t in tools if t.name == name).func(**args)


def test_stopped_container_reads_as_stopped_with_up_baseline_from_before_the_alert():
    tools = build_infra_tools(
        {"docker": docker("docker_inspect_api_stopped.json"),
         "prometheus": prometheus("prometheus_up_api_before.json", "prometheus_up_api_after.json")},
        ALERT_START,
    )

    ev = run(tools, "service_status", service="api")

    assert ev.data["state"] == "stopped"
    assert ev.data["exit_code"] == 0
    assert ev.data["oom_killed"] is False
    assert ev.data["finished_at"] == "2026-12-17T18:24:20.154203022Z"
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
    source = DockerSource({"api": "c"}, inspect=lambda c: [{"RestartCount": 3, "State": {"FinishedAt": "t", **state}}])

    ev = run(build_infra_tools({"docker": source}, ALERT_START), "service_status", service="api")

    assert ev.data["state"] == expected
    assert ev.data["signal"] == (9 if expected == "oom_killed" else None)


def test_restart_count_compares_the_window_ending_now_with_the_one_before_the_alert():
    tools = build_infra_tools(
        {"prometheus": prometheus("prometheus_restarts_api_before.json", "prometheus_restarts_api_after_heal.json")},
        ALERT_START,
    )

    ev = run(tools, "restart_count", service="api")

    assert ev.data == {"restarts_15m": 2.0}
    assert ev.baseline == {"restarts_15m": 1.0}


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
