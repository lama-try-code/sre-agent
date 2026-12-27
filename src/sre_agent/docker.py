"""Docker as a source of service states. Docker's own names stay in this file (ADR-0008)."""

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sre_agent.infra import SOURCE_TIMEOUT_S, ServiceState


def _docker_inspect(container: str) -> Any:
    # utf-8: the Windows default codepage breaks on non-ASCII output
    try:
        out = subprocess.run(
            ["docker", "inspect", container],
            capture_output=True, encoding="utf-8", check=False, timeout=SOURCE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        raise ValueError(f"docker inspect {container} timed out after {SOURCE_TIMEOUT_S}s") from e
    if out.returncode != 0:
        raise ValueError(f"docker inspect {container} failed: {out.stderr.strip()}")
    return json.loads(out.stdout)


@dataclass
class DockerSource:
    """services maps a configured service name to its container name."""

    services: dict[str, str]
    inspect: Callable[[str], Any] = _docker_inspect
    specialist: Literal["infra"] = "infra"

    def status(self, service: str) -> ServiceState:
        [container] = self.inspect(self.services[service])
        s = container["State"]
        ended = s["FinishedAt"]
        return ServiceState(
            state=_state(s), exit_code=None if s["Status"] == "running" else s["ExitCode"], oom_killed=s["OOMKilled"],
            health=s.get("Health", {}).get("Status"),  # None when the image defines no healthcheck
            restart_count=container["RestartCount"],
            ended_at=ended if datetime.fromisoformat(ended).year > 1 else None,  # Docker writes year 1 for never
            raw=container)


def _state(state: dict[str, Any]) -> str:
    status = state["Status"]
    if status != "exited":
        return status  # running, restarting, paused, created, dead
    if state["OOMKilled"]:
        return "oom_killed"
    # shortcut: any non-zero exit reads as crashed, though an app may exit non-zero on purpose; the raw
    # exit_code stays in the data so a reader can tell.
    return "crashed" if state["ExitCode"] != 0 else "stopped"
