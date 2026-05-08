from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from codex_polyweather_aga.config import BucketConfig, EventConfig, WhaleStrategyConfig, load_config
from codex_polyweather_aga.metrics import JsonlMetricsLogger
from codex_polyweather_aga.models import ForecastSnapshot, MetarObservation, OrderBookSnapshot
from codex_polyweather_aga.service import (
    _condition_forecast_on_observation,
    _daemon_wait_seconds,
    _should_skip_past_event,
    poll_event,
    poll_once,
)
from codex_polyweather_aga.storage import Storage


@pytest.mark.asyncio
async def test_poll_once_fixture_writes_paper_orders(tmp_path: Path) -> None:
    config_path = Path("config/events.example.toml")
    config = load_config(config_path)
    config.runtime.db_path = tmp_path / "codex_polyweather_aga.sqlite"
    config.runtime.metrics_path = tmp_path / "metrics.jsonl"

    summaries = await poll_once(config)

    assert {summary.event_id for summary in summaries} == {
        "nyc-demo-2026-05-05",
        "miami-demo-2026-05-05",
        "chicago-demo-2026-05-05",
    }
    assert any(summary.grid_capital_outlay > 0.0 for summary in summaries)
    storage = Storage(config.runtime.db_path)
    try:
        report = storage.report()
    finally:
        storage.close()
    assert len(report["orders"]) >= 1
    assert sum(row["order_count"] for row in report["orders"]) >= 1
    assert len(report["bucket_scores"]) == 3
    assert all(row["score_count"] >= 1 for row in report["bucket_scores"])
    assert sum(row["buy_candidate_count"] for row in report["bucket_scores"]) >= 1
    assert config.runtime.metrics_path.exists()


class FailingForecastClient:
    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        raise RuntimeError(f"open meteo down for {event.event_id}")


class DirectMetarClient:
    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation:
        return (await self.fetch_recent_metars(event))[0]

    async def fetch_recent_metars(self, event: EventConfig) -> list[MetarObservation]:
        return [
            MetarObservation(
                station_icao=event.station_icao,
                observed_at=datetime.now(UTC),
                temperature=72.0,
                raw_text=f"{event.station_icao} direct METAR",
            )
        ]


class StaticMarketClient:
    async def search(self, query: str, *, limit: int = 10) -> object:
        return {"query": query, "limit": limit}

    async def simplified_markets(self, slug: str) -> object:
        return {"slug": slug}

    async def order_book(self, token_id: str) -> OrderBookSnapshot:
        return OrderBookSnapshot(
            token_id=token_id,
            captured_at=datetime.now(UTC),
            best_bid=0.004,
            best_ask=0.01,
        )


def test_past_events_are_skipped_only_outside_fixture_mode() -> None:
    utc_today = datetime.now(UTC).date()
    evt = EventConfig(
        event_id="past-event",
        polymarket_slug="past",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        unit="fahrenheit",
        settlement_date=utc_today - timedelta(days=1),
        reviewed=True,
        yes_tokens=[BucketConfig(label="70F or higher", lower=69.5, token_id="tok")],
    )
    live_config = load_config("config/events.smoke.toml")
    live_config.runtime.offline_fixture = False
    fixture_config = load_config("config/events.smoke.toml")
    fixture_config.runtime.offline_fixture = True

    assert _should_skip_past_event(live_config, evt) is True
    assert _should_skip_past_event(fixture_config, evt) is False


def test_auto_discovery_shortens_daemon_wait_and_full_size_default() -> None:
    config = load_config("config/events.smoke.toml")
    config.runtime.offline_fixture = False
    config.runtime.auto_discover_events_enabled = True
    config.runtime.auto_discover_interval_seconds = 60

    assert _daemon_wait_seconds(config, 300) == pytest.approx(60.0)
    assert WhaleStrategyConfig().off_window_new_position_scale == pytest.approx(1.0)
    assert WhaleStrategyConfig().trade_window_start_hour == 0
    assert WhaleStrategyConfig().trade_window_end_hour == 23


def test_condition_forecast_on_observation_clamps_same_day_high() -> None:
    utc_today = datetime.now(UTC).date()
    evt = EventConfig(
        event_id="condition-high",
        polymarket_slug="condition-high",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        unit="fahrenheit",
        target_metric="temperature_max",
        settlement_date=utc_today,
        reviewed=True,
        yes_tokens=[BucketConfig(label="75F or higher", lower=74.5, token_id="tok")],
    )
    snapshot = ForecastSnapshot(
        event_id=evt.event_id,
        as_of=datetime.now(UTC),
        target_date=evt.settlement_date.isoformat(),
        ensemble_values=(68.0, 72.0, 80.0),
        ensemble_mean=220.0 / 3.0,
        ensemble_variance=24.8888888889,
    )

    conditioned = _condition_forecast_on_observation(
        snapshot,
        event=evt,
        current_high=76.0,
        current_low=None,
    )

    assert conditioned.ensemble_values == pytest.approx((76.0, 76.0, 80.0))
    assert conditioned.ensemble_mean == pytest.approx(232.0 / 3.0)


def test_condition_forecast_on_observation_clamps_same_day_low() -> None:
    utc_today = datetime.now(UTC).date()
    evt = EventConfig(
        event_id="condition-low",
        polymarket_slug="condition-low",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        unit="fahrenheit",
        target_metric="temperature_min",
        settlement_date=utc_today,
        reviewed=True,
        yes_tokens=[BucketConfig(label="65F or below", upper=65.5, token_id="tok")],
    )
    snapshot = ForecastSnapshot(
        event_id=evt.event_id,
        as_of=datetime.now(UTC),
        target_date=evt.settlement_date.isoformat(),
        ensemble_values=(60.0, 66.0, 70.0),
        ensemble_mean=196.0 / 3.0,
        ensemble_variance=16.8888888889,
    )

    conditioned = _condition_forecast_on_observation(
        snapshot,
        event=evt,
        current_high=None,
        current_low=64.0,
    )

    assert conditioned.ensemble_values == pytest.approx((60.0, 64.0, 64.0))
    assert conditioned.ensemble_mean == pytest.approx(188.0 / 3.0)


@pytest.mark.asyncio
async def test_poll_event_uses_metar_nowcast_fallback_when_forecast_fails(
    tmp_path: Path,
) -> None:
    utc_today = datetime.now(UTC).date()
    evt = EventConfig(
        event_id="fallback-event",
        polymarket_slug="fallback",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        timezone="UTC",
        unit="fahrenheit",
        target_metric="temperature_max",
        settlement_date=utc_today,
        bankroll_usdc=1000.0,
        reviewed=True,
        strategy=WhaleStrategyConfig(
            central_min_confidence=0.0,
            min_confidence_adjusted_edge=0.0,
            max_cost_per_basket_usdc=5.0,
        ),
        yes_tokens=[
            BucketConfig(label="70-71F", lower=69.5, upper=71.5, token_id="tok-70"),
            BucketConfig(label="72-73F", lower=71.5, upper=73.5, token_id="tok-72"),
            BucketConfig(label="74-75F", lower=73.5, upper=75.5, token_id="tok-74"),
        ],
    )
    storage = Storage(tmp_path / "fallback.sqlite")
    metrics = JsonlMetricsLogger(tmp_path / "metrics.jsonl")
    try:
        summary = await poll_event(
            event=evt,
            forecast_client=FailingForecastClient(),
            metar_client=DirectMetarClient(),
            market_client=StaticMarketClient(),
            storage=storage,
            metrics=metrics,
        )
        report = storage.report()
    finally:
        storage.close()

    assert summary.scored_bucket_count == 3
    assert summary.selected_count >= 1
    assert report["bucket_scores"][0]["score_count"] == 3
    assert report["orders"][0]["order_count"] >= 1
    payload = json.loads(metrics.path.read_text(encoding="utf-8").splitlines()[-1])
    assert payload["forecast_source"] == "metar_nowcast_fallback"
    assert payload["new_buys_allowed"] is True
    assert "open meteo down" in payload["forecast_error"]


@pytest.mark.asyncio
async def test_metar_fallback_blocks_new_buys_for_future_markets(tmp_path: Path) -> None:
    utc_today = datetime.now(UTC).date()
    evt = EventConfig(
        event_id="future-fallback-event",
        polymarket_slug="future-fallback",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        timezone="UTC",
        unit="fahrenheit",
        target_metric="temperature_max",
        settlement_date=utc_today + timedelta(days=1),
        bankroll_usdc=1000.0,
        reviewed=True,
        strategy=WhaleStrategyConfig(
            central_min_confidence=0.0,
            min_confidence_adjusted_edge=0.0,
            max_cost_per_basket_usdc=5.0,
        ),
        yes_tokens=[
            BucketConfig(label="70-71F", lower=69.5, upper=71.5, token_id="tok-70"),
            BucketConfig(label="72-73F", lower=71.5, upper=73.5, token_id="tok-72"),
            BucketConfig(label="74-75F", lower=73.5, upper=75.5, token_id="tok-74"),
        ],
    )
    storage = Storage(tmp_path / "future-fallback.sqlite")
    metrics = JsonlMetricsLogger(tmp_path / "future-metrics.jsonl")
    try:
        summary = await poll_event(
            event=evt,
            forecast_client=FailingForecastClient(),
            metar_client=DirectMetarClient(),
            market_client=StaticMarketClient(),
            storage=storage,
            metrics=metrics,
        )
        report = storage.report()
    finally:
        storage.close()

    assert summary.scored_bucket_count == 3
    assert summary.selected_count == 0
    assert report["orders"] == []
    assert report["bucket_scores"][0]["buy_candidate_count"] >= 1
    payload = json.loads(metrics.path.read_text(encoding="utf-8").splitlines()[-1])
    assert payload["forecast_source"] == "metar_nowcast_fallback"
    assert payload["new_buys_allowed"] is False
    assert "real forecast unavailable" in payload["new_buy_block_reason"]
