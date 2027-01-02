# Service unreachable

Owner: Claude, who keeps it up to date. Last reviewed: 2026-12-27, Lam Do.

## Overview

The Alert fires when a Sandbox service (`api` or `worker`) stops answering. It says that callers get no answer; it does not say why.

Common causes, all of which look the same from outside:

- someone stopped the container, on purpose or by mistake
- the process crashed
- the kernel killed it because memory ran out
- it keeps restarting because something it needs at startup is missing
- it is still running but hangs, or the network path to it is broken

Planned maintenance also fires this Alert. Ask before you start anything again.

## Severity

- `api` down: no new orders are accepted. Treat as high.
- `worker` down: orders are still accepted but wait in the queue. Treat as medium; it gets worse the longer it lasts.
- Both down, or Postgres or Redis down as well: treat as high and look at the shared dependency first.

## Verification

Ask the service itself:

```
curl -i http://127.0.0.1:8000/healthz
```

`200` with `{"status":"ok"}` means the `api` answers now: the Alert is old, or the problem comes and goes. A refused connection means nothing is listening. A timeout means something is listening but stuck.

The health check does not test the database. If it passes while orders fail, this is a different problem from the one described here.

Then see what every container is doing:

```
docker compose -f sandbox/docker-compose.yml ps -a
```

## Recent changes

Look for a change shortly before the service went away:

```
git log --since="1 day ago" --oneline -- sandbox
docker events --since 1h --until 0s --filter container=sre-sandbox-api-1 --filter type=container --filter event=kill --filter event=die --filter event=oom --filter event=start
```

If a change to `sandbox/` lines up with the start, go back to the last good commit for that folder and run `make up`. Do this before looking for the exact cause if users are affected.

## Troubleshooting

Start with the status column of `ps -a` for the service.

1. **Up, but the service does not answer.** The process hangs or the network path is broken. Run the health check from inside with `docker exec`. If it works inside but not outside, check the published port.
2. **Restarting.** It starts and fails again and again. Read the last lines of its log. An error about connecting to Postgres or Redis means the dependency is the problem: check that container first.
3. **Exited.** The number in brackets is how the process ended. It narrows the cause but does not prove it:
   - `Exited (0)`: it shut down in an orderly way, usually because it was asked to. Look in the events for a `kill` with signal 15 just before the end, and ask who sent it.
   - `Exited (137)`: it was killed by force. Either memory ran out, or a stop took too long and Docker gave up waiting. `docker inspect` tells them apart under `OOMKilled`.
   - Any other number: the program failed by itself. The log should end with an error.
4. **Not listed.** The container was removed, not stopped. Find out who ran `down`.

Read the log up to the moment it ended:

```
docker compose -f sandbox/docker-compose.yml logs --tail 50 api
```

An orderly shutdown ends with a shutdown message. A crash ends with a stack trace. A log that just stops in the middle of normal work points to a forced kill.

A failed health check on a container that is not running tells you nothing new.

## Possible resolutions

- **Stopped by mistake:** `docker compose -f sandbox/docker-compose.yml start api`.
- **Stopped for maintenance:** leave it, and tell the person who raised the Alert.
- **Crashed:** save the log first, then start it once. If it fails again, roll back the last change instead of restarting it repeatedly.
- **Out of memory:** starting it again only buys time. Find what grew before raising a limit.
- **Missing dependency:** bring Postgres or Redis back. The service recovers by itself on its next restart.
- **Hanging:** save the log, then restart the container.

It is fixed when the health check answers `200`, `ps -a` shows `healthy`, and new `order done` lines appear in the `worker` log. Check again after five minutes.

## Escalation

Ask Lam Do for help when the cause is still unknown after 15 minutes, when the service fails again after one restart, or before any step that could delete data (`make reset` deletes the database, metrics and logs).
