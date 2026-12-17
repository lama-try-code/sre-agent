"""Alertmanager webhook payload -> Alerts. Field names checked against the official
webhook_config docs (prometheus.io/docs/alerting/latest/configuration/), 2026-12-17."""

from datetime import UTC, datetime

import pytest

from sre_agent.alert import alerts_from_alertmanager


def am_alert(**over):
    a = {
        "status": "firing",
        "labels": {"alertname": "ApiDown", "severity": "critical", "job": "api", "instance": "node-1:8080"},
        "annotations": {"summary": "API is down", "description": "No scrape for 2m"},
        "startsAt": "2026-12-17T10:00:00+07:00",
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus:9090/graph?g0.expr=up",
        "fingerprint": "abc123",
    }
    a.update(over)
    return a


def payload(*alerts):
    return {"version": "4", "status": "firing", "receiver": "sre-agent", "alerts": list(alerts)}


def test_payload_with_several_alerts_becomes_several_alerts():
    alerts = alerts_from_alertmanager(payload(am_alert(), am_alert(fingerprint="def456")))

    assert [a.fingerprint for a in alerts] == ["abc123", "def456"]
    a = alerts[0]
    assert a.source == "alertmanager"
    assert a.title == "ApiDown"
    assert a.status == "firing"
    assert a.severity == "critical"
    assert a.service == "api"
    assert a.host == "node-1:8080"
    assert a.summary == "API is down"
    assert a.description == "No scrape for 2m"
    assert a.starts_at == datetime(2026, 12, 17, 3, 0, tzinfo=UTC)
    assert a.starts_at.tzinfo == UTC
    assert a.ends_at is None  # Alertmanager sends year 1 for "not ended yet"
    assert a.source_url == "http://prometheus:9090/graph?g0.expr=up"
    assert a.raw["fingerprint"] == "abc123"
    assert alerts[0].id != alerts[1].id


def test_resolved_alert_keeps_status_and_end_time():
    a = alerts_from_alertmanager(payload(am_alert(status="resolved", endsAt="2026-12-17T03:05:00Z")))[0]

    assert a.status == "resolved"
    assert a.ends_at == datetime(2026, 12, 17, 3, 5, tzinfo=UTC)


def test_missing_optional_fields_use_defaults():
    minimal = {"labels": {"alertname": "X", "namespace": "shop"}, "startsAt": "2026-12-17T03:00:00Z"}
    a = alerts_from_alertmanager(payload(minimal))[0]

    assert a.severity == "unknown"
    assert a.service == "shop"
    assert a.status == "firing"
    assert a.summary is None and a.ends_at is None and a.source_url is None
    assert a.fingerprint  # derived when Alertmanager gives none


def test_service_label_order_is_service_job_app_namespace_host():
    labels = {"alertname": "X", "host": "h", "namespace": "n", "app": "a", "job": "j"}
    a = alerts_from_alertmanager(payload(am_alert(labels=labels)))[0]
    assert a.service == "j"
    a = alerts_from_alertmanager(payload(am_alert(labels={**labels, "service": "s"})))[0]
    assert a.service == "s"


def test_severity_label_is_case_insensitive():
    a = alerts_from_alertmanager(payload(am_alert(labels={"alertname": "X", "severity": "Critical"})))[0]
    assert a.severity == "critical"


def test_unknown_severity_label_becomes_unknown():
    a = alerts_from_alertmanager(payload(am_alert(labels={"alertname": "X", "severity": "page"})))[0]
    assert a.severity == "unknown"


@pytest.mark.parametrize(
    ("bad", "field"),
    [
        ({"version": "4"}, "alerts"),
        ({"alerts": "nope"}, "alerts"),
        ({"alerts": []}, "alerts"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "annotations": "x"}]},
         "alerts[0].annotations"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z",
                      "endsAt": "0001-01-01T00:00:00+07:00"}]}, "alerts[0].endsAt"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "annotations": []}]},
         "alerts[0].annotations"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z",
                      "annotations": {"summary": 123}}]}, "alerts[0].annotations.summary"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "generatorURL": 5}]},
         "alerts[0].generatorURL"),
        ({"alerts": [{"labels": {"alertname": "X"}}]}, "alerts[0].startsAt"),
        ({"alerts": [{"labels": ["alertname"], "startsAt": "2026-12-17T03:00:00Z"}]}, "alerts[0].labels"),
        ({"alerts": [{"labels": {"alertname": "X", "job": None}, "startsAt": "2026-12-17T03:00:00Z"}]},
         "alerts[0].labels.job"),
        ({"alerts": [{"labels": {"alertname": "X", "service": 1}, "startsAt": "2026-12-17T03:00:00Z"}]},
         "alerts[0].labels.service"),
        ({"alerts": [{"labels": {"alertname": "X", "instance": []}, "startsAt": "2026-12-17T03:00:00Z"}]},
         "alerts[0].labels.instance"),
        ({"alerts": [{"labels": {"alertname": "X", "severity": 5}, "startsAt": "2026-12-17T03:00:00Z"}]},
         "alerts[0].labels.severity"),
        ({"alerts": [{"labels": {"alertname": " "}, "startsAt": "2026-12-17T03:00:00Z"}]},
         "alerts[0].labels.alertname"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00"}]}, "alerts[0].startsAt"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17"}]}, "alerts[0].startsAt"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "endsAt": ""}]},
         "alerts[0].endsAt"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "endsAt": 0}]},
         "alerts[0].endsAt"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "fingerprint": 7}]},
         "alerts[0].fingerprint"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "yesterday"}]}, "alerts[0].startsAt"),
        ({"alerts": [{"startsAt": "2026-12-17T03:00:00Z"}]}, "alerts[0].labels.alertname"),
        ({"alerts": [{"labels": {"alertname": "X"}, "startsAt": "2026-12-17T03:00:00Z", "status": "on"}]},
         "alerts[0].status"),
    ],
)
def test_malformed_payload_names_the_bad_field(bad, field):
    with pytest.raises(ValueError, match=field.replace("[", r"\[").replace("]", r"\]")):
        alerts_from_alertmanager(bad)
