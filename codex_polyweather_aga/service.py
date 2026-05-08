from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, AsyncIterator, Protocol

import aiohttp

from .benchmark import forecast_accuracy_payload
from .config import AppConfig, EventConfig, config_mode
from .emos import crps_against_observation, fit_gaussian, update_calibration
from .forecast_adjustment import apply_configured_biases
from .fixtures import FixturePolymarketClient, FixtureWeatherClient
from .gamma import build_real_event_config, discover_temperature_event_seeds
from .hybrid import build_hybrid_forecast
from .http import AioHttpJsonFetcher
from .metrics import JsonlMetricsLogger
from .models import (
    EventRunSummary,
    ForecastSnapshot,
    MetarObservation,
    OrderBookSnapshot,
    PaperOrder,
    TafReport,
    XWeatherDailyForecast,
)
from .nowcast import build_nowcast_state
from .polymarket import PolymarketPublicClient
from .portfolio import build_probability_weighted_orders
from .realtime import CachedForecastClient, CachedMetarClient, RealtimePolymarketMarketClient
from .scoring import ADJACENT_HEDGE, CENTRAL_BUY, CHEAP_TAIL_OVERLAY, score_temperature_buckets
from .server import MetricsHttpServer
from .shared_weather import publish_shared_forecast
from .storage import Storage, summary_to_metric
from .weather import AviationWeatherClient, OpenMeteoClient, XWeatherClient


class ForecastProvider(Protocol):
    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        ...


class MetarProvider(Protocol):
    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation | None:
        ...


class MarketProvider(Protocol):
    async def search(self, query: str, *, limit: int = 10) -> object | None:
        ...

    async def simplified_markets(self, slug: str) -> object | None:
        ...

    async def order_book(self, token_id: str) -> OrderBookSnapshot:
        ...


@asynccontextmanager
async def build_clients(
    config: AppConfig,
) -> AsyncIterator[tuple[ForecastProvider, MetarProvider, MarketProvider]]:
    if config.runtime.offline_fixture:
        fixture_weather = FixtureWeatherClient()
        yield fixture_weather, fixture_weather, FixturePolymarketClient()
        return

    async with aiohttp.ClientSession() as session:
        fetcher = AioHttpJsonFetcher(session)
        raw_forecast_client = _build_forecast_provider(fetcher)
        forecast_client = CachedForecastClient(
            raw_forecast_client,
            ttl_seconds=config.runtime.forecast_refresh_seconds,
        )
        metar_client = CachedMetarClient(
            AviationWeatherClient(fetcher),
            ttl_seconds=config.runtime.metar_refresh_seconds,
        )
        rest_market_client = PolymarketPublicClient(fetcher)
        if config.runtime.market_data_mode == "websocket":
            token_ids = [
                bucket.token_id
                for event in config.events
                for bucket in event.buckets
            ]
            websocket_market_client = RealtimePolymarketMarketClient(
                session=session,
                rest_client=rest_market_client,
                token_ids=token_ids,
                websocket_url=config.runtime.clob_websocket_url,
                ping_seconds=config.runtime.clob_websocket_ping_seconds,
                reconnect_seconds=config.runtime.clob_websocket_reconnect_seconds,
            )
            await websocket_market_client.start()
            await websocket_market_client.wait_until_ready(
                config.runtime.clob_websocket_warmup_seconds
            )
            try:
                yield forecast_client, metar_client, websocket_market_client
            finally:
                await websocket_market_client.stop()
            return

        yield forecast_client, metar_client, rest_market_client


def _build_forecast_provider(fetcher: AioHttpJsonFetcher) -> ForecastProvider:
    client_id = os.environ.get("XWEATHER_CLIENT_ID")
    client_secret = os.environ.get("XWEATHER_CLIENT_SECRET")
    if client_id and client_secret:
        return XWeatherClient(
            fetcher,
            client_id=client_id,
            client_secret=client_secret,
        )
    return OpenMeteoClient(fetcher)


async def discover(config: AppConfig) -> list[dict[str, object]]:
    async with build_clients(config) as (_, _, market_client):
        results: list[dict[str, object]] = []
        for event in config.events:
            payload = await market_client.search(event.polymarket_slug, limit=10)
            results.append(
                {
                    "event_id": event.event_id,
                    "mode": config_mode(config),
                    "query": event.polymarket_slug,
                    "result": payload,
                    "requires_manual_review": True,
                }
            )
        return results


async def poll_once(config: AppConfig) -> list[EventRunSummary]:
    storage = Storage(config.runtime.db_path)
    metrics = JsonlMetricsLogger(config.runtime.metrics_path)
    try:
        async with build_clients(config) as (forecast_client, metar_client, market_client):
            return await _poll_configured_events(
                config=config,
                forecast_client=forecast_client,
                metar_client=metar_client,
                market_client=market_client,
                storage=storage,
                metrics=metrics,
            )
    finally:
        storage.close()


async def _poll_configured_events(
    *,
    config: AppConfig,
    forecast_client: ForecastProvider,
    metar_client: MetarProvider,
    market_client: MarketProvider,
    storage: Storage,
    metrics: JsonlMetricsLogger,
    continue_on_error: bool = False,
) -> list[EventRunSummary]:
    summaries: list[EventRunSummary] = []
    for event in config.events:
        if _should_skip_past_event(config, event):
            continue
        try:
            summary = await poll_event(
                event=event,
                config=config,
                forecast_client=forecast_client,
                metar_client=metar_client,
                market_client=market_client,
                storage=storage,
                metrics=metrics,
            )
        except Exception as exc:
            if not continue_on_error:
                raise
            payload = {
                "event_id": event.event_id,
                "mode": "paper",
                "market_data_mode": "websocket" if _has_market_updates(market_client) else "rest",
                "market_update_sequence": _market_sequence(market_client),
                "error": f"{type(exc).__name__}: {exc}",
            }
            storage.record_metric(event.event_id, payload)
            metrics.emit(payload)
            continue
        summaries.append(summary)
    return summaries


def _should_skip_past_event(config: AppConfig, event: EventConfig) -> bool:
    if config.runtime.offline_fixture:
        return False
    return event.settlement_date < datetime.now(UTC).date()


async def poll_event(
    *,
    event: EventConfig,
    config: AppConfig | None = None,
    forecast_client: ForecastProvider,
    metar_client: MetarProvider,
    market_client: MarketProvider,
    storage: Storage,
    metrics: JsonlMetricsLogger,
) -> EventRunSummary:
    if not event.reviewed:
        raise ValueError(f"{event.event_id} is not reviewed; refusing to generate paper orders")

    observations = await _fetch_metar_observations(metar_client, event)
    for metar_observation in observations:
        storage.record_metar(metar_observation)
    current_high = storage.current_observed_high(
        event.station_icao,
        event.settlement_date.isoformat(),
    )
    current_low = storage.current_observed_low(
        event.station_icao,
        event.settlement_date.isoformat(),
    )
    observation = observations[0] if observations else None
    observed_target_temperature = _observed_target_temperature(
        event=event,
        current_high=current_high,
        current_low=current_low,
        latest_observation=observation,
    )

    forecast_snapshot, forecast_source, forecast_error = await _fetch_forecast_with_fallback(
        event=event,
        forecast_client=forecast_client,
        storage=storage,
        current_high=current_high,
        current_low=current_low,
        latest_observation=observation,
    )
    if forecast_source != "metar_nowcast_fallback":
        storage.record_forecast(forecast_snapshot)

    calibration = storage.get_calibration(event.event_id)
    baseline_forecast = apply_configured_biases(fit_gaussian(forecast_snapshot, calibration), event)
    baseline_crps = None
    if observed_target_temperature is not None:
        baseline_crps = crps_against_observation(baseline_forecast, observed_target_temperature)
        if forecast_source in {"open_meteo", "stale_open_meteo", "xweather", "stale_xweather"}:
            storage.save_calibration(
                update_calibration(
                    calibration,
                    forecast_mu=baseline_forecast.mu,
                    observed_temperature=observed_target_temperature,
                )
            )
    nowcast_state = build_nowcast_state(
        event,
        current_high=current_high,
        current_low=current_low,
        observed_at=observation.observed_at if observation is not None else None,
        now=datetime.now(UTC),
    )
    storage.record_forecast_component(
        event_id=event.event_id,
        source=f"{forecast_source}_baseline_gaussian",
        target_date=forecast_snapshot.target_date,
        payload={
            "forecast_source": forecast_source,
            "forecast_error": forecast_error,
            "mu": baseline_forecast.mu,
            "sigma": baseline_forecast.sigma,
            "ensemble_mean": baseline_forecast.ensemble_mean,
            "ensemble_variance": baseline_forecast.ensemble_variance,
            "raw_ensemble_mean": forecast_snapshot.ensemble_mean,
            "raw_ensemble_variance": forecast_snapshot.ensemble_variance,
            "ensemble_values": list(forecast_snapshot.ensemble_values),
        },
    )
    xweather_daily, xweather_daily_error = await _fetch_xweather_daily(
        forecast_client,
        event,
        config=config,
    )
    if xweather_daily is not None:
        storage.record_xweather_daily(xweather_daily)
    elif xweather_daily_error is not None:
        storage.record_forecast_component(
            event_id=event.event_id,
            source="xweather_daily_error",
            target_date=event.settlement_date.isoformat(),
            payload={"error": xweather_daily_error},
        )
    taf_report, taf_error = await _fetch_taf_report(metar_client, event, config=config)
    if taf_report is not None:
        storage.record_taf_report(taf_report)
    elif taf_error is not None:
        storage.record_forecast_component(
            event_id=event.event_id,
            source="taf_error",
            target_date=event.settlement_date.isoformat(),
            payload={"error": taf_error},
        )

    hybrid_result = None
    primary_forecast = baseline_forecast
    if config is not None and config.runtime.hybrid_enabled:
        hybrid_result = build_hybrid_forecast(
            baseline=baseline_forecast,
            event=event,
            nowcast_state=nowcast_state,
            xweather_daily=xweather_daily,
            taf_signal=taf_report.signal if taf_report is not None else None,
            now=datetime.now(UTC),
        )
        primary_forecast = hybrid_result.forecast
        storage.record_forecast_component(
            event_id=event.event_id,
            source="polyweather_hybrid_gaussian",
            target_date=forecast_snapshot.target_date,
            payload={
                "mu": primary_forecast.mu,
                "sigma": primary_forecast.sigma,
                "features": hybrid_result.features,
            },
        )

    order_books: dict[str, OrderBookSnapshot] = {}
    for bucket in event.buckets:
        snapshot = await market_client.order_book(bucket.token_id)
        storage.record_market_snapshot(snapshot)
        order_books[bucket.token_id] = snapshot

    captured_at = datetime.now(UTC)
    baseline_scores = score_temperature_buckets(
        event=event,
        forecast=baseline_forecast,
        nowcast_state=nowcast_state,
        order_books=order_books,
        now=captured_at,
    )
    hybrid_scores = score_temperature_buckets(
        event=event,
        forecast=primary_forecast,
        nowcast_state=nowcast_state,
        order_books=order_books,
        now=captured_at,
    )
    scores = hybrid_scores if hybrid_result is not None else baseline_scores
    storage.record_bucket_scores(scores)
    exposure = storage.event_exposure(event.event_id)
    positions = storage.event_positions(event.event_id)
    allow_new_buys, new_buy_block_reason = _new_buy_permission(
        forecast_source=forecast_source,
        nowcast_state=nowcast_state,
    )
    baseline_ladder = build_probability_weighted_orders(
        baseline_scores,
        event=event,
        existing_event_exposure=exposure,
        existing_positions=positions,
        now=captured_at,
        allow_new_buys=allow_new_buys,
        new_buy_block_reason=new_buy_block_reason,
    )
    hybrid_ladder = (
        build_probability_weighted_orders(
            hybrid_scores,
            event=event,
            existing_event_exposure=exposure,
            existing_positions=positions,
            now=captured_at,
            allow_new_buys=allow_new_buys,
            new_buy_block_reason=new_buy_block_reason,
        )
        if hybrid_result is not None
        else baseline_ladder
    )
    ladder = hybrid_ladder if hybrid_result is not None else baseline_ladder
    orders = ladder.orders
    storage.record_paper_orders(orders)
    if config is not None:
        storage.record_benchmark_bucket_probabilities(
            baseline_engine=config.runtime.baseline_engine,
            hybrid_engine=config.runtime.hybrid_engine,
            baseline_scores=baseline_scores,
            hybrid_scores=hybrid_scores,
        )
        storage.record_benchmark_orders(
            engine=config.runtime.baseline_engine,
            orders=baseline_ladder.orders,
        )
        storage.record_benchmark_orders(
            engine=config.runtime.hybrid_engine,
            orders=hybrid_ladder.orders,
        )

    max_edge = max((score.edge for score in scores if score.should_buy), default=None)
    primary_crps = (
        None
        if observed_target_temperature is None
        else crps_against_observation(primary_forecast, observed_target_temperature)
    )
    summary = EventRunSummary(
        event_id=event.event_id,
        selected_count=len(orders),
        skipped_count=len(ladder.rejected_reasons),
        grid_capital_outlay=sum(order.notional for order in orders if order.side == "BUY"),
        crps=primary_crps,
        max_implied_edge=max_edge,
        forecast_mu=primary_forecast.mu,
        forecast_sigma=primary_forecast.sigma,
        scored_bucket_count=len(scores),
        candidate_count=len(ladder.selected_scores),
        central_buy_count=_count_orders_with_label(orders, CENTRAL_BUY),
        adjacent_hedge_count=_count_orders_with_label(orders, ADJACENT_HEDGE),
        tail_overlay_count=_count_orders_with_label(orders, CHEAP_TAIL_OVERLAY),
    )
    metric_payload = summary_to_metric(summary, ladder.rejected_reasons)
    metric_payload["forecast_source"] = forecast_source
    metric_payload["forecast_error"] = forecast_error
    metric_payload["baseline_engine"] = None if config is None else config.runtime.baseline_engine
    metric_payload["hybrid_engine"] = None if config is None else config.runtime.hybrid_engine
    metric_payload["hybrid_enabled"] = hybrid_result is not None
    metric_payload["baseline_crps"] = baseline_crps
    metric_payload["baseline_forecast_mu"] = baseline_forecast.mu
    metric_payload["baseline_forecast_sigma"] = baseline_forecast.sigma
    metric_payload["hybrid_forecast_mu"] = primary_forecast.mu
    metric_payload["hybrid_forecast_sigma"] = primary_forecast.sigma
    metric_payload["hybrid_features"] = {} if hybrid_result is None else hybrid_result.features
    metric_payload["xweather_daily_error"] = xweather_daily_error
    metric_payload["xweather_daily"] = _xweather_daily_metric(xweather_daily)
    metric_payload["taf_error"] = taf_error
    metric_payload["taf_signal"] = _taf_signal_metric(taf_report)
    metric_payload["baseline_selected_count"] = len(baseline_ladder.orders)
    metric_payload["hybrid_selected_count"] = len(hybrid_ladder.orders)
    metric_payload["new_buys_allowed"] = allow_new_buys
    metric_payload["new_buy_block_reason"] = new_buy_block_reason
    metric_payload["current_observed_high"] = current_high
    metric_payload["current_observed_low"] = current_low
    metric_payload["nowcast_remaining_hours"] = nowcast_state.remaining_hours
    metric_payload["selected_bucket_details"] = [
        {
            "bucket": order.bucket_label,
            "role": order.role,
            "labels": list(order.diagnostic_labels),
            "price": order.price,
            "size": order.size,
            "notional": order.notional,
            "side": order.side,
            "model_probability": order.model_probability,
            "expected_value": order.expected_value,
            "confidence_score": order.confidence_score,
            "confidence_adjusted_edge": order.confidence_adjusted_edge,
        }
        for order in orders
    ]
    metric_payload["selected_price_band_notional"] = _price_band_notional(orders)
    metric_payload["payoff_vector"] = ladder.payoff_vector
    metric_payload["rejected_bucket_details"] = [
        {
            "bucket": score.bucket.label,
            "reason": score.rejected_reason,
            "model_probability": score.model_probability,
            "ask_price": score.ask_price,
            "edge": score.edge,
            "labels": list(score.diagnostic_labels),
        }
        for score in scores
        if score.rejected_reason is not None
    ]
    metric_payload["mode"] = "paper"
    metric_payload["market_data_mode"] = "websocket" if _has_market_updates(market_client) else "rest"
    metric_payload["market_update_sequence"] = _market_sequence(market_client)
    if observed_target_temperature is not None:
        accuracy_payload = forecast_accuracy_payload(
            event=event,
            actual=observed_target_temperature,
            baseline_forecast=baseline_forecast,
            hybrid_forecast=primary_forecast,
            baseline_scores=baseline_scores,
            hybrid_scores=hybrid_scores,
            baseline_orders=baseline_ladder.orders,
            hybrid_orders=hybrid_ladder.orders,
            xweather_daily_value=None if xweather_daily is None else xweather_daily.target_value,
        )
        metric_payload["benchmark_accuracy"] = accuracy_payload
        storage.record_settled_outcome_metric(event.event_id, accuracy_payload)
    storage.record_metric(event.event_id, metric_payload)
    metrics.emit(metric_payload)
    if config is not None:
        publish_shared_forecast(
            config=config,
            event=event,
            snapshot=forecast_snapshot,
            forecast=primary_forecast,
            forecast_source=forecast_source,
            forecast_error=forecast_error,
            current_high=current_high,
            current_low=current_low,
            nowcast_remaining_hours=nowcast_state.remaining_hours,
            new_buys_allowed=allow_new_buys,
            new_buy_block_reason=new_buy_block_reason,
        )
    return summary


async def _fetch_xweather_daily(
    forecast_client: ForecastProvider,
    event: EventConfig,
    *,
    config: AppConfig | None,
) -> tuple[XWeatherDailyForecast | None, str | None]:
    if config is None or not config.runtime.xweather_daily_enabled:
        return None, None
    fetcher = getattr(forecast_client, "fetch_daily_forecast", None)
    if not callable(fetcher):
        return None, None
    try:
        result = await fetcher(event)
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return result, None


async def _fetch_taf_report(
    metar_client: MetarProvider,
    event: EventConfig,
    *,
    config: AppConfig | None,
) -> tuple[TafReport | None, str | None]:
    if config is None or not config.runtime.taf_enabled:
        return None, None
    fetcher = getattr(metar_client, "fetch_taf", None)
    if not callable(fetcher):
        return None, None
    try:
        result = await fetcher(event)
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return result, None


def _xweather_daily_metric(daily: XWeatherDailyForecast | None) -> dict[str, Any] | None:
    if daily is None:
        return None
    return {
        "target_date": daily.target_date,
        "target_value": daily.target_value,
        "high": daily.high,
        "low": daily.low,
        "mean": daily.mean,
        "humidity": daily.humidity,
        "precipitation_probability": daily.precipitation_probability,
        "wind_direction": daily.wind_direction,
        "wind_direction_degrees": daily.wind_direction_degrees,
        "wind_speed": daily.wind_speed,
        "cloud_cover": daily.cloud_cover,
    }


def _taf_signal_metric(report: TafReport | None) -> dict[str, Any] | None:
    if report is None or report.signal is None:
        return None
    signal = report.signal
    return {
        "available": signal.available,
        "issue_time": signal.issue_time,
        "valid_time_from": signal.valid_time_from,
        "valid_time_to": signal.valid_time_to,
        "peak_window": signal.peak_window,
        "suppression_level": signal.suppression_level,
        "disruption_level": signal.disruption_level,
        "wind_shift": signal.wind_shift,
        "wind_regimes": list(signal.wind_regimes),
        "low_ceiling_ft": signal.low_ceiling_ft,
        "ceiling_cover": signal.ceiling_cover,
        "markers": [
            {
                "marker_type": marker.marker_type,
                "start_local": marker.start_local,
                "end_local": marker.end_local,
                "suppression_level": marker.suppression_level,
                "summary": marker.summary,
            }
            for marker in signal.markers
        ],
    }


def _count_orders_with_label(orders: list[PaperOrder], label: str) -> int:
    return sum(1 for order in orders if label in order.diagnostic_labels)


def _price_band_notional(orders: list[PaperOrder]) -> dict[str, float]:
    bands = {
        "<2c": 0.0,
        "2-10c": 0.0,
        "10-25c": 0.0,
        "25-50c": 0.0,
        "50-75c": 0.0,
        "75c+": 0.0,
    }
    for order in orders:
        if order.side != "BUY":
            continue
        if order.price < 0.02:
            band = "<2c"
        elif order.price < 0.10:
            band = "2-10c"
        elif order.price < 0.25:
            band = "10-25c"
        elif order.price < 0.50:
            band = "25-50c"
        elif order.price < 0.75:
            band = "50-75c"
        else:
            band = "75c+"
        bands[band] += order.notional
    return bands


def _new_buy_permission(
    *,
    forecast_source: str,
    nowcast_state: object,
) -> tuple[bool, str | None]:
    if forecast_source != "metar_nowcast_fallback":
        return True, None
    same_day = bool(getattr(nowcast_state, "same_day", False))
    is_active = bool(getattr(nowcast_state, "is_active", False))
    if same_day and is_active:
        return True, None
    return False, "real forecast unavailable; METAR-only fallback blocked for non-active same-day markets"


async def _fetch_forecast_with_fallback(
    *,
    event: EventConfig,
    forecast_client: ForecastProvider,
    storage: Storage,
    current_high: float | None,
    current_low: float | None,
    latest_observation: MetarObservation | None,
) -> tuple[ForecastSnapshot, str, str | None]:
    try:
        forecast_source = str(getattr(forecast_client, "source_name", "forecast"))
        snapshot = await forecast_client.fetch_forecast(event)
        snapshot = _condition_forecast_on_observation(
            snapshot,
            event=event,
            current_high=current_high,
            current_low=current_low,
        )
        return snapshot, forecast_source, None
    except Exception as exc:
        forecast_error = f"{type(exc).__name__}: {exc}"

    stale = storage.latest_forecast(event.event_id)
    if stale is not None:
        forecast_source = str(getattr(forecast_client, "source_name", "forecast"))
        return stale, f"stale_{forecast_source}", forecast_error

    fallback = _metar_nowcast_forecast_snapshot(
        event=event,
        current_high=current_high,
        current_low=current_low,
        latest_observation=latest_observation,
    )
    if fallback is None:
        raise RuntimeError(
            "forecast unavailable, no stale forecast, and no METAR observation "
            f"for nowcast fallback: {forecast_error}"
        )
    return fallback, "metar_nowcast_fallback", forecast_error


def _condition_forecast_on_observation(
    snapshot: ForecastSnapshot,
    *,
    event: EventConfig,
    current_high: float | None,
    current_low: float | None,
) -> ForecastSnapshot:
    if event.target_metric == "temperature_max" and current_high is not None:
        values = tuple(max(value, current_high) for value in snapshot.ensemble_values)
    elif event.target_metric == "temperature_min" and current_low is not None:
        values = tuple(min(value, current_low) for value in snapshot.ensemble_values)
    else:
        return snapshot
    if values == snapshot.ensemble_values:
        return snapshot
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return ForecastSnapshot(
        event_id=snapshot.event_id,
        as_of=snapshot.as_of,
        target_date=snapshot.target_date,
        ensemble_values=values,
        ensemble_mean=mean,
        ensemble_variance=variance,
    )


def _metar_nowcast_forecast_snapshot(
    *,
    event: EventConfig,
    current_high: float | None,
    current_low: float | None,
    latest_observation: MetarObservation | None,
) -> ForecastSnapshot | None:
    latest_temperature = latest_observation.temperature if latest_observation is not None else None
    if event.target_metric == "temperature_max":
        target = current_high if current_high is not None else latest_temperature
    elif event.target_metric == "temperature_min":
        target = current_low if current_low is not None else latest_temperature
    else:
        target = latest_temperature
    if target is None:
        return None

    spread = max(2.0 * event.bucket_size, 4.0 if event.unit == "fahrenheit" else 2.0)
    values = (target - spread, target, target + spread)
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return ForecastSnapshot(
        event_id=event.event_id,
        as_of=datetime.now(UTC),
        target_date=event.settlement_date.isoformat(),
        ensemble_values=values,
        ensemble_mean=mean,
        ensemble_variance=variance,
    )


async def run_daemon(config: AppConfig, *, interval_seconds: int | None = None) -> None:
    interval = interval_seconds or config.runtime.poll_interval_seconds
    server = MetricsHttpServer(
        db_path=config.runtime.db_path,
        host=config.runtime.metrics_host,
        port=config.runtime.metrics_port,
    )
    await server.start()
    storage = Storage(config.runtime.db_path)
    metrics = JsonlMetricsLogger(config.runtime.metrics_path)
    current_config = config
    last_discovery_at: datetime | None = None
    try:
        while True:
            current_config, _, discovery_payload = await _refresh_config_from_discovery(current_config)
            last_discovery_at = datetime.now(UTC)
            _record_discovery_metric(storage, metrics, discovery_payload)
            async with build_clients(current_config) as (forecast_client, metar_client, market_client):
                market_sequence = _market_sequence(market_client)
                while True:
                    await _poll_configured_events(
                        config=current_config,
                        forecast_client=forecast_client,
                        metar_client=metar_client,
                        market_client=market_client,
                        storage=storage,
                        metrics=metrics,
                        continue_on_error=True,
                    )
                    market_sequence = _market_sequence(market_client)
                    next_sequence = await _wait_for_market_update(
                        market_client,
                        after_sequence=market_sequence,
                        timeout_s=_daemon_wait_seconds(current_config, interval, last_discovery_at),
                    )
                    if next_sequence > market_sequence:
                        await asyncio.sleep(current_config.runtime.market_update_debounce_seconds)
                    market_sequence = next_sequence

                    if not _discovery_due(current_config, last_discovery_at):
                        continue
                    refreshed_config, changed, discovery_payload = await _refresh_config_from_discovery(
                        current_config
                    )
                    last_discovery_at = datetime.now(UTC)
                    current_config = refreshed_config
                    _record_discovery_metric(storage, metrics, discovery_payload)
                    if changed:
                        break
    finally:
        storage.close()
        await server.stop()


async def _refresh_config_from_discovery(
    config: AppConfig,
) -> tuple[AppConfig, bool, dict[str, Any] | None]:
    if config.runtime.offline_fixture or not config.runtime.auto_discover_events_enabled:
        return config, False, None

    try:
        async with aiohttp.ClientSession() as session:
            fetcher = AioHttpJsonFetcher(session)
            seeds = await discover_temperature_event_seeds(
                fetcher,
                max_events=config.runtime.auto_discover_max_events,
            )
            events: list[EventConfig] = []
            errors: list[dict[str, str]] = []
            for seed in seeds:
                try:
                    events.append(await build_real_event_config(fetcher, seed))
                except Exception as exc:
                    errors.append({"slug": seed.slug, "error": f"{type(exc).__name__}: {exc}"})
    except Exception as exc:
        return config, False, {
            "event": "gamma_auto_discovery",
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }

    if not events:
        return config, False, {
            "event": "gamma_auto_discovery",
            "status": "empty",
            "discovered_event_count": 0,
            "errors": errors[:10],
        }

    old_signature = _event_signature(config.events)
    new_signature = _event_signature(events)
    changed = old_signature != new_signature
    old_ids = {event.event_id for event in config.events}
    new_ids = {event.event_id for event in events}
    updated = config.model_copy(update={"events": events})
    return updated, changed, {
        "event": "gamma_auto_discovery",
        "status": "changed" if changed else "unchanged",
        "discovered_event_count": len(events),
        "added_events": sorted(new_ids - old_ids),
        "removed_events": sorted(old_ids - new_ids),
        "errors": errors[:10],
    }


def _event_signature(events: list[EventConfig]) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return tuple(
        sorted(
            (
                event.event_id,
                event.settlement_date.isoformat(),
                tuple(bucket.token_id for bucket in event.yes_tokens),
            )
            for event in events
        )
    )


def _daemon_wait_seconds(
    config: AppConfig,
    interval: int,
    last_discovery_at: datetime | None = None,
) -> float:
    if config.runtime.offline_fixture or not config.runtime.auto_discover_events_enabled:
        return float(interval)
    if last_discovery_at is None:
        return float(min(interval, config.runtime.auto_discover_interval_seconds))
    elapsed = (datetime.now(UTC) - last_discovery_at).total_seconds()
    remaining = max(0.0, config.runtime.auto_discover_interval_seconds - elapsed)
    return float(min(interval, remaining))


def _discovery_due(config: AppConfig, last_discovery_at: datetime | None) -> bool:
    if config.runtime.offline_fixture or not config.runtime.auto_discover_events_enabled:
        return False
    if last_discovery_at is None:
        return True
    elapsed = (datetime.now(UTC) - last_discovery_at).total_seconds()
    return elapsed >= config.runtime.auto_discover_interval_seconds


def _record_discovery_metric(
    storage: Storage,
    metrics: JsonlMetricsLogger,
    payload: dict[str, Any] | None,
) -> None:
    if payload is None:
        return
    storage.record_metric("__gamma_auto_discovery__", payload)
    metrics.emit(payload)


def _has_market_updates(market_client: MarketProvider) -> bool:
    return callable(getattr(market_client, "wait_for_update", None))


def _market_sequence(market_client: MarketProvider) -> int:
    value = getattr(market_client, "update_sequence", 0)
    return int(value) if isinstance(value, int) else 0


async def _wait_for_market_update(
    market_client: MarketProvider,
    *,
    after_sequence: int,
    timeout_s: float,
) -> int:
    waiter = getattr(market_client, "wait_for_update", None)
    if not callable(waiter):
        await asyncio.sleep(timeout_s)
        return after_sequence
    value = await waiter(after_sequence=after_sequence, timeout_s=timeout_s)
    return int(value)


async def _fetch_metar_observations(
    metar_client: MetarProvider,
    event: EventConfig,
) -> list[MetarObservation]:
    recent_fetcher = getattr(metar_client, "fetch_recent_metars", None)
    if callable(recent_fetcher):
        observations = await recent_fetcher(event)
        return list(observations)
    observation = await metar_client.fetch_latest_metar(event)
    return [observation] if observation is not None else []


def _observed_target_temperature(
    *,
    event: EventConfig,
    current_high: float | None,
    current_low: float | None,
    latest_observation: MetarObservation | None,
) -> float | None:
    if event.target_metric == "temperature_max":
        return current_high
    if event.target_metric == "temperature_min":
        return current_low
    return None if latest_observation is None else latest_observation.temperature
