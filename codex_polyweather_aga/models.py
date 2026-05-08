from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import inf
from typing import Any, Literal

TemperatureUnit = Literal["fahrenheit", "celsius"]
TargetMetric = Literal["temperature_max", "temperature_min", "temperature_mean"]


@dataclass(frozen=True)
class TemperatureBucket:
    label: str
    token_id: str
    lower: float | None = None
    upper: float | None = None

    def bounds(self) -> tuple[float, float]:
        lower = -inf if self.lower is None else self.lower
        upper = inf if self.upper is None else self.upper
        return lower, upper

    def center_for_z(self) -> float:
        lower, upper = self.bounds()
        if lower == -inf:
            return upper
        if upper == inf:
            return lower
        return (lower + upper) / 2.0


@dataclass(frozen=True)
class ForecastSnapshot:
    event_id: str
    as_of: datetime
    target_date: str
    ensemble_values: tuple[float, ...]
    ensemble_mean: float
    ensemble_variance: float


@dataclass(frozen=True)
class XWeatherDailyForecast:
    event_id: str
    as_of: datetime
    target_date: str
    target_value: float
    high: float | None
    low: float | None
    mean: float | None
    humidity: float | None = None
    precipitation_probability: float | None = None
    wind_direction: str | None = None
    wind_direction_degrees: float | None = None
    wind_speed: float | None = None
    cloud_cover: float | None = None
    raw_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class MetarObservation:
    station_icao: str
    observed_at: datetime
    temperature: float
    raw_text: str


@dataclass(frozen=True)
class TafMarker:
    marker_type: str
    start_local: str
    end_local: str
    suppression_level: str
    summary: str


@dataclass(frozen=True)
class TafSignal:
    available: bool
    source: str
    raw_taf: str
    issue_time: str | None
    valid_time_from: str | None
    valid_time_to: str | None
    peak_window: str
    suppression_level: str
    disruption_level: str
    wind_shift: bool
    wind_regimes: tuple[str, ...]
    low_ceiling_ft: int | None
    ceiling_cover: str | None
    markers: tuple[TafMarker, ...] = ()


@dataclass(frozen=True)
class TafReport:
    event_id: str
    station_icao: str
    fetched_at: datetime
    issue_time: str | None
    valid_time_from: str | None
    valid_time_to: str | None
    raw_taf: str
    signal: TafSignal | None


@dataclass(frozen=True)
class CalibrationState:
    event_id: str
    a: float = 0.0
    b: float = 1.0
    c: float = 4.0
    d: float = 1.0
    residual_bias: float = 0.0
    residual_variance: float = 0.0
    sample_count: int = 0
    updated_at: datetime | None = None


@dataclass(frozen=True)
class GaussianForecast:
    event_id: str
    mu: float
    sigma: float
    ensemble_mean: float
    ensemble_variance: float
    calibration: CalibrationState


@dataclass(frozen=True)
class OrderBookSnapshot:
    token_id: str
    captured_at: datetime
    best_bid: float | None
    best_ask: float | None
    last_trade_price: float | None = None

    @property
    def executable_yes_price(self) -> float | None:
        return self.best_ask if self.best_ask is not None else self.last_trade_price


@dataclass(frozen=True)
class LadderCandidate:
    event_id: str
    bucket: TemperatureBucket
    model_probability: float
    market_price: float
    implied_edge: float
    z_score: float
    captured_at: datetime


@dataclass(frozen=True)
class PaperOrder:
    event_id: str
    token_id: str
    bucket_label: str
    price: float
    size: float
    notional: float
    model_probability: float
    implied_edge: float
    z_score: float
    created_at: datetime
    expected_value: float = 0.0
    confidence_score: float = 0.0
    confidence_adjusted_edge: float = 0.0
    role: str = "legacy_tail"
    diagnostic_labels: tuple[str, ...] = ()
    simulated_fill: bool = True
    side: Literal["BUY", "SELL"] = "BUY"


@dataclass(frozen=True)
class PaperPosition:
    event_id: str
    token_id: str
    bucket_label: str
    net_size: float
    net_cost: float
    avg_entry_price: float | None
    last_role: str | None = None


@dataclass(frozen=True)
class EventRunSummary:
    event_id: str
    selected_count: int
    skipped_count: int
    grid_capital_outlay: float
    crps: float | None
    max_implied_edge: float | None
    forecast_mu: float
    forecast_sigma: float
    scored_bucket_count: int = 0
    candidate_count: int = 0
    central_buy_count: int = 0
    adjacent_hedge_count: int = 0
    tail_overlay_count: int = 0
