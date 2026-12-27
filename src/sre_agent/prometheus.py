"""Prometheus as a source of service history. PromQL and metric names stay in this file (ADR-0008)."""

import http.client
import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sre_agent.infra import SOURCE_TIMEOUT_S
from sre_agent.onset import History


def _prometheus_fetch(base_url: str) -> Callable[[str, datetime], Any]:
    def fetch(query: str, at: datetime) -> Any:
        url = f"{base_url}/api/v1/query?" + urllib.parse.urlencode({"query": query, "time": at.timestamp()})
        try:
            with urllib.request.urlopen(url, timeout=SOURCE_TIMEOUT_S) as resp:
                return json.load(resp)
        except http.client.HTTPException as e:  # e.g. a truncated body; not an OSError
            raise ValueError(f"Prometheus response could not be read: {e!r}") from e

    return fetch


@dataclass
class PrometheusSource:
    """services maps a configured service name to its Prometheus job label."""

    base_url: str
    services: dict[str, str]
    fetch: Callable[[str, datetime], Any] | None = None
    specialist: Literal["infra"] = "infra"

    def history(self, service: str, start: datetime, end: datetime) -> tuple[History, dict[str, Any]]:
        up, raw_up = self._samples("up", service, start, end)
        seen, raw_starts = self._samples("process_start_time_seconds", service, start, end)
        starts: list[datetime] = []
        for _, value in seen:
            started = datetime.fromtimestamp(value, UTC)
            # the same process can report its start a few milliseconds apart
            if not starts or abs(started - starts[-1]) > timedelta(seconds=1):
                starts.append(started)
        return History([(at, value == 1) for at, value in up], starts), {"up": raw_up, "process_start": raw_starts}

    def _samples(self, metric: str, service: str, start: datetime, end: datetime) -> tuple[list[tuple[datetime, float]], Any]:
        """The recorded samples with their own times; none when no series matches (a missing target is not a zero)."""
        query = f'{metric}{{job="{self.services[service]}"}}[{int((end - start).total_seconds())}s]'
        payload = (self.fetch or _prometheus_fetch(self.base_url))(query, end)
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ValueError(f"Prometheus query failed: {payload}")
        result = payload["data"]["result"]
        # shortcut: one instance per job; aggregate over instances when a multi-replica service is needed.
        if len(result) > 1:
            raise ValueError(f"Prometheus query is ambiguous: different instances match {query}: "
                             f"{sorted(str(r['metric'].get('instance')) for r in result)}")
        return [(datetime.fromtimestamp(float(t), UTC), float(v)) for t, v in (result[0]["values"] if result else [])], payload
