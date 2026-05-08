from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from codex_polyweather_aga.config import AppConfig, BucketConfig, EventConfig, RuntimeConfig
from codex_polyweather_aga.models import CalibrationState, ForecastSnapshot, GaussianForecast
from codex_polyweather_aga.shared_weather import publish_shared_forecast


def _event() -> EventConfig:
    return EventConfig(
        event_id="highest-temperature-in-london-on-may-6-2026",
        title="Highest temperature in London on May 6?",
        polymarket_slug="highest-temperature-in-london-on-may-6",
        station_icao="EGLC",
        latitude=51.505,
        longitude=0.055,
        timezone="Europe/London",
        unit="celsius",
        target_metric="temperature_max",
        settlement_date=date(2026, 5, 6),
        reviewed=True,
        yes_tokens=[BucketConfig(label="18C", lower=17.5, upper=18.5, token_id="tok")],
    )


def test_publish_shared_forecast_writes_json_jsonl_and_sqlite(tmp_path: Path) -> None:
    event = _event()
    config = AppConfig(
        runtime=RuntimeConfig(
            shared_forecast_json_path=tmp_path / "latest_forecasts.json",
            shared_forecast_jsonl_path=tmp_path / "forecast_updates.jsonl",
            shared_forecast_sqlite_path=tmp_path / "weather_forecasts.sqlite",
        ),
        events=[event],
    )
    snapshot = ForecastSnapshot(
        event_id=event.event_id,
        as_of=datetime(2026, 5, 6, 12, tzinfo=UTC),
        target_date="2026-05-06",
        ensemble_values=(16.0, 18.0, 20.0),
        ensemble_mean=18.0,
        ensemble_variance=8.0 / 3.0,
    )
    forecast = GaussianForecast(
        event_id=event.event_id,
        mu=18.25,
        sigma=2.2,
        ensemble_mean=18.0,
        ensemble_variance=8.0 / 3.0,
        calibration=CalibrationState(event_id=event.event_id),
    )

    publish_shared_forecast(
        config=config,
        event=event,
        snapshot=snapshot,
        forecast=forecast,
        forecast_source="xweather",
        forecast_error=None,
        current_high=17.0,
        current_low=12.0,
        nowcast_remaining_hours=4.5,
        new_buys_allowed=True,
        new_buy_block_reason=None,
    )

    latest = json.loads(config.runtime.shared_forecast_json_path.read_text(encoding="utf-8"))
    assert latest["schema_version"] == 1
    assert len(latest["events"]) == 1
    assert latest["events"][0]["city"] == "London"
    assert latest["events"][0]["emos_mu"] == pytest.approx(18.25)

    updates = config.runtime.shared_forecast_jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(updates) == 1
    assert json.loads(updates[0])["forecast_source"] == "xweather"

    conn = sqlite3.connect(config.runtime.shared_forecast_sqlite_path)
    try:
        row = conn.execute(
            "SELECT city, forecast_source, emos_mu, payload_json FROM latest_forecasts"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == "London"
    assert row[1] == "xweather"
    assert row[2] == pytest.approx(18.25)
    assert json.loads(row[3])["current_observed_high"] == pytest.approx(17.0)
