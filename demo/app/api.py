"""Demo api: takes synthetic orders, stores them in Postgres, queues them in Redis.

It has no endpoint that breaks itself: Faults act from outside (make fault-*).
"""

import os
import random

import jsonlog
import psycopg
import redis
from fastapi import FastAPI
from prometheus_client import Counter, make_asgi_app

log = jsonlog.setup("api")
DB_URL = os.environ["DATABASE_URL"]
queue = redis.Redis.from_url(os.environ["REDIS_URL"])
orders_created = Counter("orders_created_total", "Orders accepted by the api")

app = FastAPI()
app.mount("/metrics", make_asgi_app())


@app.on_event("startup")
def _create_table() -> None:
    with psycopg.connect(DB_URL) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS orders ("
            "id SERIAL PRIMARY KEY, item TEXT NOT NULL, status TEXT NOT NULL)"
        )
    log.info("api started")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.post("/orders")
def create_order() -> dict:
    item = random.choice(["widget", "gadget", "sprocket"])  # synthetic data
    with psycopg.connect(DB_URL) as conn:
        order_id = conn.execute(
            "INSERT INTO orders (item, status) VALUES (%s, 'queued') RETURNING id",
            (item,),
        ).fetchone()[0]
    queue.rpush("orders", order_id)
    orders_created.inc()
    log.info("order queued", extra={"fields": {"order_id": order_id, "item": item}})
    return {"id": order_id, "item": item}
