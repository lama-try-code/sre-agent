"""Demo worker: takes queued orders from Redis and marks them done in Postgres.

While idle it also posts a synthetic order to the api now and then, so the
stack has steady traffic and logs without a separate load generator.
"""

import os
import time
import urllib.request

import jsonlog
import psycopg
import redis
from prometheus_client import Counter, start_http_server

log = jsonlog.setup("worker")
API_URL = os.environ["API_URL"]
orders_processed = Counter("orders_processed_total", "Orders marked done by the worker")
traffic_errors = Counter("traffic_errors_total", "Synthetic orders the api did not accept")


def _send_traffic() -> None:
    try:
        urllib.request.urlopen(urllib.request.Request(f"{API_URL}/orders", method="POST"), timeout=2)
    except OSError as exc:  # api down is an expected Fault, not a worker crash
        traffic_errors.inc()
        log.warning("api unreachable", extra={"fields": {"error": str(exc)}})


def main() -> None:
    start_http_server(8001)
    queue = redis.Redis.from_url(os.environ["REDIS_URL"])
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        log.info("worker started")
        while True:
            popped = queue.blpop(["orders"], timeout=5)  # 5 s idle also paces the traffic
            if popped is None:
                _send_traffic()
                continue
            order_id = int(popped[1])
            conn.execute("UPDATE orders SET status = 'done' WHERE id = %s", (order_id,))
            orders_processed.inc()
            log.info("order done", extra={"fields": {"order_id": order_id}})
            time.sleep(0.5)  # slow enough that a backlog would show


if __name__ == "__main__":
    main()
