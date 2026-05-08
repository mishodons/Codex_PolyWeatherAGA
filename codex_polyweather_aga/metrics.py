from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any


def isoformat(dt: datetime) -> str:
    return dt.isoformat()


def json_default(value: object) -> object:
    if isinstance(value, datetime):
        return isoformat(value)
    if hasattr(value, "__dict__"):
        return value.__dict__
    return str(value)


class JsonlMetricsLogger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def emit(self, metric: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(metric, default=json_default, sort_keys=True) + "\n")
