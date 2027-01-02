"""Sandbox customer: sends a synthetic order to the api every few seconds, whatever the worker does.

It is the traffic, not a service to diagnose: no metrics, and its log stays out of Loki.
"""

import os
import time
import urllib.request

import jsonlog

log = jsonlog.setup("customer")
API_URL = os.environ["API_URL"]
EVERY_S = 5  # one order at a time, slower than the worker takes them, so a backlog clears after an incident


def _order() -> str:
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{API_URL}/orders", method="POST"), timeout=2):
            return "accepted"
    except OSError as exc:  # HTTPError too; an api that is down is an expected Fault, not a crash of the customer
        return f"not accepted: {exc}"


def main() -> None:
    last = None
    while True:
        outcome = _order()
        if outcome != last:  # only changes, so a long outage does not fill the log
            log.info("orders %s", outcome)
            last = outcome
        time.sleep(EVERY_S)


if __name__ == "__main__":
    main()
