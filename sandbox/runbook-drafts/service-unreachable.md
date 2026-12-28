# Service unreachable

Owner: Claude, who keeps it up to date. Last reviewed: not reviewed yet. Review by: 90 days after the review (our own choice, no standard behind it).

## Overview

The Alert fires when a Sandbox service (`api` or `worker`) stops answering. It says that callers get no answer; it does not say why.

Common causes, all of which look the same from outside:

- someone stopped or killed the container, on purpose or by mistake
- the process crashed
- the kernel killed it, because the container or the whole host ran out of memory
- it keeps restarting because something it needs is missing
- it is still running but hangs, or the network path to it is broken

Planned maintenance also fires this Alert. Ask before you start anything again.

## Severity

- `api` down: no new orders are accepted. Treat as high.
- `worker` down: orders are still accepted but wait in the queue. Treat as medium; it gets worse the longer it lasts.
- Both down, or Postgres or Redis down as well: treat as high and look at the shared dependency first.

## Verification

See what every container is doing:

```
docker compose -f sandbox/docker-compose.yml ps -a
```

`Up ... (healthy)` means it answered its own health check not long ago. Docker says `unhealthy` only after 20 failed checks in a row, at least a minute, so a service that just began to hang still shows `healthy`. Do not stop here: ask the `api` from outside:

```
curl -i http://127.0.0.1:8000/healthz
```

`200` with `{"status":"ok"}` rules out a broken path to the `api`. A refused connection means nothing is listening. A timeout means something is listening but stuck. The `worker` has no published port; ask it from inside:

```
docker compose -f sandbox/docker-compose.yml exec worker python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8001/metrics').status)"
```

`200` is good. Neither check tests Postgres or Redis.

## Recent changes

```
git log --since="1 day ago" --oneline -- sandbox
```

If a change lines up with the start, go back to the last good commit for that folder and run `make up`. Do this before looking for the exact cause if users are affected.

## Troubleshooting

In the commands, replace `<service>` with the one you are checking. Start with its status in `ps -a`.

1. **Up, but it does not answer.** The process hangs or the path to it is broken. `(Paused)` means someone froze it. If the check works inside but not outside, look at the published port.
2. **Restarting.** It starts and fails again and again. Read the end of its log. An error about reaching Postgres or Redis points there: check that container first.
3. **Exited.** Follow the steps below.
4. **Not listed.** The container was removed, not stopped. Find out who ran `down`.

### It exited: find out what ended it

Save the readings before you start it again: a restart clears the memory flag.

```
docker inspect -f '{{.State.ExitCode}} {{.State.OOMKilled}} {{.State.FinishedAt}}' sre-sandbox-<service>-1
docker compose -f sandbox/docker-compose.yml logs --tail 50 <service>
```

The number in brackets in `ps -a`, the first field here, tells you where to look next, not what happened:

- `Exited (0)`: the process ended in an orderly way. Look for a stop request in Docker's log. Without one, it may have ended by itself.
- `Exited (137)`: the process was killed (signal 9). The number does not say by whom. Go through the table below.
- Any other number: look for an error at the end of its own log. Without one, the cause is still open.

`true` in the second field means the container ran out of memory. `false` does not rule that out once it has been restarted.

Docker's log shows who ended it. On Docker Desktop for Windows, in PowerShell:

```
$id = docker inspect -f '{{.Id}}' sre-sandbox-<service>-1
Select-String -Path "$env:LOCALAPPDATA\Docker\log\vm\init.log*" -Pattern "POST .*($id|sre-sandbox-<service>-1)/(stop|kill|restart)|using the force.*$id|oom-kill:.*$id" | Select-Object -ExpandProperty Line | Sort-Object
```

On a Linux host (not tried yet with Docker's own log there, which may leave out the `POST` lines):

```
journalctl -u docker --since "2 hours ago" | grep "using the force"
journalctl -k --since "2 hours ago" | grep -E "oom-kill|Killed process"
```

Compare the times with the moment it exited. Each request shows twice, when it came in (`>>`) and when it was done (`<<`), and the number of seconds can differ:

| Line in the log | What it shows | What it rules out |
|---|---|---|
| `POST .../stop`, and none of the lines below | **stopped**: it was asked to, and did in time | a kill, out of memory |
| `POST .../stop`, then `failed to exit within 10s of signal 15 - using the force` | **stopped by force**: it was asked to, but was too slow | out of memory, a direct kill |
| `POST .../kill`, alone or with `?signal=SIGKILL` | **killed** directly | out of memory, a slow stop |
| `oom-kill:constraint=CONSTRAINT_MEMCG` with its container id | **out of memory**: the container reached its own limit | a stop or kill by a person |
| `oom-kill:constraint=CONSTRAINT_NONE` | **host out of memory** | the container's own limit |
| `POST .../restart` | it was asked to stop and start again, so it should be running | nothing |
| none of these, and the log goes back far enough | **not known** | nothing |

These logs show the request, not the person. Ask who sent it. In the last case, write down what you checked and escalate; do not pick the likeliest cause.

`docker events` is no substitute: Docker keeps only the last 256 or so events, and health checks fill that in about a minute.

## Possible resolutions

- **Stopped or killed by mistake:** `docker compose -f sandbox/docker-compose.yml start <service>`.
- **Stopped for maintenance:** leave it, and tell the person who raised the Alert.
- **Crashed:** save the log first, then start it once. If it fails again, roll back the last change instead of restarting it repeatedly.
- **Out of memory:** starting it again only buys time. Find what grew before raising a limit.
- **Missing dependency:** bring Postgres or Redis back. The service recovers by itself.
- **Hanging:** save the log, then restart the container.

It is fixed when `ps -a` shows `healthy` and new `order done` lines appear in the `worker` log. Check again after five minutes.

## Escalation

Ask Lam Do for help when the cause is still unknown after 15 minutes, when the service fails again after one restart, or before any step that could delete data (`make reset` deletes the database, metrics and logs).
