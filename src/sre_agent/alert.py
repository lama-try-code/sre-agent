import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Severity = Literal["critical", "high", "warning", "info", "unknown"]


class Alert(BaseModel):
    """Normalized Alert (spec #6, Alert model). Parsers for Alertmanager come in T4 (#10)."""

    id: str
    source: str
    fingerprint: str
    title: str
    status: Literal["firing", "resolved"] = "firing"
    severity: Severity = "unknown"
    service: str | None = None
    host: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    summary: str | None = None
    description: str | None = None
    starts_at: datetime
    ends_at: datetime | None = None
    source_url: str | None = None
    raw: Any = None


def alert_from_text(text: str) -> Alert:
    """Free text typed by a user becomes a minimal firing Alert that starts now (UTC)."""
    title = text.strip()
    if not title:
        raise ValueError("alert text is empty")
    return Alert(
        id=str(uuid.uuid4()),
        source="text",
        fingerprint=hashlib.sha256(title.encode()).hexdigest()[:16],
        title=title,
        starts_at=datetime.now(UTC),
        raw=text,
    )
