from __future__ import annotations

from typing import Any

from .config import AppConfig, EventConfig
from .emos import crps_against_observation
from .models import GaussianForecast, PaperOrder, TemperatureBucket
from .scoring import BucketScore


async def run_benchmark_once(config: AppConfig) -> dict[str, Any]:
    from .service import poll_once
    from .storage import Storage

    summaries = await poll_once(config)
    storage = Storage(config.runtime.db_path)
    try:
        report = storage.benchmark_report()
    finally:
        storage.close()
    return {
        "mode": config.runtime.benchmark_mode,
        "summaries": summaries,
        "benchmark_report": report,
    }


def forecast_accuracy_payload(
    *,
    event: EventConfig,
    actual: float,
    baseline_forecast: GaussianForecast,
    hybrid_forecast: GaussianForecast,
    baseline_scores: list[BucketScore],
    hybrid_scores: list[BucketScore],
    baseline_orders: list[PaperOrder],
    hybrid_orders: list[PaperOrder],
    xweather_daily_value: float | None,
) -> dict[str, Any]:
    baseline_crps = crps_against_observation(baseline_forecast, actual)
    hybrid_crps = crps_against_observation(hybrid_forecast, actual)
    baseline_bucket = bucket_metrics(event=event, scores=baseline_scores, actual=actual)
    hybrid_bucket = bucket_metrics(event=event, scores=hybrid_scores, actual=actual)
    xweather_daily_crps = None
    xweather_daily_delta = None
    xweather_daily_verdict = "unknown"
    if xweather_daily_value is not None:
        daily_proxy = GaussianForecast(
            event_id=baseline_forecast.event_id,
            mu=xweather_daily_value,
            sigma=baseline_forecast.sigma,
            ensemble_mean=baseline_forecast.ensemble_mean,
            ensemble_variance=baseline_forecast.ensemble_variance,
            calibration=baseline_forecast.calibration,
        )
        xweather_daily_crps = crps_against_observation(daily_proxy, actual)
        xweather_daily_delta = xweather_daily_crps - baseline_crps
        xweather_daily_verdict = improvement_verdict(xweather_daily_delta)

    return {
        "actual": actual,
        "baseline_crps": baseline_crps,
        "hybrid_crps": hybrid_crps,
        "crps_delta": hybrid_crps - baseline_crps,
        "baseline_brier": baseline_bucket["brier"],
        "hybrid_brier": hybrid_bucket["brier"],
        "brier_delta": hybrid_bucket["brier"] - baseline_bucket["brier"],
        "baseline_bucket_hit": baseline_bucket["bucket_hit"],
        "hybrid_bucket_hit": hybrid_bucket["bucket_hit"],
        "baseline_selected_count": len(baseline_orders),
        "hybrid_selected_count": len(hybrid_orders),
        "baseline_simulated_pnl": simulated_order_pnl(event, baseline_orders, actual),
        "hybrid_simulated_pnl": simulated_order_pnl(event, hybrid_orders, actual),
        "xweather_daily_value": xweather_daily_value,
        "xweather_daily_crps": xweather_daily_crps,
        "xweather_daily_crps_delta": xweather_daily_delta,
        "xweather_daily_verdict": xweather_daily_verdict,
    }


def bucket_metrics(*, event: EventConfig, scores: list[BucketScore], actual: float) -> dict[str, float]:
    if not scores:
        return {"brier": 0.0, "bucket_hit": 0.0}
    probability_by_token = {score.bucket.token_id: score.model_probability for score in scores}
    top = max(scores, key=lambda score: score.model_probability)
    actual_token = None
    for bucket in event.buckets:
        if bucket_contains(bucket, actual):
            actual_token = bucket.token_id
            break
    total = 0.0
    for bucket in event.buckets:
        probability = probability_by_token.get(bucket.token_id, 0.0)
        outcome = 1.0 if bucket.token_id == actual_token else 0.0
        total += (probability - outcome) ** 2
    return {
        "brier": total / max(1, len(event.buckets)),
        "bucket_hit": 1.0 if actual_token is not None and top.bucket.token_id == actual_token else 0.0,
    }


def simulated_order_pnl(event: EventConfig, orders: list[PaperOrder], actual: float) -> float:
    buckets_by_token = {bucket.token_id: bucket for bucket in event.buckets}
    pnl = 0.0
    for order in orders:
        bucket = buckets_by_token.get(order.token_id)
        if bucket is None:
            continue
        wins = bucket_contains(bucket, actual)
        if order.side == "SELL":
            pnl += order.notional - (order.size if wins else 0.0)
        else:
            pnl += (order.size if wins else 0.0) - order.notional
    return pnl


def bucket_contains(bucket: TemperatureBucket, actual: float) -> bool:
    lower, upper = bucket.bounds()
    return lower <= actual < upper


def improvement_verdict(delta: float | None) -> str:
    if delta is None:
        return "unknown"
    if delta < -0.02:
        return "helpful"
    if delta > 0.02:
        return "harmful"
    return "neutral"
