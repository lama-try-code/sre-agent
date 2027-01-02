"""The three log adapters (issue #32): real host logs of each way a container ends in, the same neutral events out."""

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sre_agent import docker_desktop, journald, loki
from sre_agent.docker_desktop import DockerDesktopSource
from sre_agent.infra import LogSource
from sre_agent.journald import JournaldSource
from sre_agent.loki import LokiSource
from sre_agent.report import HOST_EVENTS
from sre_agent.tree import LogAnswer, why_ended

HOST_LOGS = Path(__file__).parent / "fixtures" / "host_logs"
RECORDINGS = ("stopped", "stop_timed_out", "killed_directly", "out_of_memory", "out_of_memory_restarted")
WORKER = "sre-sandbox-worker-1"
OTHER_ID = "f" * 64
CREATED = datetime(2026, 12, 20, tzinfo=UTC)
START, END = datetime(2026, 12, 28, 9, 0, tzinfo=UTC), datetime(2026, 12, 28, 9, 30, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def recording(name: str) -> dict:
    return json.loads((HOST_LOGS / f"{name}.json").read_text(encoding="utf-8"))


def inspect_as(container: dict, created: datetime = CREATED):
    return lambda name: [{"Id": container["id"], "Name": "/" + container["name"], "Created": created.isoformat()}]


def at(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-28T{clock}+00:00")


def kinds(read) -> list[str]:
    return [e.kind for e in read.events]


# Docker Desktop


def vm_line(when: datetime, message: str, component: str = "apiproxy") -> str:
    return f'time="{when.isoformat()}" level=info msg={json.dumps(message)} component={component}'


def request(when: datetime, path: str) -> str:
    return vm_line(when, f">> {path}")


def dockerd_line(when: datetime, message: str, container_id: str, more: str = "") -> str:
    return f'time="{when.isoformat()}" level=info msg={json.dumps(message)} container={container_id}{more}'


def desktop(tmp_path: Path, container: dict, *files: list[str], created: datetime = CREATED) -> DockerDesktopSource:
    """files are init.log, init.log.0 and so on. The log is still written: it ends with the inspect request."""
    log = tmp_path / "init.log"
    for i, lines in enumerate(files):
        if i == 0:
            lines = [*lines, request(END, f"GET /v1.51/containers/{container['name']}/json")]
        (log if i == 0 else tmp_path / f"init.log.{i - 1}").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return DockerDesktopSource(log, {"worker": container["name"]}, inspect=inspect_as(container, created))


CONTAINER = recording("stop_timed_out")["container"]
EARLIER = request(START - MINUTE, "GET /_ping")


# the journal of a Linux host


def entry(when: datetime, message) -> str:
    return json.dumps({"__REALTIME_TIMESTAMP": str((when - journald.EPOCH) // timedelta(microseconds=1)), "MESSAGE": message})


def journal(container: dict, docker: list[str] = (), kernel: list[str] = (), created: datetime = CREATED, err: str = "", code: int = 0,
            calls: list | None = None) -> JournaldSource:
    """Answers as journalctl does: the newest --lines entries of the match, up to --until."""

    def run(args: list[str]) -> tuple[int, str, str]:
        if calls is not None:
            calls.append(args)
        options = dict(a.lstrip("-").split("=", 1) for a in args if "=" in a)
        since, until = (int(options.get(o, d).lstrip("@")) * 1_000_000 for o, d in (("since", "0"), ("until", "")))
        lines = kernel if "_TRANSPORT=kernel" in args else docker
        shown = [e for e in lines if since <= int(json.loads(e)["__REALTIME_TIMESTAMP"]) <= until]
        return code, "\n".join(shown[-int(options["lines"]):]) + "\n", err

    return JournaldSource({"worker": container["name"]}, inspect=inspect_as(container, created), run=run)


OLD_DOCKER_LINE = entry(START - MINUTE, 'time="2026-12-28T08:59:00Z" level=info msg="Daemon has completed initialization"')


def journal_of(recorded: dict) -> JournaldSource:
    """The same incident on a Linux host: Docker's lines without the requests, and the kernel's."""
    docker, kernel = [OLD_DOCKER_LINE], [json.dumps(e) for e in recorded["kernel_journal"]]
    for line in recorded["docker_desktop_log"]:
        said = journald.fields(line)
        if said["component"] == "dockerd":
            docker.append(entry(datetime.fromisoformat(said["time"]), said["msg"]))
        elif said["component"] == "kmsg" and not recorded["kernel_journal"]:
            kernel.append(entry(datetime.fromisoformat(said["time"]), said["msg"]))
    return journal(recorded["container"], docker, kernel)


# Every adapter


def test_the_adapters_are_log_sources(tmp_path):
    for source in (desktop(tmp_path, CONTAINER, []), journal(CONTAINER), LokiSource("http://loki", {"worker": "worker"})):
        assert isinstance(source, LogSource)
        assert source.specialist == "infra"
        with pytest.raises(KeyError):
            source.log_events("postgres", START, END)


@pytest.mark.parametrize(("name", "expected"), [
    ("stopped", ["stop_requested"]),
    ("stop_timed_out", ["stop_requested", "force_killed"]),
    ("killed_directly", ["kill_requested"]),
    ("out_of_memory", ["out_of_memory"]),
    ("out_of_memory_restarted", ["out_of_memory"]),
])
def test_a_recorded_incident_gives_the_same_events_through_both_host_logs(tmp_path, name, expected):
    recorded = recording(name)

    windows = desktop(tmp_path, recorded["container"], [EARLIER, *recorded["docker_desktop_log"]]).log_events("worker", START, END)
    linux_source = journal_of(recorded)
    linux = linux_source.log_events("worker", START, END)

    assert kinds(windows) == expected
    assert windows.complete_since <= START and linux.complete_since <= START
    # what the journal does not show, it does not claim to cover
    assert set(kinds(linux)) <= set(expected)
    assert not (set(expected) - set(kinds(linux))) & linux_source.covers
    if name in ("stop_timed_out", "out_of_memory", "out_of_memory_restarted"):
        assert kinds(linux) == expected
        for one, other in zip(windows.events, linux.events, strict=True):
            assert abs(one.at - other.at) < timedelta(seconds=1)
    else:
        assert linux.events == []


def test_the_events_say_when_and_what_in_a_short_line(tmp_path):
    [stop, force] = desktop(tmp_path, CONTAINER, recording("stop_timed_out")["docker_desktop_log"]).log_events("worker", START, END).events

    assert (stop.at, force.at) == (at("09:23:01.442868"), at("09:23:11.274665"))
    assert stop.detail == f"POST /v1.51/containers/{WORKER}/stop"
    assert force.detail == "Container failed to exit within 10s of signal 15 - using the force"


OOM = "oom-kill:constraint={0},nodemask=(null),cpuset={1},mems_allowed=0,{2}task_memcg={3},task=python,pid=7,uid=0"


@pytest.mark.parametrize(("line", "expected"), [
    (OOM.format("CONSTRAINT_MEMCG", "x", f"oom_memcg=/docker/{CONTAINER['id']},", f"/docker/{CONTAINER['id']}"), ["out_of_memory"]),
    (OOM.format("CONSTRAINT_MEMCG", "x", f"oom_memcg=/system.slice/docker-{CONTAINER['id']}.scope,",
                f"/system.slice/docker-{CONTAINER['id']}.scope"), ["out_of_memory"]),
    (OOM.format("CONSTRAINT_NONE", "x", "global_oom,", f"/docker/{CONTAINER['id']}"), ["host_out_of_memory"]),
    # another container was killed; ours is named only as the one that asked for memory
    (OOM.format("CONSTRAINT_NONE", CONTAINER["id"], "global_oom,", f"/docker/{OTHER_ID}"), []),
    (OOM.format("CONSTRAINT_MEMCG", "x", f"oom_memcg=/docker/{OTHER_ID},", f"/docker/{OTHER_ID}"), []),
    # the limit of a group around the container is neither its own nor the host's
    (OOM.format("CONSTRAINT_MEMCG", "x", "oom_memcg=/team,", f"/team/{CONTAINER['id']}"), []),
])
def test_the_kernels_line_says_whose_memory_ran_out(tmp_path, line, expected):
    windows = desktop(tmp_path, CONTAINER, [vm_line(at("09:10:00"), line, "kmsg")])
    linux = journal(CONTAINER, [OLD_DOCKER_LINE], [entry(at("09:10:00"), line)])

    assert kinds(windows.log_events("worker", START, END)) == expected
    assert kinds(linux.log_events("worker", START, END)) == expected


def test_a_kill_for_the_limit_of_a_group_around_the_container_leaves_only_out_of_memory_open(tmp_path):
    line = OOM.format("CONSTRAINT_MEMCG", "x", "oom_memcg=/team,", f"/team/{CONTAINER['id']}")

    for source in (desktop(tmp_path, CONTAINER, [EARLIER, vm_line(at("09:10:00"), line, "kmsg")]),
                   journal(CONTAINER, [OLD_DOCKER_LINE], [entry(at("09:10:00"), line)])):
        read = source.log_events("worker", START, END)
        assert ({(e.kind, e.at) for e in read.unclear}, len(read.raw)) == ({(k, at("09:10:00")) for k in ("out_of_memory", "host_out_of_memory")}, 1)
        assert read.complete_since < at("09:10:00")  # it says nothing about a stop or a kill


def test_docker_shutting_down_is_a_stop_request_without_an_api_call(tmp_path):
    line = dockerd_line(at("09:10:01"), "ShouldRestart failed, container will not be restarted", CONTAINER["id"],
                        ' daemonShuttingDown=true exitStatus="{0 2026-12-28 09:10:00.5 +0000 UTC}" hasBeenManuallyStopped=false')

    for source in (desktop(tmp_path, CONTAINER, [vm_line(at("09:10:01"), line, "dockerd")]),
                   journal(CONTAINER, [OLD_DOCKER_LINE, entry(at("09:10:01"), line)])):
        [event] = source.log_events("worker", START, END).events
        assert (event.kind, event.at) == ("stop_requested", at("09:10:00.5"))


def test_text_inside_a_field_does_not_pose_as_an_event(tmp_path):
    forged = f'health check said: msg="Container failed to exit within 10s of signal 15 - using the force" container={CONTAINER["id"]}'
    line = dockerd_line(at("09:10:00"), forged, OTHER_ID)

    for source in (desktop(tmp_path, CONTAINER, [vm_line(at("09:10:00"), line, "dockerd")]),
                   journal(CONTAINER, [OLD_DOCKER_LINE, entry(at("09:10:00"), line)])):
        read = source.log_events("worker", START, END)
        assert read.events == [] and read.raw == []


# Docker Desktop's log


@pytest.mark.parametrize(("path", "expected"), [
    (f"{CONTAINER['id']}/stop", ["stop_requested"]),
    (f"{CONTAINER['id'][:12]}/stop?t=1", ["stop_requested"]),
    (f"{WORKER}/restart", ["stop_requested"]),
    (f"{WORKER}/stop?signal=SIGKILL", ["kill_requested"]),
    (f"{WORKER}/kill?signal=KILL", ["kill_requested"]),
    (f"{WORKER}/kill?signal=9", ["kill_requested"]),
    (f"{WORKER}/kill?signal=SIGTERM", ["stop_requested"]),
    (f"{WORKER}/kill?signal=15", ["stop_requested"]),
    (f"{WORKER}/kill?signal=INT", ["stop_requested"]),
    (f"{WORKER}/kill?signal=HUP", []),
    (f"{WORKER}/start", []),
    (f"{WORKER}0/stop", []),  # similarly named containers
    (f"{WORKER.removesuffix('-1')}/stop", []),
    (f"{CONTAINER['id'][:12]}_{WORKER}/stop", []),  # the name Compose gives while it replaces one
    (f"{OTHER_ID}/kill", []),
    (f"{CONTAINER['id'][:2]}/kill", []),  # could as well be another container's name
])
def test_a_request_counts_only_for_the_container_it_names_and_the_signal_it_sends(tmp_path, path, expected):
    source = desktop(tmp_path, CONTAINER, [request(at("09:10:00"), f"POST /v1.51/containers/{path}")])

    assert kinds(source.log_events("worker", START, END)) == expected


def test_a_very_short_id_leaves_open_whether_this_container_was_meant(tmp_path):
    lines = [EARLIER, request(at("09:10:00"), f"POST /v1.51/containers/{CONTAINER['id'][:3]}/stop")]

    read = desktop(tmp_path, CONTAINER, lines).log_events("worker", START, END)

    assert (read.events, read.complete_since) == ([], None)  # so nothing is ruled out


EXIT = "ShouldRestart failed, container will not be restarted"


def exited(written: datetime, ended: datetime) -> str:
    status = f' daemonShuttingDown=false exitStatus="{{0 {ended:%Y-%m-%d %H:%M:%S.%f} +0000 UTC}}" hasBeenManuallyStopped=true'
    return vm_line(written, dockerd_line(written, EXIT, CONTAINER["id"], status), "dockerd")


@pytest.mark.parametrize(("before", "after"), [("09:34:59.401", None), (None, "09:34:57.9")])
def test_the_order_of_the_lines_counts_when_the_clock_steps_back(tmp_path, before, after):
    # seen in the Sandbox: the clock of Docker Desktop's VM steps back a second or two about twice a minute, here between a
    # stop request and the exit it caused, which then seemed to come first
    ended = at("09:34:58.378")
    stop = f"POST /v1.51/containers/{WORKER}/stop"
    lines = [EARLIER, *([request(at(before), stop)] if before else []), exited(at("09:34:58.398"), ended),
             *([request(at(after), stop)] if after else [])]

    [event] = desktop(tmp_path, CONTAINER, lines).log_events("worker", START, END + 10 * MINUTE).events

    assert (event.at <= ended) == bool(before)


def test_a_stop_request_dated_after_the_window_by_the_clock_is_still_found(tmp_path):
    ended = at("09:34:58.378")  # the state tool asks up to one second after the exit
    lines = [EARLIER, request(at("09:35:01.4"), f"POST /v1.51/containers/{WORKER}/stop"), exited(at("09:34:58.398"), ended),
             request(at("09:35:20"), f"POST /v1.51/containers/{WORKER}/stop")]

    read = desktop(tmp_path, CONTAINER, lines).log_events("worker", START, ended + timedelta(seconds=1))

    assert [(e.kind, e.at) for e in read.events] == [("stop_requested", ended)]
    assert len(read.raw) == 2  # the last one is outside


def test_a_signal_that_may_have_ended_it_rules_nothing_out(tmp_path):
    lines = [EARLIER, request(at("09:10:00"), f"POST /v1.51/containers/{WORKER}/kill?signal=ABRT")]

    read = desktop(tmp_path, CONTAINER, lines).log_events("worker", START, END)

    assert (read.events, read.complete_since) == ([], None)


def test_requests_to_an_earlier_container_of_the_same_name_are_not_this_ones(tmp_path):
    lines = [EARLIER, request(at("09:10:00"), f"POST /v1.51/containers/{WORKER}/kill")]

    assert desktop(tmp_path, CONTAINER, lines, created=at("09:12:00")).log_events("worker", START, END).events == []


def test_other_containers_of_the_machine_do_not_leak_in(tmp_path):
    recorded = recording("stop_timed_out")
    others = [line.replace(CONTAINER["id"], OTHER_ID).replace(WORKER, f"{WORKER}-other") for line in recorded["docker_desktop_log"]]
    others += recording("out_of_memory")["docker_desktop_log"]  # an earlier container of the same name has another id

    read = desktop(tmp_path, CONTAINER, [EARLIER, *others]).log_events("worker", START, END)

    assert read.events == [] and read.raw == []


def test_events_outside_the_time_asked_for_are_left_out(tmp_path):
    lines = [request(at(clock), f"POST /containers/{WORKER}/stop") for clock in ("08:59:59", "09:10:00", "09:29:59")]

    read = desktop(tmp_path, CONTAINER, lines).log_events("worker", START, at("09:29:30"))

    assert [e.at for e in read.events] == [at("09:10:00")]
    assert len(read.raw) == 1


def test_older_files_are_read_as_far_as_needed(tmp_path):
    files = [[request(at("09:20:00"), f"POST /containers/{WORKER}/kill")], [request(at("09:05:00"), f"POST /containers/{WORKER}/stop")],
             [EARLIER], ["not reached"]]

    read = desktop(tmp_path, CONTAINER, *files).log_events("worker", START, END)

    assert kinds(read) == ["stop_requested", "kill_requested"]
    assert read.complete_since == START - MINUTE


def test_a_log_that_begins_later_says_so(tmp_path):
    files = [[request(at("09:20:00"), "GET /_ping")], [request(at("09:05:00"), "GET /_ping")]]

    assert desktop(tmp_path, CONTAINER, *files).log_events("worker", START, END).complete_since == at("09:05:00")


@pytest.mark.parametrize("restart", [
    ["-" * 80 + ">8", request(at("09:15:00"), "GET /_ping")],
    [vm_line(at("09:15:00"), 'time="2026-12-28T09:15:00Z" level=info msg="Starting up"', "dockerd")],
])
def test_the_log_is_complete_only_from_the_last_start_of_docker(tmp_path, restart):
    stop = request(at("09:05:00"), f"POST /containers/{WORKER}/stop")
    same_file = desktop(tmp_path, CONTAINER, [EARLIER, stop, *restart]).log_events("worker", START, END)
    older_file = desktop(tmp_path, CONTAINER, [request(at("09:20:00"), "GET /_ping")], [stop, *restart], [EARLIER]).log_events("worker", START, END)

    for read in (same_file, older_file):
        assert kinds(read) == ["stop_requested"]  # what it does show still counts
        assert read.complete_since == at("09:15:00")


def test_a_start_of_docker_at_the_very_end_of_an_older_file_does_not_hide_the_newer_one(tmp_path):
    files = [[request(at("09:20:00"), "GET /_ping")], [EARLIER, "-" * 80 + ">8"]]

    assert desktop(tmp_path, CONTAINER, *files).log_events("worker", START, END).complete_since == at("09:20:00")


def test_nothing_is_complete_before_the_container_was_created(tmp_path):
    created = at("09:12:00")

    assert desktop(tmp_path, CONTAINER, [EARLIER], created=created).log_events("worker", START, END).complete_since == created
    assert journal(CONTAINER, [OLD_DOCKER_LINE], created=created).log_events("worker", START, END).complete_since == created


def test_a_log_that_is_no_longer_written_proves_nothing_missing(tmp_path):
    source = desktop(tmp_path, CONTAINER, [EARLIER])

    assert source.log_events("worker", START, END + 5 * MINUTE).complete_since is None


def test_a_log_that_cannot_be_read_is_an_error(tmp_path, monkeypatch):
    source = desktop(tmp_path, CONTAINER, [EARLIER])
    monkeypatch.setattr(docker_desktop, "SOURCE_TIMEOUT_S", -1)
    with pytest.raises(ValueError, match="timed out"):
        source.log_events("worker", START, END)
    monkeypatch.undo()
    monkeypatch.setattr(docker_desktop, "MAX_FILE_BYTES", 10)
    with pytest.raises(ValueError, match="larger"):
        source.log_events("worker", START, END)
    monkeypatch.undo()
    source.log.write_text("another format\n", encoding="utf-8")
    with pytest.raises(ValueError, match="format"):
        source.log_events("worker", START, END)
    source.log.unlink()
    with pytest.raises(FileNotFoundError):
        source.log_events("worker", START, END)


def test_secrets_are_masked_in_detail_and_raw(tmp_path):
    source = desktop(tmp_path, CONTAINER, [request(at("09:10:00"), f"POST /containers/{WORKER}/stop?token=hunter2")])

    read = source.log_events("worker", START, END)

    assert len(read.events) == len(read.raw) == 1
    assert "hunter2" not in read.events[0].detail + read.raw[0]


# The journal


def test_the_journal_is_read_without_rights_it_was_not_given_and_only_for_the_time_asked():
    calls = []
    journal(CONTAINER, [OLD_DOCKER_LINE], calls=calls).log_events("worker", START, END)

    window = [f"--since=@{int(START.timestamp())}", f"--until=@{int(END.timestamp()) + 1}"]
    assert [c[-2:] for c in calls if "_TRANSPORT=stdout" in c] == [["--unit=docker.service", "_TRANSPORT=stdout"]] * 2
    assert sum(set(window) <= set(c) for c in calls) == 2
    for call in calls:
        assert {"--system", "--no-pager", "--output=json"} <= set(call)
        assert any(a.startswith("--until=") for a in call) and any(a.startswith("--lines=") for a in call)


@pytest.mark.parametrize(("code", "err"), [
    (0, "Hint: You are currently not seeing messages from other users and the system.\n      Users in groups 'adm' can see all messages."),
    (0, "Hint: You are currently not seeing messages from the system."),
    (1, "No journal files were opened due to insufficient permissions."),
])
def test_a_journal_the_user_may_not_read_is_not_an_empty_one(code, err):
    with pytest.raises(PermissionError, match="not allowed"):
        journal(CONTAINER, [OLD_DOCKER_LINE], err=err, code=code).log_events("worker", START, END)


@pytest.mark.parametrize(("code", "err"), [(1, "Failed to open journal"), (0, "No journal files were found.")])
def test_a_journal_that_cannot_be_read_is_an_error(code, err):
    with pytest.raises(ValueError, match="journalctl failed"):
        journal(CONTAINER, [OLD_DOCKER_LINE], err=err, code=code).log_events("worker", START, END)


@pytest.mark.parametrize(("raised", "message"), [
    (FileNotFoundError("journalctl"), "not installed"), (subprocess.TimeoutExpired("journalctl", 10), "timed out")])
def test_a_host_without_journalctl_or_one_that_hangs_says_so(monkeypatch, raised, message):
    def run(*args, **kwargs):
        raise raised

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match=message):
        JournaldSource({"worker": WORKER}, inspect=inspect_as(CONTAINER)).log_events("worker", START, END)


def test_a_journal_without_dockers_log_is_an_error_not_silence():
    with pytest.raises(ValueError, match=r"no line of docker\.service"):
        journal(CONTAINER, [], [entry(at("09:10:00"), "eth0: link up")]).log_events("worker", START, END)


def test_the_journal_is_complete_from_dockers_oldest_line_or_the_oldest_one_read(monkeypatch):
    lines = [entry(at(clock), "line") for clock in ("09:05:00", "09:06:00", "09:07:00")]
    assert journal(CONTAINER, lines).log_events("worker", START, END).complete_since == at("09:05:00")

    damaged = journal(CONTAINER, [OLD_DOCKER_LINE], err="Journal file /var/log/journal/x corrupted, ignoring file.")
    assert damaged.log_events("worker", START, END).complete_since is None

    monkeypatch.setattr(journald, "MAX_ENTRIES", 2)
    assert journal(CONTAINER, [OLD_DOCKER_LINE, *lines]).log_events("worker", START, END).complete_since == at("09:06:00")
    not_text = [*lines[:2], entry(at("09:07:00"), None)]  # still an entry that took the place of an older one
    assert journal(CONTAINER, [OLD_DOCKER_LINE, *not_text]).log_events("worker", START, END).complete_since == at("09:06:00")


def test_a_later_entry_is_no_proof_that_the_journal_reaches_back():
    """journalctl 255 answers --until with its oldest entry when it has none that old."""
    source = journal(CONTAINER, [entry(at("09:05:00"), "line")])
    answer = source.run
    source.run = lambda args: answer([a if not a.startswith("--until") else f"--until=@{int(END.timestamp())}" for a in args])

    assert source.log_events("worker", START, END).complete_since == at("09:05:00")


def test_an_entry_that_is_not_text_is_skipped():
    source = journal(CONTAINER, [OLD_DOCKER_LINE, entry(at("09:10:00"), None), entry(at("09:10:01"), [104, 105])])

    assert source.log_events("worker", START, END).events == []


def test_a_signal_sent_through_docker_is_kept_for_people_but_is_no_event():
    read = journal_of(recording("killed_directly")).log_events("worker", START, END)

    assert read.events == []
    assert [("hasBeenManuallyStopped=true" in r["message"]) for r in read.raw] == [True]


# Loki


def loki_line(when: datetime, line: str) -> list[str]:
    return [str(loki._nanoseconds(when)), line]


def loki_with(*lines: list[str], streams: list | None = None, queries: list | None = None) -> LokiSource:
    """Answers a range query as Loki does, but leaves the line filter to the adapter, as it may only make the answer smaller."""
    streams = streams or [{"stream": {"service": "worker", "job": "sandbox"}, "values": list(lines)}]

    def fetch(params):
        if queries is not None:
            queries.append(params)
        only = re.match(r'\{service="([^"]+)"\}', params["query"])
        values = sorted(((int(v[0]), v[1], i) for i, s in enumerate(streams) if not only or s["stream"]["service"] == only[1] for v in s["values"]
                         if params["start"] <= int(v[0]) < params["end"]), reverse=params["direction"] == "backward")[:params["limit"]]
        result = [{"stream": s["stream"], "values": own} for i, s in enumerate(streams)
                  if (own := [[str(ns), line] for ns, line, of in values if of == i])]
        return {"status": "success", "data": {"resultType": "streams", "result": result}}

    return LokiSource("http://loki", {"worker": "worker"}, fetch=fetch)


BEFORE = loki_line(START - MINUTE, '{"level": "info", "msg": "worker started"}')
STILL = loki_line(END - timedelta(seconds=5), "order queued")


@pytest.mark.parametrize(("ago", "arrived"), [(12, False), (90, True)])
def test_the_silence_of_the_last_minute_rules_no_error_out(ago, arrived):
    ended = datetime.now(UTC) - timedelta(seconds=ago)
    source = loki_with(loki_line(ended - 10 * MINUTE, "started"), loki_line(ended - timedelta(seconds=1), "order queued"))

    read = source.log_events("worker", ended - MINUTE, ended + timedelta(seconds=10))
    ending = why_ended(ended, None, 1, False, [LogAnswer(source.covers, read.events, read.complete_since, complete_until=read.complete_until)])

    assert ("app_error" in ending.ruled_out) is arrived
    assert arrived or ending.unknown["app_error"] == "may not have arrived yet"


def test_a_recorded_crash_is_one_error_not_one_per_line_of_its_traceback():
    source = loki_with(streams=recording("loki_worker_crash")["data"]["result"])

    [event] = source.log_events("worker", START, END).events

    assert (event.kind, event.at, event.detail) == ("app_error", at("09:25:29.847228"), "worker crashed")


# None: it may be the application's error or a client's text, so it proves nothing and rules nothing out.
# Every line a review found to be read wrongly belongs here.
@pytest.mark.parametrize(("line", "is_error"), [
    ('{"level": "ERROR", "message": "x"}', True),
    ('{"severity": "critical", "msg": "x"}', True),
    ('{"level": "info", "msg": "ERROR is only a word here"}', False),
    ('level=error msg="x"', True),
    ('level=info msg="ERROR is only a word here"', False),
    ("2026-12-28 09:10:00,123 ERROR [main] x", True),
    ("Traceback (most recent call last):", True),
    ("    lambda: self._connect(), lambda error: self.disconnect(error)", None),
    ("0 errors", None),
    ('{"level": "error", "msg": "cut o', True),
    ("ERROR unknown log level: 3", True),
    ("ERROR bad filter 'level=info'", True),
    ('{"@timestamp": "t", "log.level": "ERROR", "message": "x"}', True),
    ('{"L": "ERROR", "M": "x"}', True),
    ('time="2026-12-28 09:10:00" ERROR x', True),
    ("[TRACE-ID 12] ERROR x", True),
    ('time=t level=error msg="GET /orders failed"', True),
    ("counts ERROR=0 WARN=3", None),
    ('GET /search?q=severity:error', None),
    ('172.18.0.1 - - [28/Dec/2026:09:10:00 +0000] "GET / HTTP/1.1" 200 9 "-" "level=error ERROR"', None),
    ('INFO:     172.18.0.1:51234 - "GET /orders/ERROR HTTP/1.1" 404 Not Found', False),
    ('172.18.0.1 - - [28/Dec/2026:09:10:00 +0000] "GET /orders/ERROR HTTP/1.1" 404 9', None),
    ('172.18.0.1 - - [28/Dec/2026:09:10:00 +0000] "GET /logs?level=error HTTP/1.1" 200 9', None),
    ('{"a":' * 100_000, None),
    ('{"remote_user": "ERROR", "request": "GET / HTTP/1.1", "status": 401}', None),
    ('{"remote_user": "ERROR", "request": "GET / HTTP', None),
    ('{"log": {"level": "error"}, "message": "x"}', True),
    ('{"log.level": "error", "message": "x"}', True),
    ('{"message": "Traceback (most recent call last): x"}', True),
    ('172.18.0.1 - - [28/Dec/2026 09:10:00] "FOO ERROR" 400 -', None),
    ("172.18.0.1 - - [28/Dec/2026 09:10:00] code 400, message Bad request syntax ('ERROR')", None),
    ('172.18.0.1 - - [2026-12-28T09:10:00+00:00] "FOO ERROR" 400 1', None),
    ('[GIN] 2026/12/28 - 09:10:00 | 404 | 1ms | 172.18.0.1 | PROPFIND "/a ERROR b"', None),
    ("[2026-12-28 09:10:00] production.ERROR: connection refused", True),
    ("[2026-12-28 09:10:00] production.INFO: retry after ERROR", False),
    ("[2026-12-28 09:10:00,500: CRITICAL/MainProcess] cannot connect", True),
    ("[2026-12-28 09:10:00,500: INFO/MainProcess] retry after ERROR reply", False),
    ("7-ERROR-cannot open config", True),
    ('at=ERROR msg="cannot connect"', True),
    ('ts=1 log_level=ERROR msg="cannot connect"', True),
    ('ts=1 levelname=ERROR msg="cannot connect"', True),
    ('172.18.0.1 - - [28/Dec/2026:09:10:00 +0000] "PROPFIND / HTTP/1.1" 405 157 "-" "ERROR"', None),
    ('172.18.0.1 - - [28/Dec/2026:09:10:00 +0000] "ERROR" 400 157 "-" "-"', None),
    ('172.18.0.1 - ERROR [28/Dec/2026:09:10:00 +0000] "GET / HTTP/1.1" 401 1 "-" "-"', None),
    ('{"text": "09:10 | CRITICAL | app:main:5 - x", "record": {"level": {"name": "CRITICAL", "no": 50}, "message": "x"}}', True),
    ('{"text": "09:10 | INFO | app:main:5 - ERROR", "record": {"level": {"name": "INFO", "no": 20}, "message": "ERROR"}}', False),
    ('{"severity_text": "ERROR", "body": "x"}', True),
    ('{"SeverityText": "ERROR", "Body": "x"}', True),
    ('{"msg": "ERROR db refused", "ts": 1}', True),
    ('{"log": "2026-12-28 09:10:00 ERROR db refused\\n", "stream": "stderr"}', True),
    ('{"levelname": "ERROR", "message": "cut o', True),
    ('{"message": "{\\"level\\": \\"error\\"} cut o', None),
    ('{"msg": "no such user ERROR"}', None),
    ('ts=1 msg="handling POST /orders failed" level=error', True),
    ('ts=1 msg="user \\" level=error" level=info', False),
    ("2026-12-28 09:10:00 POST /orders failed: CRITICAL database unreachable", None),
    ("2026-12-28 09:10:00 login failed for user x-ERROR-y", None),
    ("unknown field user.ERROR: rejected", None),
    ("no such queue [ERROR/a]", None),
    ('{"level":30,"msg":"ERROR is not a valid coupon"}', False),
    ('{"log": "2026-12-28 09:10:00,123 - app.worker - ERROR - x\\n", "stream": "stderr"}', True),
    ('{"message": "app.worker ERROR x"}', True),
    ("login failed for user ERROR", None),
])
def test_an_error_is_recognised_by_what_the_line_says(line, is_error):
    read = loki_with(BEFORE, loki_line(at("09:10:00"), line)).log_events("worker", START, END)

    assert (kinds(read), [e.kind for e in read.unclear]) == {True: (["app_error"], []), False: ([], []), None: ([], ["app_error"])}[is_error]
    assert len(read.raw) == (is_error is not False)


def test_two_crashes_are_two_errors_and_a_burst_is_one():
    crash = '{"level": "error", "msg": "worker crashed"}'
    lines = [loki_line(at(clock), crash) for clock in ("09:10:00", "09:10:00.5", "09:10:01.2", "09:10:05")]

    assert [e.at for e in loki_with(BEFORE, *lines).log_events("worker", START, END).events] == [at("09:10:00"), at("09:10:05")]


def test_loki_says_from_when_its_lines_are_complete(monkeypatch):
    fine = loki_line(at("09:10:00"), "all fine")
    assert loki_with(BEFORE, fine, STILL).log_events("worker", START, END).complete_since == START
    assert loki_with(BEFORE, fine).log_events("worker", START, END).complete_since is None  # the collector may be down
    assert loki_with(fine, STILL).log_events("worker", START, END).complete_since == at("09:10:00")
    assert loki_with().log_events("worker", START, END).complete_since is None

    monkeypatch.setattr(loki, "MAX_LINES", 2)
    errors = [loki_line(at(clock), "ERROR x") for clock in ("09:11:00", "09:12:00", "09:13:00")]
    streams = [{"stream": {"service": s, "job": "sandbox"}, "values": lines} for s, lines in (("worker", [BEFORE, *errors]), ("api", [STILL]))]
    assert loki_with(streams=streams).log_events("worker", START, END).complete_since == at("09:12:00")


def test_a_line_of_any_service_shows_that_logs_still_arrive():
    streams = [{"stream": {"service": s, "job": "sandbox"}, "values": [line]} for s, line in (("worker", BEFORE), ("api", STILL))]

    assert loki_with(streams=streams).log_events("worker", START, END).complete_since == START


def test_every_query_is_for_the_configured_service_only():
    queries = []
    loki_with(BEFORE, queries=queries).log_events("worker", START, END)

    asked = {q["query"].split("}")[0] + "}" for q in queries if q["limit"] != 1 or q["query"].startswith('{service="')}
    assert asked == {'{service="worker"}'}  # the one other query only asks whether any line still arrives
    for value in ('worker"} or {job="x', "", "a b", "{x}", "wörker"):
        with pytest.raises(ValueError, match="label"):
            LokiSource("http://loki", {"worker": value})


def test_same_named_services_of_two_jobs_are_not_mixed():
    streams = [{"stream": {"service": "worker", "job": job}, "values": [loki_line(at("09:10:00"), "ERROR x")]} for job in ("sandbox", "other")]

    with pytest.raises(ValueError, match="ambiguous"):
        loki_with(streams=streams).log_events("worker", START, END)


def test_a_failed_query_is_an_error_not_silence():
    source = LokiSource("http://loki", {"worker": "worker"}, fetch=lambda params: {"status": "error", "error": "too many"})

    with pytest.raises(ValueError, match="Loki query failed"):
        source.log_events("worker", START, END)


def test_secrets_in_an_application_error_are_masked():
    line = '{"level": "error", "msg": "cannot reach redis://:hunter2@redis:6379", "api_key": "hunter2"}'

    read = loki_with(BEFORE, loki_line(at("09:10:00"), line)).log_events("worker", START, END)

    assert "redis:6379" in read.events[0].detail
    assert "hunter2" not in read.events[0].detail + read.raw[0]["line"]


def test_every_kind_of_event_is_covered_by_one_of_the_adapters():
    assert DockerDesktopSource.covers == HOST_EVENTS
    assert JournaldSource.covers < HOST_EVENTS
    assert LokiSource.covers == {"app_error"}
