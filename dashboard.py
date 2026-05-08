from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "codex_polyweather_aga_allcities_v6.sqlite"
DEFAULT_CONFIG_PATH = BASE_DIR / "config" / "events.toml"
DEFAULT_METRICS_PATH = BASE_DIR / "logs" / "allcities_v6_metrics.jsonl"
POSITION_EPSILON = 0.000001
FALLBACK_TIMEZONE_OFFSETS = {
    "Africa/Johannesburg": 2,
    "America/Los_Angeles": -7,
    "America/New_York": -4,
    "Asia/Shanghai": 8,
    "Asia/Singapore": 8,
    "Asia/Taipei": 8,
    "Asia/Tokyo": 9,
    "Europe/Amsterdam": 2,
    "Europe/London": 1,
    "Europe/Madrid": 2,
    "Europe/Rome": 2,
    "Pacific/Auckland": 12,
    "UTC": 0,
}
MONTH_NUMBERS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


POSITION_SQL = """
WITH pos AS (
  SELECT
    event_id,
    token_id,
    bucket_label,
    GROUP_CONCAT(DISTINCT role) AS roles,
    SUM(CASE WHEN UPPER(side) = 'BUY' THEN size ELSE -size END) AS net_shares,
    SUM(notional) AS net_cost,
    SUM(CASE WHEN UPPER(side) = 'BUY' THEN size ELSE 0 END) AS buy_shares,
    SUM(CASE WHEN UPPER(side) = 'BUY' THEN notional ELSE 0 END) AS buy_cost
  FROM paper_orders
  GROUP BY event_id, token_id, bucket_label
),
event_cost AS (
  SELECT event_id, SUM(net_cost) AS event_total_cost
  FROM pos
  GROUP BY event_id
)
SELECT
  p.event_id,
  p.token_id,
  p.bucket_label,
  p.roles,
  p.net_shares,
  p.buy_cost / NULLIF(p.buy_shares, 0) AS avg_buy_price,
  p.net_cost AS total_cost,
  ec.event_total_cost,
  p.net_shares - ec.event_total_cost AS if_wins_pnl,
  CASE
    WHEN ec.event_total_cost > 0
      THEN (p.net_shares - ec.event_total_cost) / ec.event_total_cost
    ELSE NULL
  END AS roi
FROM pos p
JOIN event_cost ec ON ec.event_id = p.event_id
WHERE ABS(p.net_shares) > ?
ORDER BY ec.event_total_cost DESC, p.event_id, p.net_cost DESC;
"""

ORDER_SQL = """
SELECT event_id, created_at, side, bucket_label, price, size
FROM paper_orders
WHERE event_id IN ({placeholders})
ORDER BY event_id, created_at, id;
"""


@dataclass(frozen=True)
class BucketMeta:
    label: str
    token_id: str
    lower: float | None
    upper: float | None


@dataclass(frozen=True)
class EventMeta:
    event_id: str
    title: str
    city: str
    timezone: str
    unit: str
    target_metric: str
    settlement_date: date | None
    station_icao: str
    buckets: tuple[BucketMeta, ...]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only AGA paper positions dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8788, type=int)
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--config-path", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--metrics-path", default=str(DEFAULT_METRICS_PATH))
    return parser.parse_args()


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def event_zone(timezone_name: str) -> tzinfo:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        offset = FALLBACK_TIMEZONE_OFFSETS.get(timezone_name, 0)
        return timezone(timedelta(hours=offset), timezone_name)


def local_datetime_text(value: datetime | None, timezone_name: str) -> str | None:
    if value is None:
        return None
    local = value.astimezone(event_zone(timezone_name))
    suffix = local.tzname() or timezone_name
    hour = local.strftime("%I").lstrip("0") or "0"
    return f"{month_name(local.date())} {local.day}, {local.year} {hour}:{local:%M %p} {suffix}"


def month_name(value: date) -> str:
    return value.strftime("%B")


def date_text(value: date | None) -> str:
    if value is None:
        return "Unknown date"
    return f"{month_name(value)} {value.day}, {value.year}"


def infer_city(event_id: str, title: str | None) -> str:
    match = re.search(r"temperature-in-(.+?)-on-", event_id)
    if match:
        raw = match.group(1)
    elif title:
        title_match = re.search(r"temperature in (.+?) on ", title, flags=re.IGNORECASE)
        raw = title_match.group(1) if title_match else event_id
    else:
        raw = event_id
    special = {"nyc": "NYC", "la": "LA"}
    parts = raw.replace("_", "-").split("-")
    return " ".join(special.get(part, part.capitalize()) for part in parts if part)


def infer_settlement_date(event_id: str) -> date | None:
    match = re.search(r"-on-([a-z]+)-(\d{1,2})-(\d{4})$", event_id, flags=re.IGNORECASE)
    if match is None:
        return None
    month = MONTH_NUMBERS.get(match.group(1).lower())
    if month is None:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None


def infer_target_metric(event_id: str) -> str:
    if event_id.startswith("lowest-temperature-"):
        return "temperature_min"
    if event_id.startswith("highest-temperature-"):
        return "temperature_max"
    return "temperature_max"


def infer_unit_from_positions(
    positions: list[dict[str, Any]],
    fallback_unit: str,
) -> str:
    labels = " ".join(str(position.get("bucket") or "") for position in positions)
    if "°C" in labels:
        return "celsius"
    if "°F" in labels:
        return "fahrenheit"
    return fallback_unit


def metric_label(target_metric: str) -> str:
    if target_metric == "temperature_min":
        return "Low"
    if target_metric == "temperature_mean":
        return "Mean"
    return "High"


def unit_symbol(unit: str) -> str:
    return "F" if unit == "fahrenheit" else "C"


def compact_number(value: Any, max_decimals: int = 2) -> str:
    number = finite_number(value)
    if number is None:
        return ""
    if abs(number - round(number)) < 10 ** -max_decimals:
        return str(int(round(number)))
    text = f"{number:.{max_decimals}f}"
    return text.rstrip("0").rstrip(".")


def compact_price(value: Any) -> str:
    number = finite_number(value)
    if number is None:
        return ""
    return f"{number:.4f}".rstrip("0").rstrip(".")


def finite_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def load_events(config_path: Path) -> dict[str, EventMeta]:
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)

    events: dict[str, EventMeta] = {}
    for item in raw.get("events", []):
        event_id = str(item.get("event_id") or "")
        if not event_id:
            continue
        title = str(item.get("title") or event_id)
        buckets = tuple(
            BucketMeta(
                label=str(bucket.get("label") or ""),
                token_id=str(bucket.get("token_id") or ""),
                lower=finite_number(bucket.get("lower")),
                upper=finite_number(bucket.get("upper")),
            )
            for bucket in item.get("yes_tokens", [])
        )
        events[event_id] = EventMeta(
            event_id=event_id,
            title=title,
            city=infer_city(event_id, title),
            timezone=str(item.get("timezone") or "UTC"),
            unit=str(item.get("unit") or "fahrenheit"),
            target_metric=str(item.get("target_metric") or "temperature_max"),
            settlement_date=parse_date(item.get("settlement_date")),
            station_icao=str(item.get("station_icao") or "").upper(),
            buckets=buckets,
        )
    return events


def connect_read_only(db_path: Path) -> sqlite3.Connection:
    uri_path = db_path.resolve().as_posix()
    conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def decode_payload(raw_payload: str | None) -> dict[str, Any]:
    if not raw_payload:
        return {}
    try:
        payload = json.loads(raw_payload)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def metric_payload_summary(
    row: sqlite3.Row,
    meta: EventMeta,
    selection: str,
    payload: dict[str, Any],
    captured_at: datetime | None,
) -> dict[str, Any]:
    return {
        "captured_at": captured_at.isoformat() if captured_at else str(row["captured_at"]),
        "captured_local": local_datetime_text(captured_at, meta.timezone),
        "selection": selection,
        "forecast_mu": finite_number(payload.get("forecast_mu")),
        "forecast_sigma": finite_number(payload.get("forecast_sigma")),
        "forecast_source": payload.get("forecast_source"),
        "market_data_mode": payload.get("market_data_mode"),
        "current_observed_high": finite_number(payload.get("current_observed_high")),
        "current_observed_low": finite_number(payload.get("current_observed_low")),
    }


def metric_column_summary(row: sqlite3.Row, meta: EventMeta, selection: str) -> dict[str, Any]:
    captured_at = parse_datetime(str(row["captured_at"]))
    return {
        "captured_at": captured_at.isoformat() if captured_at else str(row["captured_at"]),
        "captured_local": local_datetime_text(captured_at, meta.timezone),
        "selection": selection,
        "forecast_mu": finite_number(row["forecast_mu"]),
        "forecast_sigma": finite_number(row["forecast_sigma"]),
        "forecast_source": row["forecast_source"],
        "market_data_mode": row["market_data_mode"],
        "current_observed_high": finite_number(row["current_observed_high"]),
        "current_observed_low": finite_number(row["current_observed_low"]),
    }


def metric_summary(row: sqlite3.Row | None, meta: EventMeta, selection: str) -> dict[str, Any] | None:
    if row is None:
        return None
    captured_at = parse_datetime(str(row["captured_at"]))
    payload = decode_payload(str(row["payload_json"]))
    return metric_payload_summary(row, meta, selection, payload, captured_at)


def is_local_morning_capture(captured_at: datetime | None, meta: EventMeta) -> bool:
    if captured_at is None or meta.settlement_date is None:
        return False
    local = captured_at.astimezone(event_zone(meta.timezone))
    local_time = local.time().replace(tzinfo=None)
    return local.date() == meta.settlement_date and time(5, 0) <= local_time < time(10, 0)


def morning_metrics(
    conn: sqlite3.Connection,
    event_ids: list[str],
    events: dict[str, EventMeta],
) -> dict[str, dict[str, Any] | None]:
    if not event_ids:
        return {}
    placeholders = ",".join("?" for _ in event_ids)
    rows = conn.execute(
        f"""
        SELECT
            event_id,
            captured_at,
            json_extract(payload_json, '$.forecast_mu') AS forecast_mu,
            json_extract(payload_json, '$.forecast_sigma') AS forecast_sigma,
            json_extract(payload_json, '$.forecast_source') AS forecast_source,
            json_extract(payload_json, '$.market_data_mode') AS market_data_mode,
            json_extract(payload_json, '$.current_observed_high') AS current_observed_high,
            json_extract(payload_json, '$.current_observed_low') AS current_observed_low
        FROM metric_events
        WHERE event_id IN ({placeholders})
        ORDER BY id ASC
        """,
        event_ids,
    ).fetchall()
    earliest: dict[str, dict[str, Any]] = {}
    morning: dict[str, dict[str, Any]] = {}

    for row in rows:
        event_id = str(row["event_id"])
        if event_id in morning:
            continue
        meta = events.get(event_id, fallback_meta(event_id))
        captured_at = parse_datetime(str(row["captured_at"]))
        if finite_number(row["forecast_mu"]) is None:
            continue
        if event_id not in earliest:
            earliest[event_id] = metric_column_summary(row, meta, "earliest available")
        if is_local_morning_capture(captured_at, meta):
            morning[event_id] = metric_column_summary(row, meta, "local morning")

    return {event_id: morning.get(event_id) or earliest.get(event_id) for event_id in event_ids}


def latest_metrics(
    conn: sqlite3.Connection,
    event_ids: list[str],
    events: dict[str, EventMeta],
) -> dict[str, dict[str, Any]]:
    if not event_ids:
        return {}
    placeholders = ",".join("?" for _ in event_ids)
    rows = conn.execute(
        f"""
        SELECT
            m.event_id,
            m.captured_at,
            json_extract(m.payload_json, '$.forecast_mu') AS forecast_mu,
            json_extract(m.payload_json, '$.forecast_sigma') AS forecast_sigma,
            json_extract(m.payload_json, '$.forecast_source') AS forecast_source,
            json_extract(m.payload_json, '$.market_data_mode') AS market_data_mode,
            json_extract(m.payload_json, '$.current_observed_high') AS current_observed_high,
            json_extract(m.payload_json, '$.current_observed_low') AS current_observed_low
        FROM metric_events m
        JOIN (
            SELECT event_id, MAX(id) AS max_id
            FROM metric_events
            WHERE event_id IN ({placeholders})
            GROUP BY event_id
        ) latest ON latest.max_id = m.id
        """,
        event_ids,
    ).fetchall()
    summaries: dict[str, dict[str, Any]] = {}
    for row in rows:
        event_id = str(row["event_id"])
        meta = events.get(event_id, fallback_meta(event_id))
        summaries[event_id] = metric_column_summary(row, meta, "latest")
    return summaries


def earliest_metric_with_forecast(
    conn: sqlite3.Connection,
    event_id: str,
    meta: EventMeta,
) -> dict[str, Any] | None:
    rows = conn.execute(
        """
        SELECT event_id, captured_at, payload_json
        FROM metric_events
        WHERE event_id = ?
        ORDER BY id ASC
        """,
        (event_id,),
    ).fetchall()
    for row in rows:
        payload = decode_payload(str(row["payload_json"]))
        if finite_number(payload.get("forecast_mu")) is not None:
            return metric_summary(row, meta, "earliest available")
    return None


def morning_metric(
    conn: sqlite3.Connection,
    event_id: str,
    meta: EventMeta,
) -> dict[str, Any] | None:
    if meta.settlement_date is None:
        return earliest_metric_with_forecast(conn, event_id, meta)

    zone = event_zone(meta.timezone)
    local_start = datetime.combine(meta.settlement_date, time(5, 0), tzinfo=zone)
    local_end = datetime.combine(meta.settlement_date, time(10, 0), tzinfo=zone)
    start_utc = local_start.astimezone(UTC).isoformat()
    end_utc = local_end.astimezone(UTC).isoformat()
    rows = conn.execute(
        """
        SELECT event_id, captured_at, payload_json
        FROM metric_events
        WHERE event_id = ? AND captured_at >= ? AND captured_at < ?
        ORDER BY id ASC
        """,
        (event_id, start_utc, end_utc),
    ).fetchall()
    for row in rows:
        payload = decode_payload(str(row["payload_json"]))
        if finite_number(payload.get("forecast_mu")) is not None:
            return metric_summary(row, meta, "local morning")
    return earliest_metric_with_forecast(conn, event_id, meta)


def fallback_meta(event_id: str) -> EventMeta:
    return EventMeta(
        event_id=event_id,
        title=event_id,
        city=infer_city(event_id, event_id),
        timezone="UTC",
        unit="fahrenheit",
        target_metric=infer_target_metric(event_id),
        settlement_date=infer_settlement_date(event_id),
        station_icao="",
        buckets=(),
    )


def bucket_contains(bucket: BucketMeta, value: float) -> bool:
    if bucket.lower is not None and value < bucket.lower:
        return False
    if bucket.upper is not None and value >= bucket.upper:
        return False
    return True


def observed_extremes_from_metar(
    conn: sqlite3.Connection,
    meta: EventMeta,
) -> tuple[float | None, float | None]:
    if not meta.station_icao or meta.settlement_date is None:
        return None, None
    zone = event_zone(meta.timezone)
    local_start = datetime.combine(meta.settlement_date, time(0, 0), tzinfo=zone)
    local_end = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(UTC).isoformat()
    end_utc = local_end.astimezone(UTC).isoformat()
    rows = conn.execute(
        """
        SELECT observed_at, temperature
        FROM metar_observations
        WHERE station_icao = ? AND observed_at >= ? AND observed_at < ?
        """,
        (meta.station_icao, start_utc, end_utc),
    ).fetchall()
    temperatures = [finite_number(row["temperature"]) for row in rows]
    clean = [value for value in temperatures if value is not None]
    if not clean:
        return None, None
    return max(clean), min(clean)


def realized_result(
    conn: sqlite3.Connection,
    meta: EventMeta,
    latest: dict[str, Any] | None,
    positions: list[dict[str, Any]],
    event_total_cost: float,
    server_today: date,
) -> dict[str, Any]:
    if meta.settlement_date is None or meta.settlement_date >= server_today:
        return {"status": "open", "resolved": False}

    high = finite_number((latest or {}).get("current_observed_high"))
    low = finite_number((latest or {}).get("current_observed_low"))
    needs_low = meta.target_metric == "temperature_min"
    needs_metar = (low is None if needs_low else high is None)
    if needs_metar:
        metar_high, metar_low = observed_extremes_from_metar(conn, meta)
        high = high if high is not None else metar_high
        low = low if low is not None else metar_low

    observed = low if needs_low else high
    if observed is None:
        return {
            "status": "unresolved",
            "resolved": False,
            "reason": "No stored final observation found.",
        }

    winning_bucket = next((bucket for bucket in meta.buckets if bucket_contains(bucket, observed)), None)
    if winning_bucket is None:
        return {
            "status": "unresolved",
            "resolved": False,
            "observed_value": observed,
            "reason": "Observation does not map to a configured bucket.",
        }

    winning_position = next(
        (position for position in positions if position["token_id"] == winning_bucket.token_id),
        None,
    )
    pnl = (
        finite_number(winning_position.get("if_wins_pnl"))
        if winning_position is not None
        else -event_total_cost
    )
    roi = pnl / event_total_cost if pnl is not None and event_total_cost > 0 else None
    return {
        "status": "resolved",
        "resolved": True,
        "observed_value": observed,
        "winner_bucket": winning_bucket.label,
        "realized_pnl": pnl,
        "realized_roi": roi,
    }


def position_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(POSITION_SQL, (POSITION_EPSILON,)).fetchall()


def order_time_text(value: datetime | None) -> str:
    if value is None:
        return "Unknown time"
    local = value.astimezone(event_zone("America/New_York"))
    return f"{local:%H:%M:%S} ET"


def order_fill(row: sqlite3.Row) -> dict[str, str]:
    side = "S" if str(row["side"]).upper() == "SELL" else "B"
    bucket = str(row["bucket_label"])
    size = compact_number(row["size"])
    price = compact_price(row["price"])
    return {
        "side": side,
        "bucket": bucket,
        "size": size,
        "price": price,
        "text": f"{side} {bucket} {size}@{price}",
    }


def order_timelines(
    conn: sqlite3.Connection,
    event_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    if not event_ids:
        return {}
    placeholders = ",".join("?" for _ in event_ids)
    rows = conn.execute(ORDER_SQL.format(placeholders=placeholders), event_ids).fetchall()
    timelines: dict[str, list[dict[str, Any]]] = {}
    current_key: tuple[str, str] | None = None
    current_group: dict[str, Any] | None = None

    for row in rows:
        event_id = str(row["event_id"])
        created_at = parse_datetime(str(row["created_at"]))
        group_time = created_at.replace(microsecond=0) if created_at else None
        key = (event_id, group_time.isoformat() if group_time else str(row["created_at"]))
        if key != current_key:
            current_group = {
                "time_et": order_time_text(group_time),
                "fills": [],
                "fill_count": 0,
            }
            timelines.setdefault(event_id, []).append(current_group)
            current_key = key
        if current_group is not None:
            current_group["fills"].append(order_fill(row))
            current_group["fill_count"] += 1

    for groups in timelines.values():
        for group in groups:
            group["fills_text"] = "; ".join(fill["text"] for fill in group["fills"])
    return timelines


def daemon_health(
    conn: sqlite3.Connection,
    metrics_path: Path,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT event_id, captured_at
        FROM metric_events
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    latest_at = parse_datetime(str(row["captured_at"])) if row is not None else None
    latest_age_seconds = (
        (datetime.now(UTC) - latest_at).total_seconds() if latest_at is not None else None
    )
    if latest_age_seconds is None:
        status = "unknown"
    elif latest_age_seconds <= 12 * 60:
        status = "fresh"
    elif latest_age_seconds <= 30 * 60:
        status = "stale"
    else:
        status = "quiet"

    metrics_mtime = None
    metrics_bytes = None
    if metrics_path.exists():
        stat = metrics_path.stat()
        metrics_mtime = datetime.fromtimestamp(stat.st_mtime, UTC).isoformat()
        metrics_bytes = stat.st_size

    return {
        "status": status,
        "latest_metric_event_id": str(row["event_id"]) if row is not None else None,
        "latest_metric_at": latest_at.isoformat() if latest_at is not None else None,
        "latest_metric_age_seconds": latest_age_seconds,
        "metrics_log_path": str(metrics_path),
        "metrics_log_mtime": metrics_mtime,
        "metrics_log_bytes": metrics_bytes,
    }


class PositionProvider:
    def __init__(self, db_path: Path, config_path: Path, metrics_path: Path) -> None:
        self.db_path = db_path
        self.config_path = config_path
        self.metrics_path = metrics_path
        self._events_cache: dict[str, EventMeta] | None = None
        self._events_cache_mtime: float | None = None
        self._morning_cache: dict[str, dict[str, Any] | None] = {}
        self._morning_cache_refreshed_at: datetime | None = None
        self._latest_cache: dict[str, dict[str, Any]] = {}
        self._latest_cache_refreshed_at: datetime | None = None

    def events(self) -> dict[str, EventMeta]:
        config_mtime = self.config_path.stat().st_mtime
        if self._events_cache is None or self._events_cache_mtime != config_mtime:
            self._events_cache = load_events(self.config_path)
            self._events_cache_mtime = config_mtime
            self._morning_cache.clear()
            self._morning_cache_refreshed_at = None
            self._latest_cache.clear()
            self._latest_cache_refreshed_at = None
        return self._events_cache

    def latest_metric_summaries(
        self,
        conn: sqlite3.Connection,
        event_ids: list[str],
        events: dict[str, EventMeta],
        now: datetime,
    ) -> dict[str, dict[str, Any]]:
        cache_age = (
            (now - self._latest_cache_refreshed_at).total_seconds()
            if self._latest_cache_refreshed_at is not None
            else None
        )
        missing = [event_id for event_id in event_ids if event_id not in self._latest_cache]
        if cache_age is None or cache_age >= 30:
            self._latest_cache = latest_metrics(conn, event_ids, events)
            self._latest_cache_refreshed_at = now
        elif missing:
            self._latest_cache.update(latest_metrics(conn, missing, events))
        return {
            event_id: summary
            for event_id in event_ids
            if (summary := self._latest_cache.get(event_id)) is not None
        }

    def morning_forecast(
        self,
        conn: sqlite3.Connection,
        event_id: str,
        meta: EventMeta,
        now: datetime,
    ) -> dict[str, Any] | None:
        cache_age = (
            (now - self._morning_cache_refreshed_at).total_seconds()
            if self._morning_cache_refreshed_at is not None
            else None
        )
        if cache_age is None or cache_age >= 60:
            self._morning_cache.clear()
            self._morning_cache_refreshed_at = now
        if event_id not in self._morning_cache:
            self._morning_cache[event_id] = morning_metric(conn, event_id, meta)
        return self._morning_cache[event_id]

    def morning_forecasts(
        self,
        conn: sqlite3.Connection,
        event_ids: list[str],
        events: dict[str, EventMeta],
        now: datetime,
    ) -> dict[str, dict[str, Any] | None]:
        cache_age = (
            (now - self._morning_cache_refreshed_at).total_seconds()
            if self._morning_cache_refreshed_at is not None
            else None
        )
        missing = [event_id for event_id in event_ids if event_id not in self._morning_cache]
        if cache_age is None or cache_age >= 60:
            self._morning_cache = morning_metrics(conn, event_ids, events)
            self._morning_cache_refreshed_at = now
        elif missing:
            self._morning_cache.update(morning_metrics(conn, missing, events))
        return {event_id: self._morning_cache.get(event_id) for event_id in event_ids}

    def snapshot(self, today_override: date | None = None) -> dict[str, Any]:
        events = self.events()
        server_today = today_override or datetime.now().astimezone().date()
        generated_at = datetime.now(UTC)

        with connect_read_only(self.db_path) as conn:
            rows = position_rows(conn)
            grouped: dict[str, list[dict[str, Any]]] = {}
            event_costs: dict[str, float] = {}
            for row in rows:
                event_id = str(row["event_id"])
                event_cost = finite_number(row["event_total_cost"]) or 0.0
                event_costs[event_id] = event_cost
                grouped.setdefault(event_id, []).append(
                    {
                        "token_id": str(row["token_id"]),
                        "bucket": str(row["bucket_label"]),
                        "roles": str(row["roles"] or ""),
                        "shares": finite_number(row["net_shares"]),
                        "avg_price": finite_number(row["avg_buy_price"]),
                        "cost": finite_number(row["total_cost"]),
                        "event_total_cost": event_cost,
                        "if_wins_pnl": finite_number(row["if_wins_pnl"]),
                        "roi": finite_number(row["roi"]),
                    }
                )

            event_ids = list(grouped)
            latest_by_event = self.latest_metric_summaries(conn, event_ids, events, generated_at)
            order_groups_by_event = order_timelines(conn, event_ids)
            morning_by_event = self.morning_forecasts(conn, event_ids, events, generated_at)
            health = daemon_health(conn, self.metrics_path)

            active_events: list[dict[str, Any]] = []
            resolved_events: list[dict[str, Any]] = []
            total_cost = 0.0

            for event_id, positions in grouped.items():
                meta = events.get(event_id, fallback_meta(event_id))
                display_unit = infer_unit_from_positions(positions, meta.unit)
                event_total_cost = event_costs.get(event_id, 0.0)
                total_cost += event_total_cost
                latest = latest_by_event.get(event_id)
                morning = morning_by_event.get(event_id)
                order_groups = order_groups_by_event.get(event_id, [])
                current_high = finite_number((latest or {}).get("current_observed_high"))
                current_low = finite_number((latest or {}).get("current_observed_low"))
                result = realized_result(
                    conn,
                    meta,
                    latest,
                    positions,
                    event_total_cost,
                    server_today,
                )
                settlement_date = meta.settlement_date
                is_prior = settlement_date is not None and settlement_date < server_today
                is_future = settlement_date is not None and settlement_date > server_today
                event_payload = {
                    "event_id": event_id,
                    "title": meta.title,
                    "display_title": (
                        f"{meta.city} {date_text(settlement_date)} "
                        f"{metric_label(meta.target_metric)} Position"
                    ),
                    "city": meta.city,
                    "settlement_date": settlement_date.isoformat() if settlement_date else None,
                    "date_label": date_text(settlement_date),
                    "timezone": meta.timezone,
                    "unit": display_unit,
                    "unit_symbol": unit_symbol(display_unit),
                    "target_metric": meta.target_metric,
                    "metric_label": metric_label(meta.target_metric),
                    "station_icao": meta.station_icao,
                    "event_total_cost": event_total_cost,
                    "latest_metric": latest,
                    "morning_forecast": morning,
                    "forecast_source": (latest or morning or {}).get("forecast_source"),
                    "market_data_mode": (latest or morning or {}).get("market_data_mode"),
                    "current_observation": {
                        "high": current_high,
                        "low": current_low,
                        "active": current_low
                        if meta.target_metric == "temperature_min"
                        else current_high,
                    },
                    "result": result,
                    "positions": positions,
                    "order_groups": order_groups,
                    "order_count": sum(group.get("fill_count", 0) for group in order_groups),
                    "is_future": is_future,
                    "is_prior": is_prior,
                }
                if is_prior:
                    resolved_events.append(event_payload)
                else:
                    active_events.append(event_payload)

        active_events.sort(key=event_sort_key)
        resolved_events.sort(key=prior_sort_key, reverse=True)
        return {
            "generated_at": generated_at.isoformat(),
            "server_today": server_today.isoformat(),
            "db_path": str(self.db_path),
            "health": health,
            "summary": {
                "total_net_cash_cost": total_cost,
                "active_event_positions": len(active_events),
                "resolved_event_positions": len(resolved_events),
                "all_event_positions": len(active_events) + len(resolved_events),
            },
            "tabs": {
                "active": active_events,
                "resolved": resolved_events,
            },
        }


def event_sort_key(event: dict[str, Any]) -> tuple[int, str, float]:
    date_value = event.get("settlement_date") or "9999-12-31"
    future_rank = 1 if event.get("is_future") else 0
    return (future_rank, str(date_value), -float(event.get("event_total_cost") or 0.0))


def prior_sort_key(event: dict[str, Any]) -> tuple[str, float]:
    date_value = event.get("settlement_date") or "0000-00-00"
    return (str(date_value), float(event.get("event_total_cost") or 0.0))


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AGA Paper Positions</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b0c0e;
      --panel: #15171a;
      --panel-2: #1b1f22;
      --line: #30363b;
      --text: #f0f3f5;
      --muted: #9aa4ad;
      --soft: #c6ccd2;
      --green: #55d982;
      --red: #ff6b6b;
      --amber: #f2c15c;
      --cyan: #62d5e8;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font: 14px/1.45 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    .topbar {
      position: sticky;
      top: 0;
      z-index: 2;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 18px;
      padding: 14px 18px;
      background: rgba(11, 12, 14, 0.96);
      border-bottom: 1px solid var(--line);
      backdrop-filter: blur(10px);
    }
    h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 700;
      letter-spacing: 0;
      white-space: nowrap;
    }
    .summary {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      flex-wrap: wrap;
      gap: 8px;
      min-width: 0;
    }
    .pill, .stat {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      min-height: 28px;
      padding: 4px 9px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: var(--panel-2);
      color: var(--soft);
      white-space: nowrap;
    }
    .pill.fresh { color: var(--green); }
    .pill.stale { color: var(--amber); }
    .pill.quiet, .pill.unknown { color: var(--red); }
    main {
      width: min(1480px, 100%);
      margin: 0 auto;
      padding: 14px 16px 28px;
    }
    .tabs {
      display: flex;
      gap: 6px;
      padding: 3px;
      width: fit-content;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: #101214;
      margin-bottom: 14px;
    }
    .tab {
      border: 0;
      border-radius: 5px;
      min-width: 92px;
      min-height: 32px;
      padding: 0 12px;
      background: transparent;
      color: var(--muted);
      cursor: pointer;
      font: inherit;
      font-weight: 650;
    }
    .tab.active {
      background: var(--panel-2);
      color: var(--text);
      box-shadow: inset 0 0 0 1px #3a4147;
    }
    .event-card {
      margin: 0 0 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      overflow: hidden;
    }
    .event-head {
      display: grid;
      grid-template-columns: minmax(220px, 1fr) auto;
      gap: 10px;
      padding: 12px 14px;
      border-bottom: 1px solid var(--line);
      background: #171a1d;
    }
    .event-title h2 {
      margin: 0 0 3px;
      font-size: 16px;
      line-height: 1.25;
      letter-spacing: 0;
    }
    .event-id {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .event-cost {
      text-align: right;
      color: var(--soft);
      white-space: nowrap;
    }
    .event-cost strong {
      display: block;
      color: var(--text);
      font-size: 16px;
    }
    .event-meta {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 1px;
      background: var(--line);
      border-bottom: 1px solid var(--line);
    }
    .meta-cell {
      background: var(--panel);
      padding: 9px 12px;
      min-width: 0;
      color: var(--soft);
    }
    .meta-cell span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 2px;
    }
    .meta-cell strong {
      color: var(--text);
      font-weight: 650;
    }
    .resolved { color: var(--green); }
    .unresolved { color: var(--amber); }
    .table-wrap { overflow-x: auto; }
    table {
      width: 100%;
      border-collapse: collapse;
      table-layout: fixed;
      min-width: 760px;
    }
    th, td {
      padding: 8px 12px;
      border-bottom: 1px solid #24292d;
      text-align: right;
      white-space: nowrap;
    }
    th:first-child, td:first-child {
      text-align: left;
      width: 26%;
    }
    th {
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      background: #111315;
    }
    tbody tr:hover { background: #191d20; }
    tbody tr:last-child td { border-bottom: 0; }
    .orders-card {
      border-top: 1px solid var(--line);
      background: #101214;
    }
    .orders-card summary {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      min-height: 46px;
      padding: 10px 12px;
      cursor: pointer;
      color: var(--text);
      font-weight: 700;
      list-style: none;
    }
    .orders-card summary::-webkit-details-marker { display: none; }
    .orders-card summary::before {
      content: ">";
      color: var(--cyan);
      margin-right: 2px;
      transform: rotate(0deg);
      transition: transform 120ms ease;
    }
    .orders-card[open] summary::before { transform: rotate(90deg); }
    .orders-card summary span:first-child {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
    }
    .orders-count {
      color: var(--muted);
      font-weight: 650;
      white-space: nowrap;
    }
    .order-lines {
      max-height: 430px;
      overflow: auto;
      padding: 8px 12px 12px;
      border-top: 1px solid #252b30;
      font-size: 13px;
      line-height: 1.55;
    }
    .order-line {
      display: grid;
      grid-template-columns: 96px minmax(0, 1fr);
      gap: 12px;
      padding: 7px 0;
      border-bottom: 1px solid #24292d;
    }
    .order-line:last-child { border-bottom: 0; }
    .order-time {
      color: var(--cyan);
      font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
      padding-top: 3px;
    }
    .order-fills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      min-width: 0;
    }
    .fill-chip {
      display: inline-grid;
      grid-template-columns: auto minmax(64px, auto) auto auto;
      align-items: center;
      gap: 6px;
      max-width: 100%;
      padding: 3px 7px;
      border: 1px solid #2f373d;
      border-radius: 6px;
      background: #171b1f;
      color: var(--soft);
      font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .fill-side {
      min-width: 18px;
      text-align: center;
      border-radius: 4px;
      padding: 0 4px;
      font-weight: 800;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    .fill-side.buy {
      color: #05160b;
      background: var(--green);
    }
    .fill-side.sell {
      color: #1b0707;
      background: var(--red);
    }
    .fill-bucket {
      color: var(--text);
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fill-size {
      color: var(--soft);
    }
    .fill-price {
      color: var(--amber);
    }
    .muted { color: var(--muted); }
    .positive { color: var(--green); }
    .negative { color: var(--red); }
    .neutral { color: var(--soft); }
    .empty {
      padding: 36px 16px;
      color: var(--muted);
      text-align: center;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
    }
    .error {
      margin-bottom: 12px;
      padding: 10px 12px;
      border: 1px solid #6f3d3d;
      border-radius: 8px;
      color: #ffd0d0;
      background: #2a1515;
      display: none;
    }
    @media (max-width: 860px) {
      .topbar { align-items: flex-start; flex-direction: column; }
      .summary { justify-content: flex-start; }
      .event-head { grid-template-columns: 1fr; }
      .event-cost { text-align: left; }
      .event-meta { grid-template-columns: 1fr; }
      .order-line { grid-template-columns: 1fr; gap: 0; }
      .fill-chip { grid-template-columns: auto minmax(0, 1fr) auto auto; }
      main { padding: 12px 10px 24px; }
    }
  </style>
</head>
<body>
  <header class="topbar">
    <h1>PolyWeather AGA Paper Positions</h1>
    <div class="summary">
      <span id="status" class="pill unknown">Status unknown</span>
      <span id="latest" class="stat">Latest metric: --</span>
      <span id="cost" class="stat">Net cash cost: --</span>
      <span id="count" class="stat">Open events: --</span>
    </div>
  </header>
  <main>
    <div class="tabs" role="tablist">
      <button class="tab active" data-tab="active" type="button">Active</button>
      <button class="tab" data-tab="resolved" type="button">Resolved</button>
    </div>
    <div id="error" class="error"></div>
    <section id="events"></section>
  </main>
  <script>
    const state = { tab: "active", data: null, openOrders: new Set(), refreshing: false };
    const eventsEl = document.getElementById("events");
    const errorEl = document.getElementById("error");

    document.querySelectorAll(".tab").forEach((button) => {
      button.addEventListener("click", () => {
        state.tab = button.dataset.tab;
        document.querySelectorAll(".tab").forEach((item) => {
          item.classList.toggle("active", item === button);
        });
        render();
      });
    });

    eventsEl.addEventListener("toggle", (event) => {
      const details = event.target.closest?.(".orders-card");
      if (!details || !details.dataset.eventId) return;
      if (details.open) {
        state.openOrders.add(details.dataset.eventId);
      } else {
        state.openOrders.delete(details.dataset.eventId);
      }
    }, true);

    function money(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "";
      return new Intl.NumberFormat("en-US", {
        style: "currency",
        currency: "USD",
        minimumFractionDigits: 2,
        maximumFractionDigits: 2
      }).format(Number(value));
    }

    function signedMoney(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "";
      const amount = money(Math.abs(Number(value)));
      return `${Number(value) > 0 ? "+" : Number(value) < 0 ? "-" : ""}${amount}`;
    }

    function pct(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "";
      const sign = Number(value) > 0 ? "+" : "";
      return `${sign}${(Number(value) * 100).toFixed(2)}%`;
    }

    function price(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "";
      return Number(value).toFixed(4);
    }

    function quantity(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "";
      return Number(value).toLocaleString("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2
      });
    }

    function temp(value, unit) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "";
      return `${Number(value).toFixed(1)}\u00b0${unit}`;
    }

    function valueClass(value) {
      if (value === null || value === undefined || Number.isNaN(Number(value))) return "neutral";
      if (Number(value) > 0) return "positive";
      if (Number(value) < 0) return "negative";
      return "neutral";
    }

    function htmlEscape(value) {
      return String(value ?? "").replace(/[&<>"']/g, (char) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        "\"": "&quot;",
        "'": "&#39;"
      }[char]));
    }

    function forecastText(event) {
      const forecast = event.morning_forecast;
      if (!forecast || forecast.forecast_mu === null) return "No stored forecast snapshot";
      const mu = temp(forecast.forecast_mu, event.unit_symbol);
      const sigma = temp(forecast.forecast_sigma, event.unit_symbol);
      const source = forecast.forecast_source || "unknown";
      const captured = forecast.captured_local || forecast.captured_at || "";
      const selection = forecast.selection || "earliest available";
      return `${mu} \u00b1 ${sigma} | ${source} | ${captured} | ${selection}`;
    }

    function observationText(event) {
      const obs = event.current_observation || {};
      const high = temp(obs.high, event.unit_symbol) || "--";
      const low = temp(obs.low, event.unit_symbol) || "--";
      return `High ${high} | Low ${low}`;
    }

    function resultText(event) {
      const result = event.result || {};
      if (result.status === "open") {
        return event.is_future ? "Open future event" : "Open current-day event";
      }
      if (result.resolved) {
        const observed = temp(result.observed_value, event.unit_symbol);
        const pnl = signedMoney(result.realized_pnl);
        const roi = pct(result.realized_roi);
        return `Resolved: ${htmlEscape(result.winner_bucket)} at ${observed}; PnL ${pnl}; ROI ${roi}`;
      }
      return `Unresolved: ${htmlEscape(result.reason || "No realized result stored")}`;
    }

    function renderOrders(event) {
      const groups = event.order_groups || [];
      const count = event.order_count ?? 0;
      const isOpen = state.openOrders.has(event.event_id);
      const lines = groups.length ? groups.map((group) => `
        <div class="order-line">
          <span class="order-time">${htmlEscape(group.time_et)}</span>
          <span class="order-fills">
            ${(group.fills || []).map((fill) => `
              <span class="fill-chip" title="${htmlEscape(fill.text)}">
                <span class="fill-side ${fill.side === "S" ? "sell" : "buy"}">${htmlEscape(fill.side)}</span>
                <span class="fill-bucket">${htmlEscape(fill.bucket)}</span>
                <span class="fill-size">${htmlEscape(fill.size)}</span>
                <span class="fill-price">@${htmlEscape(fill.price)}</span>
              </span>
            `).join("")}
          </span>
        </div>
      `).join("") : `<div class="order-line"><span class="order-time">--</span><span class="order-fills"><span class="fill-chip">No paper order executions found.</span></span></div>`;
      return `
        <details class="orders-card" data-event-id="${htmlEscape(event.event_id)}" ${isOpen ? "open" : ""}>
          <summary>
            <span>Order timestamps and execution prices</span>
            <span class="orders-count">${count} fills</span>
          </summary>
          <div class="order-lines">${lines}</div>
        </details>
      `;
    }

    function renderEvent(event) {
      const rows = event.positions.map((position) => `
        <tr>
          <td>
            <strong>${htmlEscape(position.bucket)}</strong>
            <div class="muted">${htmlEscape(position.roles)}</div>
          </td>
          <td>${quantity(position.shares)}</td>
          <td>${price(position.avg_price)}</td>
          <td>${money(position.cost)}</td>
          <td class="${valueClass(position.if_wins_pnl)}">${signedMoney(position.if_wins_pnl)}</td>
          <td class="${valueClass(position.roi)}">${pct(position.roi)}</td>
        </tr>
      `).join("");
      const latestMetric = event.latest_metric?.captured_local || event.latest_metric?.captured_at || "--";
      const result = event.result || {};
      const resultClass = result.resolved ? "resolved" : result.status === "open" ? "neutral" : "unresolved";
      return `
        <article class="event-card">
          <div class="event-head">
            <div class="event-title">
              <h2>${htmlEscape(event.display_title)}</h2>
              <div class="event-id">${htmlEscape(event.event_id)}</div>
            </div>
            <div class="event-cost">
              Net cash cost
              <strong>${money(event.event_total_cost)}</strong>
            </div>
          </div>
          <div class="event-meta">
            <div class="meta-cell">
              <span>Morning forecast used by strategy</span>
              <strong>${forecastText(event)}</strong>
            </div>
            <div class="meta-cell">
              <span>Current observed high/low</span>
              <strong>${observationText(event)}</strong>
            </div>
            <div class="meta-cell">
              <span>${htmlEscape(event.forecast_source || "source unknown")} | ${htmlEscape(event.market_data_mode || "mode unknown")} | latest ${htmlEscape(latestMetric)}</span>
              <strong class="${resultClass}">${resultText(event)}</strong>
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Bucket</th>
                  <th>Shares</th>
                  <th>Avg Price</th>
                  <th>Cost</th>
                  <th>If Wins PnL</th>
                  <th>ROI</th>
                </tr>
              </thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
          ${renderOrders(event)}
        </article>
      `;
    }

    function render() {
      if (!state.data) return;
      const health = state.data.health || {};
      const summary = state.data.summary || {};
      document.getElementById("status").className = `pill ${health.status || "unknown"}`;
      document.getElementById("status").textContent = `Daemon ${health.status || "unknown"}`;
      document.getElementById("latest").textContent = `Latest metric: ${health.latest_metric_at || "--"}`;
      document.getElementById("cost").textContent =
        `Net cash cost: ${money(summary.total_net_cash_cost)}`;
      document.getElementById("count").textContent =
        `Active events: ${summary.active_event_positions ?? "--"}`;

      const events = state.data.tabs?.[state.tab] || [];
      if (!events.length) {
        eventsEl.innerHTML = `<div class="empty">No ${state.tab} positions found.</div>`;
        return;
      }
      eventsEl.innerHTML = events.map(renderEvent).join("");
    }

    async function refresh() {
      if (state.refreshing) return;
      state.refreshing = true;
      try {
        const response = await fetch("/api/positions", { cache: "no-store" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        state.data = await response.json();
        errorEl.style.display = "none";
        render();
      } catch (error) {
        errorEl.textContent = `Dashboard refresh failed: ${error.message}`;
        errorEl.style.display = "block";
      } finally {
        state.refreshing = false;
      }
    }

    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    server: "DashboardServer"

    def log_message(self, format: str, *args: Any) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{timestamp}] {self.address_string()} {format % args}")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.write_bytes(HTTPStatus.OK, HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/api/positions":
            query = parse_qs(parsed.query)
            today_override = None
            if "today" in query:
                today_override = parse_date(query["today"][0])
            self.write_json(HTTPStatus.OK, self.server.provider.snapshot(today_override))
            return
        if parsed.path == "/api/health":
            with connect_read_only(self.server.provider.db_path) as conn:
                self.write_json(HTTPStatus.OK, daemon_health(conn, self.server.provider.metrics_path))
            return
        self.write_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def write_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.write_bytes(status, body, "application/json; charset=utf-8")

    def write_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status.value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class DashboardServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        provider: PositionProvider,
    ) -> None:
        super().__init__(server_address, DashboardHandler)
        self.provider = provider


def main() -> None:
    args = parse_args()
    provider = PositionProvider(
        db_path=Path(args.db_path),
        config_path=Path(args.config_path),
        metrics_path=Path(args.metrics_path),
    )
    server = DashboardServer((args.host, args.port), provider)
    print(f"AGA paper positions dashboard listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
