from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from codex_polyweather_aga import gamma
from codex_polyweather_aga.config import BucketConfig, EventConfig
from codex_polyweather_aga.gamma import (
    _resolve_station_metadata,
    _unit_from_markets_or_description,
    parse_temperature_bucket_bounds,
)
from codex_polyweather_aga.models import ForecastSnapshot, MetarObservation, OrderBookSnapshot
from codex_polyweather_aga.polymarket import parse_order_book
from codex_polyweather_aga.realtime import CachedForecastClient, CachedMetarClient, parse_market_channel_messages
from codex_polyweather_aga.weather import (
    parse_aviation_weather_metar,
    parse_aviation_weather_metars,
    parse_open_meteo_ensemble,
    parse_xweather_forecast,
)


def event() -> EventConfig:
    return EventConfig(
        event_id="evt",
        polymarket_slug="slug",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        timezone="America/New_York",
        unit="fahrenheit",
        settlement_date=date(2026, 5, 5),
        reviewed=True,
        yes_tokens=[BucketConfig(label=">= 76F", lower=75.5, token_id="tok")],
    )


def test_open_meteo_parser_collects_temperature_members() -> None:
    payload = {
        "hourly": {
            "time": ["2026-05-05T00:00", "2026-05-05T01:00", "2026-05-06T00:00"],
            "temperature_2m": [20.0, 21.0, 22.0],
            "temperature_2m_member01": [19.0, 20.0, 23.0],
        }
    }
    values = parse_open_meteo_ensemble(payload, event())
    assert values == pytest.approx([69.8, 68.0])


def test_xweather_parser_builds_pseudo_ensemble_from_hourly_forecast() -> None:
    payload = {
        "success": True,
        "response": [
            {
                "profile": {"tz": "America/New_York"},
                "periods": [
                    {"dateTimeISO": "2026-05-05T10:00:00-04:00", "tempF": 70.0},
                    {"dateTimeISO": "2026-05-05T14:00:00-04:00", "tempF": 76.0},
                    {"dateTimeISO": "2026-05-05T18:00:00-04:00", "tempF": 74.0},
                    {"dateTimeISO": "2026-05-06T10:00:00-04:00", "tempF": 80.0},
                ],
            }
        ],
    }

    values = parse_xweather_forecast(payload, event())

    assert values == pytest.approx([72.0, 76.0, 80.0])


def test_xweather_parser_uses_daily_min_field_when_hourly_temp_absent() -> None:
    low_event = event().model_copy(
        update={
            "target_metric": "temperature_min",
            "yes_tokens": [BucketConfig(label="<= 60F", upper=60.5, token_id="tok")],
        }
    )
    payload = {
        "success": True,
        "response": [
            {
                "periods": [
                    {
                        "dateTimeISO": "2026-05-05T00:00:00-04:00",
                        "minTempF": 64.0,
                    }
                ],
            }
        ],
    }

    values = parse_xweather_forecast(payload, low_event)

    assert values == pytest.approx([60.0, 64.0, 68.0])


def test_aviation_weather_no_data_returns_none() -> None:
    assert parse_aviation_weather_metar(None, event()) is None
    assert parse_aviation_weather_metar([], event()) is None


def test_aviation_weather_parser_converts_temp_to_event_unit() -> None:
    observation = parse_aviation_weather_metar(
        [{"temp": 20.0, "obsTime": "2026-05-05T12:00:00Z", "rawOb": "KNYC METAR"}],
        event(),
    )
    assert observation is not None
    assert observation.temperature == pytest.approx(68.0)
    assert observation.station_icao == "KNYC"


def test_aviation_weather_parser_accepts_epoch_obs_time() -> None:
    observation = parse_aviation_weather_metar(
        [{"temp": 20.0, "obsTime": "1777999860", "rawOb": "KNYC METAR"}],
        event(),
    )
    assert observation is not None
    assert observation.observed_at.tzinfo is not None


def test_aviation_weather_parser_returns_recent_rows_sorted_latest_first() -> None:
    observations = parse_aviation_weather_metars(
        [
            {"temp": 20.0, "obsTime": "2026-05-05T12:00:00Z", "rawOb": "KNYC 12Z"},
            {"temp": 22.0, "obsTime": "2026-05-05T13:00:00Z", "rawOb": "KNYC 13Z"},
        ],
        event(),
    )
    assert [observation.raw_text for observation in observations] == ["KNYC 13Z", "KNYC 12Z"]
    assert max(observation.temperature for observation in observations) == pytest.approx(71.6)


def test_polymarket_orderbook_parser_uses_best_ask() -> None:
    book = parse_order_book(
        {"asset_id": "tok", "bids": [{"price": "0.009"}], "asks": [{"price": "0.012"}]},
        token_id="tok",
    )
    assert book.best_bid == pytest.approx(0.009)
    assert book.best_ask == pytest.approx(0.012)
    assert book.executable_yes_price == pytest.approx(0.012)


def test_clob_market_channel_book_event_parses_realtime_top_of_book() -> None:
    snapshots = parse_market_channel_messages(
        {
            "event_type": "book",
            "asset_id": "tok",
            "bids": [{"price": "0.010"}],
            "asks": [{"price": "0.014"}],
        }
    )
    assert len(snapshots) == 1
    assert snapshots[0].token_id == "tok"
    assert snapshots[0].best_bid == pytest.approx(0.010)
    assert snapshots[0].best_ask == pytest.approx(0.014)


def test_clob_market_channel_price_change_updates_existing_snapshot() -> None:
    previous = {
        "tok": OrderBookSnapshot(
            token_id="tok",
            captured_at=datetime.now(UTC),
            best_bid=0.01,
            best_ask=0.015,
        )
    }
    snapshots = parse_market_channel_messages(
        {
            "event_type": "price_change",
            "changes": [{"asset_id": "tok", "best_bid": "0.011", "best_ask": "0.013"}],
        },
        previous=previous,
    )
    assert len(snapshots) == 1
    assert snapshots[0].best_bid == pytest.approx(0.011)
    assert snapshots[0].best_ask == pytest.approx(0.013)


def test_clob_market_channel_level_change_does_not_invent_best_ask() -> None:
    snapshots = parse_market_channel_messages(
        {
            "event_type": "price_change",
            "changes": [{"asset_id": "tok", "side": "SELL", "price": "0.012"}],
        }
    )
    assert len(snapshots) == 1
    assert snapshots[0].best_ask is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("71°F or below", (None, 71.5)),
        ("76-77°F", (75.5, 77.5)),
        ("90°F or higher", (89.5, None)),
    ],
)
def test_gamma_bucket_label_parser_matches_whole_degree_settlement(
    label: str,
    expected: tuple[float | None, float | None],
) -> None:
    assert parse_temperature_bucket_bounds(label) == expected


def test_gamma_unit_detection_trusts_bucket_labels_before_description() -> None:
    markets = [{"groupItemTitle": "76-77°F"}]

    assert _unit_from_markets_or_description(markets, "Settles in degrees Celsius") == "fahrenheit"


def test_gamma_unit_detection_supports_celsius_bucket_labels() -> None:
    markets = [{"groupItemTitle": "24°C"}]

    assert _unit_from_markets_or_description(markets, "Temperature market") == "celsius"


def test_gamma_render_config_enables_new_date_auto_start() -> None:
    rendered = gamma.render_real_config([event()])

    assert "auto_discover_events_enabled = true" in rendered
    assert "auto_discover_interval_seconds = 60" in rendered
    assert "off_window_new_position_scale = 1.0" in rendered
    assert "trade_window_start_hour = 0" in rendered
    assert "trade_window_end_hour = 23" in rendered


class FakeRateLimitError(Exception):
    status = 429


class StationInfoFetcher:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch_json(self, method: str, url: str, **kwargs: object) -> object:
        self.calls += 1
        if url == gamma.AVIATION_WEATHER_STATIONINFO_URL and self.calls == 1:
            raise FakeRateLimitError()
        if url == gamma.AVIATION_WEATHER_STATIONINFO_URL:
            return [{"icaoId": "KSEA", "lat": 47.45, "lon": -122.31}]
        return {"timezone": "America/Los_Angeles"}


async def test_station_metadata_retries_rate_limits_and_uses_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gamma, "STATIONINFO_RETRY_DELAYS_SECONDS", (0.0,))
    fetcher = StationInfoFetcher()
    cache = {}

    first = await _resolve_station_metadata(fetcher, "ksea", station_cache=cache)
    second = await _resolve_station_metadata(fetcher, "KSEA", station_cache=cache)

    assert first == second
    assert first.timezone == "America/Los_Angeles"
    assert fetcher.calls == 3


class CountingMetarProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch_latest_metar(self, source_event: EventConfig) -> MetarObservation | None:
        observations = await self.fetch_recent_metars(source_event)
        return observations[0] if observations else None

    async def fetch_recent_metars(self, source_event: EventConfig) -> list[MetarObservation]:
        self.calls += 1
        return [
            MetarObservation(
                station_icao=source_event.station_icao,
                observed_at=datetime.now(UTC),
                temperature=72.0,
                raw_text="KNYC METAR",
            )
        ]


async def test_cached_metar_client_reuses_station_stream_across_events() -> None:
    provider = CountingMetarProvider()
    client = CachedMetarClient(provider, ttl_seconds=300)
    first_event = event()
    second_event = first_event.model_copy(
        update={"event_id": "evt-2", "settlement_date": date(2026, 5, 6)}
    )

    await client.fetch_recent_metars(first_event)
    await client.fetch_recent_metars(second_event)

    assert provider.calls == 1


class FailingForecastProvider:
    source_name = "xweather"

    def __init__(self) -> None:
        self.calls = 0

    async def fetch_forecast(self, source_event: EventConfig) -> ForecastSnapshot:
        self.calls += 1
        raise ValueError(f"rate limited {source_event.event_id}")


async def test_cached_forecast_client_caches_recent_failures() -> None:
    provider = FailingForecastProvider()
    client = CachedForecastClient(
        provider,
        ttl_seconds=300,
        min_request_spacing_seconds=0.0,
        failure_ttl_seconds=300,
    )

    with pytest.raises(ValueError):
        await client.fetch_forecast(event())
    with pytest.raises(RuntimeError):
        await client.fetch_forecast(event())

    assert provider.calls == 1
    assert client.source_name == "xweather"
