import json

from sre_agent import cli


def test_alert_file_sends_every_alert_to_triage(tmp_path, monkeypatch):
    seen = {}
    real_triage = cli.triage

    def spy(alerts, *args, **kwargs):
        seen["alerts"] = alerts
        return real_triage(alerts, *args, **{**kwargs, "adapters": {}})  # no adapters: stops before any model call

    first = {"labels": {"alertname": "ApiDown"}, "startsAt": "2026-12-17T03:00:00Z"}
    (tmp_path / "am.json").write_text(json.dumps({"alerts": [first, {**first, "fingerprint": "f2"}]}))
    monkeypatch.setattr(cli, "triage", spy)

    cli.main(["triage", "--alert", str(tmp_path / "am.json"), "--out", str(tmp_path / "out")])

    assert [a.fingerprint for a in seen["alerts"]][1] == "f2"
    assert len(seen["alerts"]) == 2
    assert (tmp_path / "out" / "report.md").exists()
