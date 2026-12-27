import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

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


def without_lone_surrogates(data: Any) -> Any:
    """JSON data that can be written as UTF-8: half of a \\ud83d-style pair parses, but no file can hold it."""
    return json.loads(json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"))


SERVICE_LABELS = ("service", "job", "app", "namespace", "host")

# Checks follow the documented webhook format: labels and annotations are string maps, times are
# RFC 3339 (date, "T", time and offset), the rest are strings. Every error names the payload field.


def _utc(value: Any, field: str) -> datetime:
    try:
        t = datetime.fromisoformat(value)
        if "T" not in value.upper() or t.tzinfo is None:
            raise ValueError
        return t.astimezone(UTC)
    except (TypeError, ValueError, OverflowError, AttributeError):
        raise ValueError(f"{field}: not an RFC 3339 time with offset: {value!r}") from None


def _str_map(value: Any, field: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{field}: not an object")  # noqa: TRY004  one error type for every bad payload
    for k, v in value.items():
        if not isinstance(v, str):
            raise ValueError(f"{field}.{k}: not a string: {v!r}")  # noqa: TRY004  same reason
    return value


def _opt_str(entry: dict, key: str, at: str) -> str | None:
    v = entry.get(key)
    if v is not None and not isinstance(v, str):
        raise ValueError(f"{at}.{key}: not a string: {v!r}")
    return v or None


def alerts_from_alertmanager(payload: Any) -> list[Alert]:
    """Alertmanager webhook payload (version 4) becomes one Alert per entry in `alerts`.

    Raises ValueError naming the bad field, e.g. `alerts[0].startsAt`.
    """
    payload = without_lone_surrogates(payload)
    entries = payload.get("alerts") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("alerts: missing, empty or not a list")
    out = []
    for i, a in enumerate(entries):
        at = f"alerts[{i}]"
        if not isinstance(a, dict):
            raise ValueError(f"{at}: not an object")  # noqa: TRY004  same reason
        labels = _str_map(a.get("labels", {}), f"{at}.labels")
        if not labels.get("alertname", "").strip():
            raise ValueError(f"{at}.labels.alertname: missing")
        annotations = a.get("annotations")
        annotations = {} if annotations is None else _str_map(annotations, f"{at}.annotations")
        status = a.get("status", "firing")
        if status not in ("firing", "resolved"):
            raise ValueError(f"{at}.status: expected firing or resolved, got {status!r}")
        severity = labels.get("severity", "unknown").lower()
        ends_at = _utc(a["endsAt"], f"{at}.endsAt") if a.get("endsAt") is not None else None
        out.append(
            Alert(
                id=str(uuid.uuid4()),
                source="alertmanager",
                fingerprint=_opt_str(a, "fingerprint", at)
                or hashlib.sha256(repr(sorted(labels.items())).encode()).hexdigest()[:16],
                title=labels["alertname"],
                status=status,
                severity=severity if severity in Severity.__args__ else "unknown",
                service=next((labels[k] for k in SERVICE_LABELS if labels.get(k)), None),
                host=labels.get("instance") or labels.get("host"),
                labels=labels,
                summary=annotations.get("summary"),
                description=annotations.get("description"),
                starts_at=_utc(a.get("startsAt"), f"{at}.startsAt"),
                # Alertmanager sends year 1 ("0001-01-01T00:00:00Z") while an alert is still firing.
                ends_at=ends_at if ends_at and ends_at.year > 1 else None,
                source_url=_opt_str(a, "generatorURL", at),
                raw=a,
            )
        )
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
