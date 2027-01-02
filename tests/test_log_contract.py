"""The contracts that log adapters, the core and the scoring share (issue #32)."""

from datetime import UTC, datetime, timedelta

import pytest
from fake_logs import FakeLogSource
from pydantic import ValidationError

from sre_agent.infra import HistorySource, LogSource, StateSource
from sre_agent.report import (
    HOST_EVENTS,
    Confirmed,
    LogEvent,
    OpenBranch,
    RuledOut,
    TriageReport,
    WithoutRootCause,
)

AT = datetime(2026, 12, 28, 9, 23, 11, tzinfo=UTC)


def test_a_log_source_is_told_apart_from_the_other_kinds_of_source():
    source = FakeLogSource({"worker": []})

    assert isinstance(source, LogSource)
    assert not isinstance(source, StateSource | HistorySource)


def test_a_read_holds_only_the_events_of_that_service_and_time_and_says_how_far_back_it_is_complete():
    source = FakeLogSource({"worker": [LogEvent(kind="stop_requested", at=AT - timedelta(hours=9)), LogEvent(kind="force_killed", at=AT)], "api": []})

    read = source.log_events("worker", AT - timedelta(hours=1), AT)

    assert [e.kind for e in read.events] == ["force_killed"]
    assert read.complete_since == AT - timedelta(hours=1)
    assert source.log_events("api", AT - timedelta(hours=1), AT).events == []


def test_an_application_log_does_not_cover_what_the_host_did():
    assert "app_error" not in HOST_EVENTS
    with pytest.raises(ValidationError):
        LogEvent(kind="SIGKILL", at=AT)  # a provider's word, not a neutral one


def without_root_cause():
    return WithoutRootCause(
        confirmed=[Confirmed(service="worker", what="exited", at=AT, evidence_id="E2")],
        ruled_out=[RuledOut(service="worker", what="out_of_memory", evidence_id="E2")],
        unknown=[OpenBranch(service="worker", what="stop_requested", why="not connected", next_check="Read the host log of worker")])


def test_a_report_without_a_root_cause_shows_its_three_parts():
    report = TriageReport(alert_titles=["orders"], verdict="inconclusive", stop_reason="supervisor_done", without_root_cause=without_root_cause())

    md = report.to_markdown()

    confirmed, ruled_out, unknown = (md.index(f"## {title}\n") for title in ("Confirmed", "Ruled out", "Unknown"))
    assert confirmed < ruled_out < unknown
    assert "- worker: exited at 2026-12-28T09:23:11+00:00 (E2)" in md
    assert "- worker: out of memory (E2)" in md
    assert "- worker: stop requested, not connected. Next: Read the host log of worker" in md
    assert TriageReport.model_validate_json(report.model_dump_json()) == report


def test_a_report_names_a_root_cause_or_the_three_parts_never_both():
    with pytest.raises(ValidationError, match="Root Cause"):
        TriageReport(alert_titles=["orders"], verdict="supported", root_cause="worker stopped", stop_reason="gate_passed", without_root_cause=without_root_cause())
