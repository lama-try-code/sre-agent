from datetime import UTC

import pytest

from sre_agent.alert import alert_from_text


def test_free_text_becomes_a_minimal_firing_alert_in_utc():
    alert = alert_from_text("  api down  ")

    assert alert.title == "api down"
    assert alert.source == "text"
    assert alert.status == "firing"
    assert alert.severity == "unknown"
    assert alert.starts_at.tzinfo == UTC
    assert alert.raw == "  api down  "


def test_empty_text_is_rejected():
    with pytest.raises(ValueError, match="empty"):
        alert_from_text("   ")
