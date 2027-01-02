"""A Linux host's journal as a source of log events: Docker's own lines and the kernel's. Names of systemd, Docker and
the kernel stay in the adapters (ADR-0008); docker_desktop.py reads the same lines from another place.

Reading Docker's log this way is tested with recorded data only, not on a Linux host that runs Docker.

Docker's log on such a host has no API requests. Of a stop that ended in time and of a direct kill it keeps at most
`hasBeenManuallyStopped=true`, which Docker sets for every signal sent through it, also a HUP hours earlier, and clears
only at the next start (moby v28.4.0, daemon/kill.go killWithSignal, daemon/start.go). That proves neither kind, so no
event is made of it; the line is kept in raw for people."""

import json
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

from sre_agent.infra import SOURCE_TIMEOUT_S, LogRead
from sre_agent.masking import excerpt, mask
from sre_agent.report import LogEvent, LogEventKind

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_ENTRIES = 20_000  # per read, the newest ones; an hour of a busy Docker is far below it
_FIELD = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S*)')
_FORCED = re.compile(r"Container failed to exit within (?=\d)(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)? of signal \d+ - using the force")
_EXITED_AT = re.compile(r"\{\d+ (\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d(?:\.\d+)?) \+0000 UTC\}")


class Container(NamedTuple):
    id: str
    name: str
    created: datetime  # an earlier container of the same name had another id, so its lines are not recognised


def identify(inspect: Callable[[str], Any], container: str) -> Container:
    [found] = inspect(container)
    return Container(found["Id"], found["Name"].removeprefix("/"), datetime.fromisoformat(found["Created"]))


def fields(line: str) -> dict[str, str]:
    """The key=value pairs of a line as Docker writes it. A quoted value is one field, so text inside it cannot pose as another."""
    return {k: re.sub(r"\\(.)", r"\1", v[1:-1]) if v[:1] == '"' else v for k, v in _FIELD.findall(line)}


def docker_events(line: str, container: Container, at: datetime) -> list[LogEvent] | None:
    """What a line of Docker's own log says happened to this container; [] when it is only a clue, None when it is not about it."""
    said = fields(line)
    if said.get("container") != container.id:
        return None
    if forced := _FORCED.fullmatch(said.get("msg", "")):
        hours, minutes, seconds = (int(n or 0) for n in forced.groups())
        # Docker writes this only after it sent the stop signal and waited that long (daemon/stop.go containerStop)
        asked_at = at - timedelta(hours=hours, minutes=minutes, seconds=seconds)
        return [LogEvent(kind="stop_requested", at=asked_at, detail=excerpt(said["msg"])),
                LogEvent(kind="force_killed", at=at, detail=excerpt(said["msg"]))]
    if said.get("msg", "").startswith("ShouldRestart failed"):
        if said.get("daemonShuttingDown") != "true":
            return []
        # Docker itself is ending, and first asks every running container to stop (daemon/daemon.go Shutdown). The line
        # follows the exit, which the request came before.
        return [LogEvent(kind="stop_requested", at=min(exit_time(line, container) or at, at), detail="Docker was shutting down")]
    return None


def exit_time(line: str, container: Container) -> datetime | None:
    """When this container ended, if this is Docker's line about it. Docker writes one only for an exit it does not restart from."""
    said = fields(line)
    if said.get("container") != container.id or not (exited := _EXITED_AT.fullmatch(said.get("exitStatus", ""))):
        return None
    return datetime.fromisoformat(f"{exited[1]}T{exited[2]}+00:00")


def kernel_events(line: str, container: Container, at: datetime) -> list[LogEvent] | None:
    """The same for a line of the kernel's log.

    shortcut: only the summary line that Linux 5.0 and later write per kill (mm/oom_kill.c). After 10 kills within 5 s the
    kernel leaves it out, and a limit set on a group around the container is neither kind: [] then, and the log rules neither out."""
    if not line.startswith("oom-kill:"):
        return None
    said = dict(re.findall(r"(\w+)=([^,]*)", line))
    if container.id not in said.get("task_memcg", ""):  # /docker/<id>, or docker-<id>.scope under systemd
        return None
    kind: LogEventKind
    if said.get("constraint") == "CONSTRAINT_MEMCG" and container.id in said.get("oom_memcg", ""):
        kind = "out_of_memory"
    elif said.get("constraint") == "CONSTRAINT_NONE":
        kind = "host_out_of_memory"
    else:
        return []
    return [LogEvent(kind=kind, at=at, detail=excerpt(f"kernel killed {said.get('task')} (pid {said.get('pid')}), {said['constraint']}"))]


def not_clear(at: datetime) -> list[LogEvent]:
    """A kill by the kernel that is neither kind for certain."""
    return [LogEvent(kind="out_of_memory", at=at), LogEvent(kind="host_out_of_memory", at=at)]


def _journalctl(args: list[str]) -> tuple[int, str, str]:
    try:
        # utf-8: the locale's encoding may be another; no shell and no sudo
        out = subprocess.run(["journalctl", *args], capture_output=True, encoding="utf-8", errors="replace", check=False,
                             timeout=SOURCE_TIMEOUT_S)
    except FileNotFoundError as e:
        raise ValueError("journalctl is not installed on this host") from e
    except subprocess.TimeoutExpired as e:
        raise ValueError(f"journalctl timed out after {SOURCE_TIMEOUT_S}s") from e
    return out.returncode, out.stdout, out.stderr


@dataclass
class JournaldSource:
    """services maps a configured service name to its container name. inspect finds the container's id, as DockerSource does.

    shortcut: Docker must log at its default level or a more detailed one; at "warn" it leaves out that it used force."""

    services: dict[str, str]
    inspect: Callable[[str], Any]
    unit: str = "docker.service"
    run: Callable[[list[str]], tuple[int, str, str]] = _journalctl
    # A stop request shows only when it ended in force, so finding none does not rule it out; a direct kill never shows.
    covers: frozenset[LogEventKind] = frozenset({"force_killed", "out_of_memory", "host_out_of_memory"})
    specialist: Literal["infra"] = "infra"

    def log_events(self, service: str, start: datetime, end: datetime) -> LogRead:
        container = identify(self.inspect, self.services[service])
        # stdout: Docker's journald log driver puts the containers' own output under the same unit, as another transport
        docker = [f"--unit={self.unit}", "_TRANSPORT=stdout"]
        # not -k: that reads the current boot only
        kernel = ["_TRANSPORT=kernel"]
        docker_log, docker_intact = self._read(docker, start, end, MAX_ENTRIES)
        kernel_log, kernel_intact = self._read(kernel, start, end, MAX_ENTRIES)
        older, _ = self._read(docker, None, start, 1)
        # A journal drops its oldest entries. One of Docker's from before start proves that it reaches back that far.
        # Compared here too: journalctl 255 answers with a later entry when it has none that old.
        reaches_back = any(at <= start for at, _ in older)
        if not docker_log and not reaches_back:  # another unit name, another log: silence would look like "nothing happened"
            raise ValueError(f"the journal holds no line of {self.unit} up to {end.isoformat()}")
        since = max([container.created, start if reaches_back else docker_log[0][0],
                     *(log[0][0] for log in (docker_log, kernel_log) if len(log) >= MAX_ENTRIES)])
        events: list[LogEvent] = []
        raw = []
        unclear: list[LogEvent] = []
        for log, read in ((docker_log, docker_events), (kernel_log, kernel_events)):
            for at, line in log:
                if (found := read(line, container, at)) is not None and start <= at <= end:
                    if not found and read is kernel_events:
                        unclear += not_clear(at)
                    events += [e for e in found if start <= e.at <= end]
                    raw.append({"at": at.isoformat(), "message": mask(line)})
        return LogRead(sorted(events, key=lambda e: e.at), since if docker_intact and kernel_intact else None, raw, unclear)

    def _read(self, match: list[str], start: datetime | None, end: datetime, limit: int) -> tuple[list[tuple[datetime, str]], bool]:
        """The newest entries, oldest first, and whether every journal file could be read."""
        # systemd.time takes whole seconds after @, so a window is asked for a little too wide and cut by the caller
        between = [f"--since=@{int(start.timestamp())}", f"--until=@{int(end.timestamp()) + 1}"] if start else [f"--until=@{int(end.timestamp())}"]
        code, out, err = self.run(["--system", "--no-pager", "--output=json", "--output-fields=MESSAGE", f"--lines={limit}",
                                   *between, *match])
        # The first is only a hint, with exit code 0 (systemd, src/shared/journal-util.c)
        if "not seeing messages from" in err or "insufficient permissions" in err:
            raise PermissionError(f"not allowed to read the system journal: {excerpt(err)}")
        if code != 0 or "No journal files were found" in err:
            raise ValueError(f"journalctl failed: {excerpt(err)}")
        return list(_entries(out)), "ignoring file" not in err


def _entries(out: str) -> Iterator[tuple[datetime, str]]:
    for line in out.split("\n"):  # not splitlines(): a message may hold other line separators
        if not line.strip() or line.startswith("-- "):  # "-- No entries --"
            continue
        entry = json.loads(line)
        text = entry.get("MESSAGE")  # null or a list of bytes when it is not text; still an entry, so it counts for the limit
        yield EPOCH + timedelta(microseconds=int(entry["__REALTIME_TIMESTAMP"])), text if isinstance(text, str) else ""
