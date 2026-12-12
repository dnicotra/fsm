"""Structured logs: one JSON object per line, tagged with the instance, machine, event and revision."""

from __future__ import annotations

import json
import logging
import time

#: Record attributes that become top-level fields when the runtime sets them (``extra=``).
TAGS = ("instance_id", "machine_type", "event", "revision", "status", "reason", "detail", "effect")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for tag in TAGS:
            value = getattr(record, tag, None)
            if value is not None:
                data[tag] = value
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, default=str)


def configure_logging(level: str = "info", *, json_format: bool = False) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        JsonFormatter() if json_format else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
