from __future__ import annotations

from datetime import UTC, date, datetime
from math import isfinite
from pathlib import Path

import pytest

from codex_polyweather_aga.config import (
    AppConfig,
    BucketConfig,
    EventConfig,
    RuntimeConfig,
    WhaleStrategyConfig,
)
from codex_polyweather_aga.hybrid import build_hybrid_forecast
from codex_polyweather_aga.metrics import JsonlMetricsLogger
from codex_polyweather_aga.models import (
    CalibrationState,
    ForecastSnapshot,
    GaussianForecast,
    MetarObservation,
    OrderBookSnapshot,
    XWeatherDailyForecast,
)
from codex_polyweather_aga.nowcast import build_nowcast_state
from codex_polyweather_aga.scoring import score_temperature_buckets
from codex_polyweather_aga.service import poll_event
from codex_polyweather_aga.storage import Storage
from codex_polyweather_aga.taf import build_taf_signal
from codex_polyweather_aga.weather import parse_aviation_weather_taf, parse_xweather_daily_forecast


def _event(*, settlement_date: date = date(2026, 5, 5)) -> EventConfig:
    return EventConfig(
        event_id="poly-test",
        polymarket_slug="poly-test",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        timezone="America/New_York",
        unit="fahrenheit",
        target_metric="temperature_max",
        settlement_date=settlement_date,
        bankroll_usdc=1000.0,
        bucket_size=1.0,
        reviewed=True,
        strategy=WhaleStrategyConfig(
            central_min_confidence=0.0,
            min_confidence_adjusted_edge=0.0,
            min_edge=0.0,
            central_min_edge=0.0,
            adjacent_min_edge=0.0,
            tail_min_edge=0.0,
            max_cost_per_basket_usdc=10.0,
        ),
        yes_tokens=[
            BucketConfig(label="73F or below", upper=73.5, token_id="tok-low"),
            BucketConfig(label="74-75F", lower=73.5, upper=75.5, token_id="tok-mid"),
            BucketConfig(label="76F or higher", lower=75.5, token_id="tok-high"),
        ],
    )


def test_xweather_daily_parser_selects_event_local_date() -> None:
    payload = {
        "success": True,
        "response": [
            {
                "profile": {"tz": "America/New_York"},
                "periods": [
                    {
                        "dateTimeISO": "2026-05-05T00:30:00+00:00",
                        "maxTempF": 80.0,
                        "minTempF": 63.0,
                        "avgTempF": 71.0,
                    },
                    {
                        "dateTimeISO": "2026-05-05T05:00:00+00:00",
                        "maxTempF": 77.0,
                        "minTempF": 61.0,
                        "avgTempF": 69.0,
                        "humidity": 58,
                        "pop": 30,
                        "windDir": "NW",
                        "windDirDEG": 315,
                        "windSpeedMPH": 12,
                        "sky": 65,
                    },
                ],
            }
        ],
    }

    daily = parse_xweather_daily_forecast(payload, _event())

    assert daily is not None
    assert daily.target_date == "2026-05-05"
    assert daily.target_value == pytest.approx(77.0)
    assert daily.high == pytest.approx(77.0)
    assert daily.low == pytest.approx(61.0)
    assert daily.mean == pytest.approx(69.0)
    assert daily.precipitation_probability == pytest.approx(30.0)
    assert daily.wind_direction == "NW"
    assert daily.cloud_cover == pytest.approx(65.0)


def test_taf_parser_handles_change_markers_and_month_boundary() -> None:
    event = _event(settlement_date=date(2026, 5, 1))
    raw_taf = (
        "TAF KNYC 302300Z 0100/0206 06008KT P6SM SCT050 "
        "FM011500 09012KT P6SM SCT040 "
        "TEMPO 0116/0118 2SM TSRA BKN020 "
        "BECMG 0118/0120 18014KT P6SM BKN035 "
        "PROB30 TEMPO 0120/0121 4SM RA OVC030 "
        "PROB40 TEMPO 0121/0122 1SM TSRA OVC015"
    )

    signal = build_taf_signal(
        raw_taf=raw_taf,
        event=event,
        issue_time="2026-04-30T23:00:00Z",
    )

    assert signal is not None
    marker_types = {marker.marker_type for marker in signal.markers}
    assert {"FM", "TEMPO", "BECMG", "PROB30 TEMPO", "PROB40 TEMPO"} <= marker_types
    assert signal.suppression_level == "high"
    assert signal.disruption_level == "high"
    assert signal.wind_shift is True
    assert signal.low_ceiling_ft == 1500
    assert any(marker.start_local == "11:00" for marker in signal.markers)


def test_hybrid_emos_adjustments_are_bounded_and_probabilities_valid() -> None:
    event = _event()
    baseline = GaussianForecast(
        event_id=event.event_id,
        mu=75.0,
        sigma=2.0,
        ensemble_mean=75.0,
        ensemble_variance=4.0,
        calibration=CalibrationState(event_id=event.event_id),
    )
    nowcast_state = build_nowcast_state(
        event,
        current_high=74.0,
        observed_at=datetime(2026, 5, 5, 15, tzinfo=UTC),
        now=datetime(2026, 5, 5, 15, tzinfo=UTC),
    )
    daily = XWeatherDailyForecast(
        event_id=event.event_id,
        as_of=datetime.now(UTC),
        target_date=event.settlement_date.isoformat(),
        target_value=90.0,
        high=90.0,
        low=60.0,
        mean=75.0,
    )
    taf_signal = build_taf_signal(
        raw_taf=(
            "TAF KNYC 051130Z 0512/0612 18012KT P6SM SCT040 "
            "TEMPO 0516/0518 2SM TSRA BKN020"
        ),
        event=event,
        issue_time="2026-05-05T11:30:00Z",
    )

    hybrid = build_hybrid_forecast(
        baseline=baseline,
        event=event,
        nowcast_state=nowcast_state,
        xweather_daily=daily,
        taf_signal=taf_signal,
        now=datetime(2026, 5, 5, 16, tzinfo=UTC),
    )
    order_books = {
        bucket.token_id: OrderBookSnapshot(
            token_id=bucket.token_id,
            captured_at=datetime.now(UTC),
            best_bid=0.01,
            best_ask=0.02,
        )
        for bucket in event.buckets
    }
    scores = score_temperature_buckets(
        event=event,
        forecast=hybrid.forecast,
        nowcast_state=nowcast_state,
        order_books=order_books,
    )

    assert abs(hybrid.forecast.mu - baseline.mu) <= 2.0
    assert hybrid.forecast.sigma >= 0.1
    assert isfinite(hybrid.forecast.sigma)
    assert all(0.0 <= score.model_probability <= 1.0 for score in scores)
    assert sum(score.raw_probability for score in scores) == pytest.approx(1.0, abs=1e-6)


class DailyForecastClient:
    source_name = "xweather"

    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        return ForecastSnapshot(
            event_id=event.event_id,
            as_of=datetime.now(UTC),
            target_date=event.settlement_date.isoformat(),
            ensemble_values=(72.0, 74.0, 76.0),
            ensemble_mean=74.0,
            ensemble_variance=8.0 / 3.0,
        )

    async def fetch_daily_forecast(self, event: EventConfig) -> XWeatherDailyForecast:
        return XWeatherDailyForecast(
            event_id=event.event_id,
            as_of=datetime.now(UTC),
            target_date=event.settlement_date.isoformat(),
            target_value=76.0,
            high=76.0,
            low=60.0,
            mean=68.0,
        )


class TafMetarClient:
    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation:
        return (await self.fetch_recent_metars(event))[0]

    async def fetch_recent_metars(self, event: EventConfig) -> list[MetarObservation]:
        return [
            MetarObservation(
                station_icao=event.station_icao,
                observed_at=datetime.now(UTC),
                temperature=74.0,
                raw_text=f"{event.station_icao} METAR",
            )
        ]

    async def fetch_taf(self, event: EventConfig):
        return parse_aviation_weather_taf(
            [
                {
                    "rawTAF": (
                        "TAF KNYC 051130Z 0512/0612 18012KT P6SM SCT040 "
                        "TEMPO 0516/0518 2SM TSRA BKN020"
                    ),
                    "issueTime": "2026-05-05T11:30:00Z",
                }
            ],
            event,
        )


class StaticMarketClient:
    async def search(self, query: str, *, limit: int = 10) -> object:
        return {"query": query, "limit": limit}

    async def simplified_markets(self, slug: str) -> object:
        return {"slug": slug}

    async def order_book(self, token_id: str) -> OrderBookSnapshot:
        return OrderBookSnapshot(
            token_id=token_id,
            captured_at=datetime.now(UTC),
            best_bid=0.01,
            best_ask=0.02,
        )


@pytest.mark.asyncio
async def test_shadow_benchmark_writes_isolated_tables(tmp_path: Path) -> None:
    event = _event(settlement_date=datetime.now(UTC).date())
    db_path = tmp_path / "data" / "codex_polyweather_aga.sqlite"
    config = AppConfig(
        runtime=RuntimeConfig(
            db_path=db_path,
            metrics_path=tmp_path / "logs" / "polyweather_metrics.jsonl",
            shared_forecast_enabled=False,
        ),
        events=[event],
    )
    storage = Storage(config.runtime.db_path)
    metrics = JsonlMetricsLogger(config.runtime.metrics_path)
    try:
        summary = await poll_event(
            event=event,
            config=config,
            forecast_client=DailyForecastClient(),
            metar_client=TafMetarClient(),
            market_client=StaticMarketClient(),
            storage=storage,
            metrics=metrics,
        )
        report = storage.benchmark_report()
    finally:
        storage.close()

    assert "Codex_AGA" not in str(config.runtime.db_path)
    assert summary.scored_bucket_count == 3
    assert report["bucket_probability_comparisons"]
    assert report["component_snapshots"]
    assert report["taf_reports"] == 1
    assert config.runtime.metrics_path.exists()
