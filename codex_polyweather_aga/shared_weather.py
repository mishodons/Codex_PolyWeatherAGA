from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import AppConfig, EventConfig
from .models import ForecastSnapshot, GaussianForecast

SCHEMA_VERSION = 1
PRODUCER = "Codex_PolyWeatherAGA"


def publish_shared_forecast(
    *,
    config: AppConfig,
    event: EventConfig,
    snapshot: ForecastSnapshot,
    forecast: GaussianForecast,
    forecast_source: str,
    forecast_error: str | None,
    current_high: float | None,
    current_low: float | None,
    nowcast_remaining_hours: float,
    new_buys_allowed: bool,
    new_buy_block_reason: str | None,
) -> None:
    if not config.runtime.shared_forecast_enabled or config.runtime.offline_fixture:
        return
    payload = _forecast_payload(
        event=event,
        snapshot=snapshot,
        forecast=forecast,
        forecast_source=forecast_source,
        forecast_error=forecast_error,
        current_high=current_high,
        current_low=current_low,
        nowcast_remaining_hours=nowcast_remaining_hours,
        new_buys_allowed=new_buys_allowed,
        new_buy_block_reason=new_buy_block_reason,
    )
    _upsert_latest_json(config.runtime.shared_forecast_json_path, payload)
    _append_jsonl(config.runtime.shared_forecast_jsonl_path, payload)
    _upsert_sqlite(config.runtime.shared_forecast_sqlite_path, payload)


def _forecast_payload(
    *,
    event: EventConfig,
    snapshot: ForecastSnapshot,
    forecast: GaussianForecast,
    forecast_source: str,
    forecast_error: str | None,
    current_high: float | None,
    current_low: float | None,
    nowcast_remaining_hours: float,
    new_buys_allowed: bool,
    new_buy_block_reason: str | None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "producer": PRODUCER,
        "published_at": datetime.now(UTC).isoformat(),
        "event_id": event.event_id,
        "title": event.title,
        "city": _city_name(event),
        "polymarket_slug": event.polymarket_slug,
        "condition_id": event.condition_id,
        "station_icao": event.station_icao,
        "latitude": event.latitude,
        "longitude": event.longitude,
        "timezone": event.timezone,
        "unit": event.unit,
        "target_metric": event.target_metric,
        "settlement_date": event.settlement_date.isoformat(),
        "bucket_size": event.bucket_size,
        "forecast_source": forecast_source,
        "forecast_error": forecast_error,
        "forecast_as_of": snapshot.as_of.isoformat(),
        "forecast_target_date": snapshot.target_date,
        "ensemble_values": list(snapshot.ensemble_values),
        "ensemble_mean": snapshot.ensemble_mean,
        "ensemble_variance": snapshot.ensemble_variance,
        "emos_mu": forecast.mu,
        "emos_sigma": forecast.sigma,
        "current_observed_high": current_high,
        "current_observed_low": current_low,
        "nowcast_remaining_hours": nowcast_remaining_hours,
        "new_buys_allowed": new_buys_allowed,
        "new_buy_block_reason": new_buy_block_reason,
    }


def _city_name(event: EventConfig) -> str:
    title = event.title or event.event_id
    if " in " in title and " on " in title:
        return title.split(" in ", 1)[1].split(" on ", 1)[0]
    return event.event_id


def _upsert_latest_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_events: dict[str, dict[str, Any]] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for event_payload in raw.get("events", []):
                if isinstance(event_payload, dict) and isinstance(event_payload.get("event_id"), str):
                    existing_events[event_payload["event_id"]] = event_payload
        except json.JSONDecodeError:
            existing_events = {}
    existing_events[str(payload["event_id"])] = payload
    document = {
        "schema_version": SCHEMA_VERSION,
        "producer": PRODUCER,
        "updated_at": datetime.now(UTC).isoformat(),
        "events": sorted(existing_events.values(), key=lambda item: str(item["event_id"])),
    }
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


def _upsert_sqlite(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS latest_forecasts (
                event_id TEXT PRIMARY KEY,
                city TEXT NOT NULL,
                settlement_date TEXT NOT NULL,
                target_metric TEXT NOT NULL,
                unit TEXT NOT NULL,
                station_icao TEXT NOT NULL,
                forecast_source TEXT NOT NULL,
                published_at TEXT NOT NULL,
                forecast_as_of TEXT NOT NULL,
                emos_mu REAL NOT NULL,
                emos_sigma REAL NOT NULL,
                current_observed_high REAL,
                current_observed_low REAL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO latest_forecasts
            (event_id, city, settlement_date, target_metric, unit, station_icao,
             forecast_source, published_at, forecast_as_of, emos_mu, emos_sigma,
             current_observed_high, current_observed_low, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                city=excluded.city,
                settlement_date=excluded.settlement_date,
                target_metric=excluded.target_metric,
                unit=excluded.unit,
                station_icao=excluded.station_icao,
                forecast_source=excluded.forecast_source,
                published_at=excluded.published_at,
                forecast_as_of=excluded.forecast_as_of,
                emos_mu=excluded.emos_mu,
                emos_sigma=excluded.emos_sigma,
                current_observed_high=excluded.current_observed_high,
                current_observed_low=excluded.current_observed_low,
                payload_json=excluded.payload_json
            """,
            (
                payload["event_id"],
                payload["city"],
                payload["settlement_date"],
                payload["target_metric"],
                payload["unit"],
                payload["station_icao"],
                payload["forecast_source"],
                payload["published_at"],
                payload["forecast_as_of"],
                payload["emos_mu"],
                payload["emos_sigma"],
                payload["current_observed_high"],
                payload["current_observed_low"],
                json.dumps(payload, sort_keys=True),
            ),
        )
        conn.commit()
    finally:
        conn.close()
