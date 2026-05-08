from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import BucketConfig, EventConfig
from .http import JsonFetcher
from .models import TargetMetric, TemperatureUnit

GAMMA_EVENT_BY_SLUG_URL = "https://gamma-api.polymarket.com/events/slug/{slug}"
GAMMA_PUBLIC_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
AVIATION_WEATHER_STATIONINFO_URL = "https://aviationweather.gov/api/data/stationinfo"
OPEN_METEO_TIMEZONE_URL = "https://api.open-meteo.com/v1/forecast"
STATIONINFO_RETRY_DELAYS_SECONDS = (1.0, 2.0, 4.0)

_NUMBER_RE = re.compile(r"(?<!\d)-?\d+(?:\.\d+)?")
_FAHRENHEIT_RE = re.compile(r"(?:°|Â°|º)\s*f\b|\bdegrees?\s+fahrenheit\b", re.IGNORECASE)
_CELSIUS_RE = re.compile(r"(?:°|Â°|º)\s*c\b|\bdegrees?\s+celsius\b", re.IGNORECASE)
_SLUG_DATE_RE = re.compile(r"-on-([a-z]+)-(\d{1,2})-(\d{4})$")
_MONTHS = {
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


@dataclass(frozen=True)
class RealEventSeed:
    event_id: str
    slug: str
    station_icao: str
    latitude: float
    longitude: float
    timezone: str
    settlement_date: date
    title: str | None = None
    unit: TemperatureUnit = "fahrenheit"
    target_metric: TargetMetric = "temperature_max"
    bankroll_usdc: float = 1_000.0
    station_bias_offset: float = 0.0
    settlement_bias_offset: float = 0.0
    public_forecast_offset: float = 0.0
    alternate_model_offsets: tuple[float, ...] = ()


@dataclass(frozen=True)
class StationMetadata:
    station_icao: str
    latitude: float
    longitude: float
    timezone: str


DEFAULT_REAL_EVENT_SEEDS = (
    RealEventSeed(
        event_id="nyc-real-2026-05-05",
        slug="highest-temperature-in-nyc-on-may-5-2026",
        station_icao="KLGA",
        latitude=40.7769,
        longitude=-73.8740,
        timezone="America/New_York",
        settlement_date=date(2026, 5, 5),
        station_bias_offset=0.2,
    ),
    RealEventSeed(
        event_id="miami-real-2026-05-05",
        slug="lowest-temperature-in-miami-on-may-5-2026",
        station_icao="KMIA",
        latitude=25.7959,
        longitude=-80.2870,
        timezone="America/New_York",
        settlement_date=date(2026, 5, 5),
        target_metric="temperature_min",
        station_bias_offset=0.1,
    ),
    RealEventSeed(
        event_id="chicago-real-2026-05-05",
        slug="highest-temperature-in-chicago-on-may-5-2026",
        station_icao="KORD",
        latitude=41.9742,
        longitude=-87.9073,
        timezone="America/Chicago",
        settlement_date=date(2026, 5, 5),
        station_bias_offset=0.1,
    ),
)


def parse_temperature_bucket_bounds(label: str) -> tuple[float | None, float | None]:
    numbers = [float(match.group(0)) for match in _NUMBER_RE.finditer(label.replace(",", ""))]
    if not numbers:
        raise ValueError(f"could not parse temperature bucket label: {label}")

    normalized = label.lower()
    if len(numbers) >= 2:
        lower_value = min(numbers[0], numbers[1])
        upper_value = max(numbers[0], numbers[1])
        return lower_value - 0.5, upper_value + 0.5
    value = numbers[0]
    if any(token in normalized for token in ("below", "under", "less", "lower")):
        return None, value + 0.5
    if any(token in normalized for token in ("higher", "above", "over", "greater")):
        return value - 0.5, None
    return value - 0.5, value + 0.5


def _decode_json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return decoded if isinstance(decoded, list) else []
    return []


async def _fetch_event_payload(fetcher: JsonFetcher, slug: str) -> dict[str, Any]:
    payload = await fetcher.fetch_json(
        "GET",
        GAMMA_EVENT_BY_SLUG_URL.format(slug=slug),
        timeout_s=20.0,
    )
    if not isinstance(payload, dict):
        raise ValueError(f"Gamma event payload for {slug} must be an object")
    return payload


def _yes_token_id(market: dict[str, Any]) -> str | None:
    token_ids = _decode_json_list(market.get("clobTokenIds") or market.get("clob_token_ids"))
    if not token_ids:
        return None
    outcomes = _decode_json_list(market.get("outcomes"))
    yes_index = 0
    for index, outcome in enumerate(outcomes):
        if str(outcome).lower() == "yes":
            yes_index = index
            break
    if yes_index >= len(token_ids):
        return None
    return str(token_ids[yes_index])


def _bucket_label(market: dict[str, Any]) -> str:
    raw = (
        market.get("groupItemTitle")
        or market.get("group_item_title")
        or market.get("question")
        or market.get("slug")
    )
    if raw is None:
        raise ValueError("market missing bucket label")
    return str(raw)


def _is_tradeable_market(market: dict[str, Any]) -> bool:
    if market.get("closed") is True:
        return False
    if market.get("acceptingOrders") is False:
        return False
    if market.get("active") is False:
        return False
    return True


def _validate_title_matches_metric(seed: RealEventSeed, title: str) -> None:
    normalized = title.lower()
    if seed.target_metric == "temperature_min" and "lowest temperature" not in normalized:
        raise ValueError(f"{seed.slug} title does not match temperature_min: {title}")
    if seed.target_metric == "temperature_max" and "highest temperature" not in normalized:
        raise ValueError(f"{seed.slug} title does not match temperature_max: {title}")


async def build_real_event_config(fetcher: JsonFetcher, seed: RealEventSeed) -> EventConfig:
    payload = await _fetch_event_payload(fetcher, seed.slug)

    raw_markets = [market for market in payload.get("markets", []) if isinstance(market, dict)]
    candidate_markets = [market for market in raw_markets if _is_tradeable_market(market)]
    if not candidate_markets:
        candidate_markets = raw_markets

    title = str(payload.get("title") or payload.get("question") or seed.slug)
    _validate_title_matches_metric(seed, title)

    buckets: list[BucketConfig] = []
    for raw_market in candidate_markets:
        token_id = _yes_token_id(raw_market)
        if token_id is None:
            continue
        label = _bucket_label(raw_market)
        lower, upper = parse_temperature_bucket_bounds(label)
        buckets.append(BucketConfig(label=label, token_id=token_id, lower=lower, upper=upper))

    buckets.sort(key=lambda item: float("-inf") if item.lower is None else item.lower)
    if not buckets:
        raise ValueError(f"Gamma event {seed.slug} produced no active YES token buckets")

    return EventConfig(
        event_id=seed.event_id,
        title=seed.title or title,
        polymarket_slug=seed.slug,
        condition_id=str(payload.get("negRiskMarketID") or payload.get("conditionId") or ""),
        station_icao=seed.station_icao,
        latitude=seed.latitude,
        longitude=seed.longitude,
        timezone=seed.timezone,
        unit=seed.unit,
        target_metric=seed.target_metric,
        settlement_date=seed.settlement_date,
        bucket_size=1.0,
        bankroll_usdc=seed.bankroll_usdc,
        reviewed=True,
        station_bias_offset=seed.station_bias_offset,
        settlement_bias_offset=seed.settlement_bias_offset,
        public_forecast_offset=seed.public_forecast_offset,
        alternate_model_offsets=list(seed.alternate_model_offsets),
        yes_tokens=buckets,
    )


def _toml_string(value: str) -> str:
    return json.dumps(value)


def _toml_float(value: float) -> str:
    return f"{value:.8g}"


def render_real_config(events: list[EventConfig]) -> str:
    lines = [
        "[runtime]",
        'db_path = "data/codex_polyweather_aga_allcities_v6.sqlite"',
        'metrics_path = "logs/allcities_v6_metrics.jsonl"',
        "offline_fixture = false",
        'market_data_mode = "websocket"',
        'clob_websocket_url = "wss://ws-subscriptions-clob.polymarket.com/ws/market"',
        "clob_websocket_warmup_seconds = 10.0",
        "clob_websocket_ping_seconds = 10.0",
        "clob_websocket_reconnect_seconds = 5.0",
        "forecast_refresh_seconds = 3900",
        "metar_refresh_seconds = 60",
        "auto_discover_events_enabled = true",
        "auto_discover_interval_seconds = 60",
        "market_update_debounce_seconds = 2.0",
        "poll_interval_seconds = 300",
        'metrics_host = "127.0.0.1"',
        "metrics_port = 8766",
        "hybrid_enabled = true",
        "xweather_daily_enabled = true",
        "taf_enabled = true",
        'benchmark_mode = "shadow_live_plus_replay"',
        'baseline_engine = "codex_aga_snapshot"',
        'hybrid_engine = "polyweather_aga"',
        "",
    ]
    for event in events:
        lines.extend(
            [
                "[[events]]",
                f"event_id = {_toml_string(event.event_id)}",
                f"title = {_toml_string(event.title or event.event_id)}",
                f"polymarket_slug = {_toml_string(event.polymarket_slug)}",
                f"condition_id = {_toml_string(event.condition_id or '')}",
                f"station_icao = {_toml_string(event.station_icao)}",
                f"latitude = {_toml_float(event.latitude)}",
                f"longitude = {_toml_float(event.longitude)}",
                f"timezone = {_toml_string(event.timezone)}",
                f"unit = {_toml_string(event.unit)}",
                f"target_metric = {_toml_string(event.target_metric)}",
                f"settlement_date = {_toml_string(event.settlement_date.isoformat())}",
                f"bucket_size = {_toml_float(event.bucket_size)}",
                f"bankroll_usdc = {_toml_float(event.bankroll_usdc)}",
                "reviewed = true",
                f"station_bias_offset = {_toml_float(event.station_bias_offset)}",
                f"settlement_bias_offset = {_toml_float(event.settlement_bias_offset)}",
                f"public_forecast_offset = {_toml_float(event.public_forecast_offset)}",
                f"alternate_model_offsets = {json.dumps(event.alternate_model_offsets)}",
                "",
                "[events.strategy]",
                'mode = "whale_full_distribution"',
                "max_event_exposure_pct = 1.0",
                "max_city_day_exposure_pct = 1.0",
                "max_bucket_exposure_pct = 0.10",
                "max_cost_per_basket_usdc = 1000.0",
                "min_edge = 0.0025",
                "min_confidence_adjusted_edge = 0.001",
                "central_min_edge = 0.004",
                "central_min_confidence = 0.55",
                "central_max_price = 0.95",
                "adjacent_width = 1",
                "adjacent_min_edge = 0.0025",
                "adjacent_max_price = 0.55",
                "cheap_tail_max_price = 0.015",
                "tail_min_abs_z = 1.5",
                "tail_min_edge = 0.0025",
                "stale_edge_threshold = 0.02",
                "nowcast_min_edge = 0.0025",
                "nowcast_blend_weight = 0.75",
                "core_interval_enabled = true",
                "core_interval_min_probability = 0.60",
                "core_interval_max_bucket_count = 5",
                "core_interval_max_ask = 0.98",
                "core_interval_max_ask_sum = 0.98",
                "core_interval_min_total_edge = -0.30",
                "core_interval_max_individual_negative_edge = 0.75",
                "core_interval_min_bucket_probability = 0.03",
                "no_hole_ladder_enabled = true",
                "nowcast_current_bucket_enabled = true",
                "nowcast_current_bucket_min_probability = 0.45",
                "nowcast_current_bucket_min_confidence = 0.35",
                "nowcast_current_bucket_max_ask = 0.99",
                "nowcast_current_bucket_time_decay_hours = 18.0",
                "forecast_disagreement_threshold = 1.0",
                "central_kelly_fraction = 0.08",
                "adjacent_kelly_fraction = 0.12",
                "tail_kelly_fraction = 0.25",
                "opportunistic_kelly_fraction = 0.16",
                "central_budget_pct = 0.50",
                "adjacent_budget_pct = 0.30",
                "tail_budget_pct = 0.20",
                "opportunistic_budget_pct = 0.25",
                "full_basket_edge_threshold = 0.001",
                'sizing_mode = "target_payout_ladder"',
                "min_trade_notional_usdc = 0.01",
                "target_payout_usdc = 125.0",
                "tail_target_payout_pct = 1.0",
                "target_payout_confidence_floor = 0.35",
                "off_window_new_position_scale = 1.0",
                "trade_window_start_hour = 0",
                "trade_window_end_hour = 23",
                "tail_prune_probability = 0.001",
                "tail_prune_fraction = 0.25",
                "tail_prune_min_profit = 0.0005",
                "",
            ]
        )
        for bucket in event.yes_tokens:
            lines.append("[[events.yes_tokens]]")
            lines.append(f"label = {_toml_string(bucket.label)}")
            if bucket.lower is not None:
                lines.append(f"lower = {_toml_float(bucket.lower)}")
            if bucket.upper is not None:
                lines.append(f"upper = {_toml_float(bucket.upper)}")
            lines.append(f"token_id = {_toml_string(bucket.token_id)}")
            lines.append("")
    return "\n".join(lines)


async def discover_temperature_event_seeds(
    fetcher: JsonFetcher,
    *,
    max_events: int | None = None,
) -> list[RealEventSeed]:
    slugs = await _discover_temperature_event_slugs(fetcher)
    if max_events is not None:
        slugs = slugs[:max_events]

    seeds: list[RealEventSeed] = []
    station_cache: dict[str, StationMetadata] = {}
    for slug in slugs:
        try:
            payload = await _fetch_event_payload(fetcher, slug)
            seeds.append(await _seed_from_event_payload(fetcher, payload, station_cache=station_cache))
        except Exception:
            continue
    return seeds


async def write_default_real_config(
    fetcher: JsonFetcher,
    output_path: Path,
    *,
    discover_all: bool = True,
    max_events: int | None = None,
) -> list[EventConfig]:
    seeds = (
        await discover_temperature_event_seeds(fetcher, max_events=max_events)
        if discover_all
        else list(DEFAULT_REAL_EVENT_SEEDS)
    )
    events = [await build_real_event_config(fetcher, seed) for seed in seeds]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_real_config(events), encoding="utf-8")
    return events


async def _discover_temperature_event_slugs(fetcher: JsonFetcher) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for query in ("highest temperature", "lowest temperature"):
        page = 1
        while True:
            payload = await fetcher.fetch_json(
                "GET",
                GAMMA_PUBLIC_SEARCH_URL,
                params={
                    "q": query,
                    "events_status": "active",
                    "limit_per_type": 100,
                    "keep_closed_markets": 1,
                    "page": page,
                },
                timeout_s=20.0,
            )
            if not isinstance(payload, dict):
                break
            for event in payload.get("events", []):
                if not isinstance(event, dict):
                    continue
                slug = event.get("slug")
                title = str(event.get("title") or "").lower()
                if not isinstance(slug, str):
                    continue
                if "temperature in" not in title or " on " not in title:
                    continue
                if slug not in seen:
                    seen.add(slug)
                    ordered.append(slug)
            pagination = payload.get("pagination")
            has_more = isinstance(pagination, dict) and pagination.get("hasMore") is True
            if not has_more:
                break
            page += 1
    return ordered


async def _seed_from_event_payload(
    fetcher: JsonFetcher,
    payload: dict[str, Any],
    *,
    station_cache: dict[str, StationMetadata] | None = None,
) -> RealEventSeed:
    slug = str(payload.get("slug") or payload.get("ticker") or "")
    title = str(payload.get("title") or "")
    description = str(payload.get("description") or "")
    if not slug or not title:
        raise ValueError("temperature event missing slug or title")
    target_metric: TargetMetric
    lowered = title.lower()
    if "lowest temperature" in lowered:
        target_metric = "temperature_min"
    elif "highest temperature" in lowered:
        target_metric = "temperature_max"
    else:
        raise ValueError(f"not a high/low temperature event: {title}")

    station_code = _station_code_from_event(payload)
    station = await _resolve_station_metadata(fetcher, station_code, station_cache=station_cache)
    return RealEventSeed(
        event_id=slug,
        slug=slug,
        station_icao=station.station_icao,
        latitude=station.latitude,
        longitude=station.longitude,
        timezone=station.timezone,
        settlement_date=_date_from_slug(slug),
        title=title,
        unit=_unit_from_markets_or_description(payload.get("markets"), description),
        target_metric=target_metric,
    )


def _station_code_from_event(payload: dict[str, Any]) -> str:
    raw_source = str(payload.get("resolutionSource") or "")
    if not raw_source:
        markets = payload.get("markets")
        if isinstance(markets, list) and markets and isinstance(markets[0], dict):
            raw_source = str(markets[0].get("resolutionSource") or "")
    parsed = urlparse(raw_source)
    code = parsed.path.rstrip("/").split("/")[-1].upper()
    if not re.fullmatch(r"[A-Z0-9]{3,5}", code):
        raise ValueError(f"could not parse station code from {raw_source}")
    return code


async def _resolve_station_metadata(
    fetcher: JsonFetcher,
    station_code: str,
    *,
    station_cache: dict[str, StationMetadata] | None = None,
) -> StationMetadata:
    normalized_code = station_code.upper()
    if station_cache is not None and normalized_code in station_cache:
        return station_cache[normalized_code]

    payload: object | None = None
    for attempt in range(len(STATIONINFO_RETRY_DELAYS_SECONDS) + 1):
        try:
            payload = await fetcher.fetch_json(
                "GET",
                AVIATION_WEATHER_STATIONINFO_URL,
                params={"ids": normalized_code, "format": "json"},
                timeout_s=20.0,
            )
            break
        except Exception as exc:
            if getattr(exc, "status", None) != 429 or attempt >= len(STATIONINFO_RETRY_DELAYS_SECONDS):
                raise
            await asyncio.sleep(STATIONINFO_RETRY_DELAYS_SECONDS[attempt])
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        raise ValueError(f"AviationWeather has no stationinfo for {normalized_code}")
    row = payload[0]
    lat = float(row["lat"])
    lon = float(row["lon"])
    station = StationMetadata(
        station_icao=str(row.get("icaoId") or row.get("id") or normalized_code).upper(),
        latitude=lat,
        longitude=lon,
        timezone=await _timezone_for_coordinates(fetcher, lat, lon),
    )
    if station_cache is not None:
        station_cache[normalized_code] = station
    return station


async def _timezone_for_coordinates(fetcher: JsonFetcher, latitude: float, longitude: float) -> str:
    try:
        payload = await fetcher.fetch_json(
            "GET",
            OPEN_METEO_TIMEZONE_URL,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": "temperature_2m",
                "timezone": "auto",
            },
            timeout_s=15.0,
        )
        if isinstance(payload, dict) and isinstance(payload.get("timezone"), str):
            return str(payload["timezone"])
    except Exception:
        return "UTC"
    return "UTC"


def _date_from_slug(slug: str) -> date:
    match = _SLUG_DATE_RE.search(slug)
    if match is None:
        raise ValueError(f"could not parse settlement date from slug {slug}")
    month = _MONTHS[match.group(1)]
    return date(int(match.group(3)), month, int(match.group(2)))


def _unit_from_markets_or_description(markets: object, description: str) -> TemperatureUnit:
    market_text: list[str] = []
    if isinstance(markets, list):
        for market in markets:
            if not isinstance(market, dict):
                continue
            raw_label = (
                market.get("groupItemTitle")
                or market.get("group_item_title")
                or market.get("question")
                or market.get("slug")
            )
            if raw_label is not None:
                market_text.append(str(raw_label))
    labels = " ".join(market_text)
    if _FAHRENHEIT_RE.search(labels):
        return "fahrenheit"
    if _CELSIUS_RE.search(labels):
        return "celsius"
    return _unit_from_description(description)


def _unit_from_description(description: str) -> TemperatureUnit:
    if _FAHRENHEIT_RE.search(description):
        return "fahrenheit"
    if _CELSIUS_RE.search(description):
        return "celsius"
    return "fahrenheit"
