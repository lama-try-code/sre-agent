"""One JSON object per stdout line, so Loki gets structured logs without a parser."""

import json
import logging
import sys
import time


class _JsonFormatter(logging.Formatter):
    converter = time.gmtime  # logs in UTC whatever the container timezone

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def setup(service: str) -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):  # uvicorn's own handlers skip the root logger
        uv = logging.getLogger(name)
        uv.handlers.clear()
        uv.propagate = True
    return logging.getLogger(service)
