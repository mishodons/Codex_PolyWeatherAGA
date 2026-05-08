from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite

from .config import EventConfig
from .emos import MIN_SIGMA
from .models import GaussianForecast, TafSignal, XWeatherDailyForecast
from .nowcast import NowcastState
from .taf import default_peak_window


@dataclass(frozen=True)
class HybridForecastResult:
    forecast: GaussianForecast
    features: dict[str, float | str | bool | None]


def build_hybrid_forecast(
    *,
    baseline: GaussianForecast,
    event: EventConfig,
    nowcast_state: NowcastState,
    xweather_daily: XWeatherDailyForecast | None,
    taf_signal: TafSignal | None,
    now: datetime | None = None,
) -> HybridForecastResult:
    """Apply a bounded PolyWeather-style intraday adjustment to the copied AGA Gaussian.

    This is intentionally conservative: it uses weather features as a calibration
    overlay, then sends the adjusted Gaussian through the existing AGA scorer and
    allocator.
    """

    current = (now or datetime.now(UTC)).astimezone(default_peak_window(event)[0].tzinfo)
    peak_start, peak_end = default_peak_window(event)
    peak_phase = _peak_phase(current, peak_start, peak_end)
    unit_floor = 2.0 if event.unit == "fahrenheit" else 1.0
    max_mean_adjustment = max(unit_floor, event.bucket_size * 2.0)
    mean_adjustment = 0.0
    sigma_multiplier = 1.0

    xweather_daily_delta = None
    if xweather_daily is not None and xweather_daily.target_value is not None:
        xweather_daily_delta = xweather_daily.target_value - baseline.mu
        mean_adjustment += _clamp(0.35 * xweather_daily_delta, -max_mean_adjustment, max_mean_adjustment)
        if abs(xweather_daily_delta) >= max(unit_floor, event.bucket_size):
            sigma_multiplier += min(0.20, abs(xweather_daily_delta) / max(20.0, 10.0 * event.bucket_size))

    observation_gap = None
    active_observation = nowcast_state.active_observation
    if nowcast_state.is_active and active_observation is not None:
        observation_gap = baseline.mu - active_observation
        if event.target_metric == "temperature_max":
            if active_observation > baseline.mu:
                mean_adjustment += min(max_mean_adjustment, active_observation - baseline.mu)
            elif peak_phase == "past" and observation_gap > 0:
                mean_adjustment -= min(max_mean_adjustment, observation_gap * 0.35)
        elif event.target_metric == "temperature_min":
            if active_observation < baseline.mu:
                mean_adjustment -= min(max_mean_adjustment, baseline.mu - active_observation)
            elif peak_phase == "past" and observation_gap < 0:
                mean_adjustment += min(max_mean_adjustment, abs(observation_gap) * 0.35)

    taf_mean_adjustment = 0.0
    taf_sigma_add = 0.0
    taf_suppression = None
    taf_disruption = None
    if taf_signal is not None and taf_signal.available and event.target_metric != "temperature_min":
        taf_suppression = taf_signal.suppression_level
        taf_disruption = taf_signal.disruption_level
        if taf_signal.suppression_level == "high":
            taf_mean_adjustment -= unit_floor
            taf_sigma_add += 0.20
        elif taf_signal.suppression_level == "medium":
            taf_mean_adjustment -= unit_floor * 0.5
            taf_sigma_add += 0.10
        if taf_signal.disruption_level == "high":
            taf_sigma_add += 0.15
        elif taf_signal.disruption_level == "medium":
            taf_sigma_add += 0.08
        if taf_signal.wind_shift:
            taf_sigma_add += 0.05
        mean_adjustment += taf_mean_adjustment
        sigma_multiplier += taf_sigma_add

    mean_adjustment = _clamp(mean_adjustment, -max_mean_adjustment, max_mean_adjustment)
    sigma_multiplier = _clamp(sigma_multiplier, 0.75, 1.75)
    adjusted_mu = baseline.mu + mean_adjustment
    if event.target_metric == "temperature_max" and active_observation is not None:
        adjusted_mu = max(adjusted_mu, active_observation)
    if event.target_metric == "temperature_min" and active_observation is not None:
        adjusted_mu = min(adjusted_mu, active_observation)
    adjusted_sigma = max(MIN_SIGMA, baseline.sigma * sigma_multiplier)
    if not isfinite(adjusted_sigma):
        adjusted_sigma = baseline.sigma

    return HybridForecastResult(
        forecast=GaussianForecast(
            event_id=baseline.event_id,
            mu=adjusted_mu,
            sigma=adjusted_sigma,
            ensemble_mean=baseline.ensemble_mean,
            ensemble_variance=baseline.ensemble_variance,
            calibration=baseline.calibration,
        ),
        features={
            "engine": "polyweather_aga",
            "xweather_daily_target": None if xweather_daily is None else xweather_daily.target_value,
            "xweather_daily_delta": xweather_daily_delta,
            "observation_gap": observation_gap,
            "peak_phase": peak_phase,
            "taf_suppression": taf_suppression,
            "taf_disruption": taf_disruption,
            "taf_mean_adjustment": taf_mean_adjustment,
            "mean_adjustment": mean_adjustment,
            "sigma_multiplier": sigma_multiplier,
        },
    )


def _peak_phase(current: datetime, peak_start: datetime, peak_end: datetime) -> str:
    if current < peak_start:
        return "before"
    if current <= peak_end:
        return "in_window"
    return "past"


def _clamp(value: float, lower: float, upper: float) -> float:
    return min(max(value, lower), upper)
