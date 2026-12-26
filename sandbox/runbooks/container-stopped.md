# Service container stopped

A service is unreachable because its container was stopped and nothing started it again.

## Signs

- The container state is `stopped` (Docker status `exited`) with exit code 0, `oom_killed` false and no signal.
- The service was up before the Alert: `up` was 1 and is now 0 or missing.
- A failed health check on a stopped container is a result of the stop, not a separate problem.

Exit code 0 means the process ended cleanly. A non-zero exit code, or `oom_killed` true, is a different incident.

## Checks

- Compare the container's finish time with the start of the Alert.
- Ask whether someone stopped it on purpose, such as for maintenance or a deploy. A restart policy of `unless-stopped` does not restart a container that was stopped by hand.
- Read the last log lines before the finish time for a clean shutdown.

## Response

- Start the container again once you know the stop was not intended, then confirm its health check passes.
- Leave it stopped while a planned maintenance is still running.
