# Orders not completing

Owner: Claude, who keeps it up to date. Last reviewed: not reviewed yet. Review by: 90 days after the review (our own choice, no standard behind it).

## Overview

The Alert fires when customers place orders but the orders do not reach `done`. An order goes from the `api` into Postgres (`queued`) and into a queue in Redis; the `worker` takes it from there and marks it `done`.

A break anywhere on that way looks the same to the customer:

- the `api` does not accept orders, so there is nothing to complete
- the `worker` is not running, or it runs but hangs
- the `worker` keeps up with fewer orders than come in
- Redis is down, so orders cannot be handed over
- Postgres is down, so orders can be neither stored nor marked

It is a false alarm when orders complete, only later than usual, after a short backlog. Planned maintenance on any of these parts also fires it.

## Severity

- Orders are refused: customers notice at once. Treat as high.
- Orders are accepted but wait: treat as medium. Nothing is lost while they are in Redis, but it gets worse the longer it lasts.

## Verification

Count orders by status, twice, about 30 seconds apart:

```
docker compose -f sandbox/docker-compose.yml exec postgres psql -U sandbox -c "select status, count(*), max(id) as newest from orders group by status"
```

- Good: the newest `done` order moves up. There is no `queued` line, or only a few.
- Bad: `queued` grows and the newest `done` order stays the same. Orders arrive but do not complete.
- Neither moves: no orders arrive. Look at the `api` first.
- An error instead of a table: Postgres itself is the problem.

## Recent changes

```
git log --since="1 day ago" --oneline -- sandbox
```

If a change lines up with the start, go back to the last good commit for that folder and run `make up`. Do this before looking for the exact cause if orders are refused.

## Troubleshooting

Follow an order from the start of its way to the end.

1. **Is every part running?**

   ```
   docker compose -f sandbox/docker-compose.yml ps -a
   ```

   Look at `api`, `worker`, `redis` and `postgres`. If one is `Exited`, `Restarting`, `Paused` or missing, start with it. If several are, start with Redis or Postgres: the `worker` restarts again and again without Redis. If all are `healthy`, none has gone away, but one may still hang or be slow; go on.

2. **Does the `api` accept orders?**

   ```
   docker compose -f sandbox/docker-compose.yml logs --since 5m api
   ```

   `order queued` lines mean that it does, and that Postgres and Redis answered it. That rules out all three for that moment. `Exception in ASGI application` means it refused an order; the end of that line names what it could not reach. Its health check does not test Postgres or Redis, so `healthy` does not rule this out.

3. **Do orders wait in the queue?**

   ```
   docker compose -f sandbox/docker-compose.yml exec redis redis-cli llen orders
   ```

   - `0` or close to it, and orders are `done`: the `worker` keeps up. The problem is over.
   - It grows: the `worker` takes nothing, or too little. Go to step 4.
   - `0`, but Postgres still shows `queued` orders: these were stored but never handed over, for example because Redis was down at that moment. The `worker` will not pick them up by itself.

4. **What does the `worker` do?**

   ```
   docker compose -f sandbox/docker-compose.yml logs --tail 50 worker
   ```

   - New `order done` lines while `queue_depth` rises: it works but is too slow. That rules out a stopped or hanging `worker`.
   - No new lines although it is `Up`: it hangs or is paused.
   - `worker crashed`: the error below it says why. An error about Redis or Postgres points there.
   - The log just ends and the container is `Exited`: the log does not say why. Find out what ended it before you call it a crash: see the Runbook "Service unreachable", under Troubleshooting.

## Possible resolutions

- **A part was stopped by mistake:** start it, for example `docker compose -f sandbox/docker-compose.yml start worker`. Waiting orders are then taken from the queue, about two a second.
- **Stopped for maintenance:** leave it, and tell the person who raised the Alert.
- **Redis or Postgres is down:** bring it back first. The `api` and the `worker` recover by themselves.
- **The `worker` crashed:** save its log, then start it once. If it fails again, roll back the last change.
- **The `worker` hangs:** save its log, then restart it.
- **The `worker` is too slow:** find out what changed: more orders, or slower ones. Restarting does not help.
- **Orders left behind as `queued` with an empty queue:** write down their ids and escalate. Do not change the table by hand.

It is fixed when the newest `done` order moves up again and the queue is back to 0. Check again after five minutes.

## Escalation

Ask Lam Do for help when the cause is still unknown after 15 minutes, when orders were left behind, when a part fails again after one restart, or before any step that could delete data (`make reset` deletes the database, metrics and logs).
