from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, tzinfo
from math import isfinite
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import EventConfig
from .math_utils import gaussian_cdf, gaussian_interval_probability
from .models import GaussianForecast, TemperatureBucket


@dataclass(frozen=True)
class NowcastState:
    event_id: str
    target_metric: str
    current_high: float | None
    current_low: float | None
    observed_at: datetime | None
    remaining_hours: float
    same_day: bool

    @property
    def is_active(self) -> bool:
        if not self.same_day:
            return False
        if self.target_metric == "temperature_min":
            return self.current_low is not None
        return self.current_high is not None

    @property
    def active_observation(self) -> float | None:
        return self.current_low if self.target_metric == "temperature_min" else self.current_high


def build_nowcast_state(
    event: EventConfig,
    *,
    current_high: float | None,
    current_low: float | None = None,
    observed_at: datetime | None,
    now: datetime | None = None,
) -> NowcastState:
    try:
        timezone: tzinfo = ZoneInfo(event.timezone)
    except ZoneInfoNotFoundError:
        timezone = UTC
    local_now = (now or datetime.now(UTC)).astimezone(timezone)
    same_day = local_now.date() == event.settlement_date
    close_time = datetime.combine(event.settlement_date, time(23, 59), tzinfo=timezone)
    remaining_hours = max(0.0, (close_time - local_now).total_seconds() / 3600.0)
    return NowcastState(
        event_id=event.event_id,
        target_metric=event.target_metric,
        current_high=current_high,
        current_low=current_low,
        observed_at=observed_at,
        remaining_hours=remaining_hours,
        same_day=same_day,
    )


def nowcast_blend_weight(state: NowcastState, configured_weight: float) -> float:
    if not state.is_active:
        return 0.0
    late_day_pressure = 1.0 - min(1.0, state.remaining_hours / 12.0)
    return max(0.0, min(configured_weight, 0.35 + late_day_pressure * configured_weight))


def conditional_high_probability(
    forecast: GaussianForecast,
    bucket: TemperatureBucket,
    state: NowcastState,
    *,
    current_bucket_time_decay_hours: float = 18.0,
) -> float | None:
    if not state.is_active or state.current_high is None:
        return None
    current_high = state.current_high
    lower, upper = bucket.bounds()
    if upper <= current_high:
        return 0.0

    conditional_lower = max(lower, current_high)
    survival = 1.0 - gaussian_cdf(current_high, mu=forecast.mu, sigma=forecast.sigma)
    if survival <= 1e-9 or not isfinite(survival):
        return 1.0 if upper == float("inf") else 0.0
    probability = gaussian_interval_probability(
        conditional_lower,
        upper,
        mu=forecast.mu,
        sigma=forecast.sigma,
    )
    conditional_probability = max(0.0, min(1.0, probability / survival))
    if lower <= current_high < upper:
        exceed_probability = 1.0 - conditional_probability
        time_scale = min(1.0, state.remaining_hours / max(current_bucket_time_decay_hours, 0.1))
        no_break_probability = 1.0 - exceed_probability * time_scale
        return max(conditional_probability, min(1.0, no_break_probability))
    return conditional_probability


def conditional_low_probability(
    forecast: GaussianForecast,
    bucket: TemperatureBucket,
    state: NowcastState,
    *,
    current_bucket_time_decay_hours: float = 18.0,
) -> float | None:
    if not state.is_active or state.current_low is None:
        return None
    current_low = state.current_low
    lower, upper = bucket.bounds()
    if lower >= current_low:
        return 0.0

    conditional_upper = min(upper, current_low)
    denominator = gaussian_cdf(current_low, mu=forecast.mu, sigma=forecast.sigma)
    if denominator <= 1e-9 or not isfinite(denominator):
        return 1.0 if lower == float("-inf") else 0.0
    probability = gaussian_interval_probability(
        lower,
        conditional_upper,
        mu=forecast.mu,
        sigma=forecast.sigma,
    )
    conditional_probability = max(0.0, min(1.0, probability / denominator))
    if lower < current_low <= upper:
        exceed_probability = 1.0 - conditional_probability
        time_scale = min(1.0, state.remaining_hours / max(current_bucket_time_decay_hours, 0.1))
        no_break_probability = 1.0 - exceed_probability * time_scale
        return max(conditional_probability, min(1.0, no_break_probability))
    return conditional_probability


def nowcast_adjusted_probability(
    *,
    raw_probability: float,
    forecast: GaussianForecast,
    bucket: TemperatureBucket,
    state: NowcastState,
    configured_weight: float,
    current_bucket_time_decay_hours: float = 18.0,
) -> tuple[float, float | None]:
    if state.target_metric == "temperature_min":
        conditional = conditional_low_probability(
            forecast,
            bucket,
            state,
            current_bucket_time_decay_hours=current_bucket_time_decay_hours,
        )
    else:
        conditional = conditional_high_probability(
            forecast,
            bucket,
            state,
            current_bucket_time_decay_hours=current_bucket_time_decay_hours,
        )
    if conditional is None:
        return raw_probability, None
    if conditional == 0.0:
        return 0.0, conditional
    weight = nowcast_blend_weight(state, configured_weight)
    adjusted = (1.0 - weight) * raw_probability + weight * conditional
    return max(0.0, min(1.0, adjusted)), conditional
