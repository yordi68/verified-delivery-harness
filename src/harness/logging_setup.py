"""Structured JSONL logging with automatic secret redaction."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from harness.redaction import redact_obj, redact_text

_RESERVED_RECORD_KEYS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_KEYS or key.startswith("_"):
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = repr(value)
        if record.exc_info:
            payload["exc_info"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(redact_obj(payload), default=str)


def configure_logging(logs_dir: Path, level: str = "INFO") -> None:
    """Attach stderr + JSONL file handlers to the root logger (idempotently)."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    formatter = JsonFormatter()
    tags = {getattr(handler, "_harness_handler", None) for handler in root.handlers}
    if "stderr" not in tags:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler._harness_handler = "stderr"  # type: ignore[attr-defined]
        root.addHandler(stream_handler)
    if "file" not in tags:
        file_handler = logging.FileHandler(logs_dir / "harness.jsonl", encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler._harness_handler = "file"  # type: ignore[attr-defined]
        root.addHandler(file_handler)

    # Keep uvicorn loggers from duplicating lines through their own handlers.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
