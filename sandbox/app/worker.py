"""Sandbox worker: takes queued orders from Redis and marks them done in Postgres."""

import json
import os
import time

import jsonlog
import psycopg
import redis
from prometheus_client import Counter, Gauge, Histogram, start_http_server

log = jsonlog.setup("worker")
orders_processed = Counter("orders_processed_total", "Orders marked done by the worker")
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
queue_wait = Histogram("order_queue_wait_seconds", "Time an order waited in Redis before the worker took it", buckets=_BUCKETS)
process_time = Histogram("order_process_seconds", "Time the worker spent marking an order done", buckets=_BUCKETS)
queue_depth = Gauge("order_queue_depth", "Orders still waiting in Redis")


def main() -> None:
    start_http_server(8001)
    queue = redis.Redis.from_url(os.environ["REDIS_URL"])
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        log.info("worker started")
        while True:
            popped = queue.blpop(["orders"], timeout=5)
            if popped is None:
                continue
            order = json.loads(popped[1])
            wait = time.time() - order["enqueued_at"]
            started = time.perf_counter()
            conn.execute("UPDATE orders SET status = 'done' WHERE id = %s", (order["id"],))
            duration = time.perf_counter() - started
            depth = queue.llen("orders")
            queue_wait.observe(wait)
            process_time.observe(duration)
            queue_depth.set(depth)
            orders_processed.inc()
            log.info("order done", extra={"fields": {
                "order_id": order["id"], "wait_ms": round(wait * 1000), "duration_ms": round(duration * 1000, 1),
                "queue_depth": depth,
            }})
            time.sleep(0.5)  # slow enough that a backlog would show


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("worker crashed")  # the reason reaches Loki before the container restarts
        raise
