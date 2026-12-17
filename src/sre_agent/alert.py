import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

Severity = Literal["critical", "high", "warning", "info", "unknown"]


class Alert(BaseModel):
    """Normalized Alert (spec #6, Alert model)."""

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


# Alert field -> where it came from in an Alertmanager entry, for error messages.
PAYLOAD_FIELD = {
    "title": "labels.alertname",
    "service": "labels",
    "host": "labels",
    "summary": "annotations.summary",
    "description": "annotations.description",
    "source_url": "generatorURL",
}
SERVICE_LABELS = ("service", "job", "app", "namespace", "host")


def _utc(value: Any, field: str) -> datetime:
    try:
        t = datetime.fromisoformat(value)
        return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field}: not an RFC 3339 time: {value!r}") from None


def alerts_from_alertmanager(payload: Any) -> list[Alert]:
    """Alertmanager webhook payload (version 4) becomes one Alert per entry in `alerts`.

    Raises ValueError naming the bad field, e.g. `alerts[0].startsAt`.
    """
    entries = payload.get("alerts") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("alerts: missing, empty or not a list")
    out = []
    for i, a in enumerate(entries):
        at = f"alerts[{i}]"
        if not isinstance(a, dict):
            raise ValueError(f"{at}: not an object")  # noqa: TRY004  one error type for every bad payload
        labels = a.get("labels")
        if not isinstance(labels, dict) or not labels.get("alertname"):
            raise ValueError(f"{at}.labels.alertname: missing")
        annotations = a.get("annotations")
        if annotations is None:
            annotations = {}
        if not isinstance(annotations, dict):
            raise ValueError(f"{at}.annotations: not an object")  # noqa: TRY004  same reason as above
        status = a.get("status", "firing")
        if status not in ("firing", "resolved"):
            raise ValueError(f"{at}.status: expected firing or resolved, got {status!r}")
        severity = str(labels.get("severity", "unknown")).lower()
        ends_at = _utc(a["endsAt"], f"{at}.endsAt") if a.get("endsAt") else None
        try:
            alert = Alert(
                id=str(uuid.uuid4()),
                source="alertmanager",
                fingerprint=a.get("fingerprint")
                or hashlib.sha256(repr(sorted(labels.items())).encode()).hexdigest()[:16],
                title=labels["alertname"],
                status=status,
                severity=severity if severity in Severity.__args__ else "unknown",
                service=next((labels[k] for k in SERVICE_LABELS if labels.get(k)), None),
                host=labels.get("instance") or labels.get("host"),
                labels={k: str(v) for k, v in labels.items()},
                summary=annotations.get("summary"),
                description=annotations.get("description"),
                starts_at=_utc(a.get("startsAt"), f"{at}.startsAt"),
                # Alertmanager sends year 1 ("0001-01-01T00:00:00Z") while an alert is still firing.
                ends_at=ends_at if ends_at and ends_at.year > 1 else None,
                source_url=a.get("generatorURL") or None,
                raw=a,
            )
        except ValidationError as e:  # e.g. a non-string summary; name the payload field, not ours
            field = str(e.errors()[0]["loc"][0])
            raise ValueError(f"{at}.{PAYLOAD_FIELD.get(field, field)}: {e.errors()[0]['msg']}") from None
        out.append(alert)
    return out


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
