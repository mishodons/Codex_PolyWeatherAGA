from __future__ import annotations

import tomllib
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from .models import TargetMetric, TemperatureBucket, TemperatureUnit


class BucketConfig(BaseModel):
    label: str
    token_id: str
    lower: float | None = None
    upper: float | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> "BucketConfig":
        if self.lower is None and self.upper is None:
            raise ValueError("bucket must define at least one bound")
        if self.lower is not None and self.upper is not None and self.lower >= self.upper:
            raise ValueError("bucket lower bound must be below upper bound")
        return self

    def to_model(self) -> TemperatureBucket:
        return TemperatureBucket(
            label=self.label,
            token_id=self.token_id,
            lower=self.lower,
            upper=self.upper,
        )


class WhaleStrategyConfig(BaseModel):
    mode: Literal["tail_only", "whale_full_distribution"] = "whale_full_distribution"
    sizing_mode: Literal["kelly", "target_payout_ladder", "hybrid"] = "target_payout_ladder"
    max_event_exposure_pct: float = 1.0
    max_city_day_exposure_pct: float = 1.0
    max_bucket_exposure_pct: float = 0.10
    max_cost_per_basket_usdc: float | None = 1000.0
    min_trade_notional_usdc: float = 0.01
    target_payout_usdc: float = 125.0
    tail_target_payout_pct: float = 1.0
    target_payout_confidence_floor: float = 0.35
    core_interval_enabled: bool = True
    core_interval_min_probability: float = 0.60
    core_interval_max_bucket_count: int = 5
    core_interval_max_ask: float = 0.98
    core_interval_max_ask_sum: float = 0.98
    core_interval_min_total_edge: float = -0.30
    core_interval_max_individual_negative_edge: float = 0.75
    core_interval_min_bucket_probability: float = 0.03
    no_hole_ladder_enabled: bool = True
    nowcast_current_bucket_enabled: bool = True
    nowcast_current_bucket_min_probability: float = 0.45
    nowcast_current_bucket_min_confidence: float = 0.35
    nowcast_current_bucket_max_ask: float = 0.99
    nowcast_current_bucket_time_decay_hours: float = 18.0
    stale_budget_scale_when_core_interval: float = 0.40
    tail_budget_scale_when_core_interval: float = 0.35
    off_window_new_position_scale: float = 1.0
    trade_window_start_hour: int = 0
    trade_window_end_hour: int = 23
    tail_prune_probability: float = 0.001
    tail_prune_fraction: float = 0.25
    tail_prune_min_profit: float = 0.0005
    min_edge: float = 0.0025
    min_confidence_adjusted_edge: float = 0.001
    central_min_edge: float = 0.004
    central_min_confidence: float = 0.55
    central_max_price: float = 0.95
    adjacent_width: int = 1
    adjacent_min_edge: float = 0.0025
    adjacent_max_price: float = 0.55
    cheap_tail_max_price: float = 0.015
    tail_min_abs_z: float = 1.5
    tail_min_edge: float = 0.0025
    stale_edge_threshold: float = 0.02
    nowcast_min_edge: float = 0.0025
    nowcast_blend_weight: float = 0.75
    forecast_disagreement_threshold: float = 1.0
    central_kelly_fraction: float = 0.08
    adjacent_kelly_fraction: float = 0.12
    tail_kelly_fraction: float = 0.25
    opportunistic_kelly_fraction: float = 0.16
    central_budget_pct: float = 0.50
    adjacent_budget_pct: float = 0.30
    tail_budget_pct: float = 0.20
    opportunistic_budget_pct: float = 0.25
    full_basket_edge_threshold: float = 0.001

    @field_validator(
        "max_event_exposure_pct",
        "max_city_day_exposure_pct",
        "max_bucket_exposure_pct",
        "central_max_price",
        "adjacent_max_price",
        "cheap_tail_max_price",
        "nowcast_blend_weight",
        "tail_target_payout_pct",
        "target_payout_confidence_floor",
        "core_interval_min_probability",
        "core_interval_max_ask",
        "core_interval_max_ask_sum",
        "core_interval_max_individual_negative_edge",
        "core_interval_min_bucket_probability",
        "nowcast_current_bucket_min_probability",
        "nowcast_current_bucket_min_confidence",
        "nowcast_current_bucket_max_ask",
        "stale_budget_scale_when_core_interval",
        "tail_budget_scale_when_core_interval",
        "off_window_new_position_scale",
        "tail_prune_fraction",
        "central_kelly_fraction",
        "adjacent_kelly_fraction",
        "tail_kelly_fraction",
        "opportunistic_kelly_fraction",
        "central_budget_pct",
        "adjacent_budget_pct",
        "tail_budget_pct",
        "opportunistic_budget_pct",
    )
    @classmethod
    def validate_fraction(cls, value: float, info: ValidationInfo) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"{info.field_name} must be between 0 and 1")
        return value

    @field_validator(
        "min_edge",
        "min_confidence_adjusted_edge",
        "central_min_edge",
        "adjacent_min_edge",
        "tail_min_edge",
        "stale_edge_threshold",
        "nowcast_min_edge",
        "forecast_disagreement_threshold",
        "tail_min_abs_z",
        "min_trade_notional_usdc",
        "target_payout_usdc",
        "nowcast_current_bucket_time_decay_hours",
        "tail_prune_probability",
        "tail_prune_min_profit",
    )
    @classmethod
    def validate_non_negative(cls, value: float, info: ValidationInfo) -> float:
        if value < 0:
            raise ValueError(f"{info.field_name} must be non-negative")
        return value

    @field_validator("trade_window_start_hour", "trade_window_end_hour")
    @classmethod
    def validate_hour(cls, value: int, info: ValidationInfo) -> int:
        if not 0 <= value <= 23:
            raise ValueError(f"{info.field_name} must be between 0 and 23")
        return value

    @field_validator("adjacent_width")
    @classmethod
    def validate_adjacent_width(cls, value: int) -> int:
        if value < 0:
            raise ValueError("adjacent_width must be non-negative")
        return value

    @field_validator("core_interval_max_bucket_count")
    @classmethod
    def validate_core_interval_max_bucket_count(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("core_interval_max_bucket_count must be positive")
        return value

    @field_validator("max_cost_per_basket_usdc")
    @classmethod
    def validate_optional_cost_cap(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("max_cost_per_basket_usdc must be positive when set")
        return value


class EventConfig(BaseModel):
    event_id: str
    title: str | None = None
    polymarket_slug: str
    condition_id: str | None = None
    station_icao: str
    latitude: float
    longitude: float
    timezone: str = "UTC"
    unit: TemperatureUnit = "fahrenheit"
    target_metric: TargetMetric = "temperature_max"
    settlement_date: date
    bucket_size: float = 1.0
    bankroll_usdc: float = 1_000.0
    reviewed: bool = False
    station_bias_offset: float = 0.0
    settlement_bias_offset: float = 0.0
    public_forecast_offset: float = 0.0
    alternate_model_offsets: list[float] = Field(default_factory=list)
    strategy: WhaleStrategyConfig = Field(default_factory=WhaleStrategyConfig)
    yes_tokens: list[BucketConfig] = Field(default_factory=list)

    @field_validator("station_icao")
    @classmethod
    def uppercase_station(cls, value: str) -> str:
        return value.upper()

    @field_validator("bucket_size", "bankroll_usdc")
    @classmethod
    def positive_number(cls, value: float, info: ValidationInfo) -> float:
        if value <= 0:
            raise ValueError(f"{info.field_name} must be positive")
        return value

    @model_validator(mode="after")
    def validate_reviewed_tokens(self) -> "EventConfig":
        if self.reviewed and not self.yes_tokens:
            raise ValueError("reviewed events must include yes_tokens")
        return self

    @property
    def buckets(self) -> tuple[TemperatureBucket, ...]:
        return tuple(token.to_model() for token in self.yes_tokens)


class RuntimeConfig(BaseModel):
    db_path: Path = Path("data/codex_polyweather_aga.sqlite")
    metrics_path: Path = Path("logs/polyweather_metrics.jsonl")
    offline_fixture: bool = False
    market_data_mode: Literal["rest", "websocket"] = "websocket"
    clob_websocket_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    clob_websocket_warmup_seconds: float = 8.0
    clob_websocket_ping_seconds: float = 10.0
    clob_websocket_reconnect_seconds: float = 5.0
    forecast_refresh_seconds: int = 300
    metar_refresh_seconds: int = 60
    auto_discover_events_enabled: bool = True
    auto_discover_interval_seconds: int = 60
    auto_discover_max_events: int | None = None
    market_update_debounce_seconds: float = 2.0
    poll_interval_seconds: int = 300
    metrics_host: str = "127.0.0.1"
    metrics_port: int = 8765
    shared_forecast_enabled: bool = True
    shared_forecast_json_path: Path = Path("../shared_weather/polyweather_aga_latest_forecasts.json")
    shared_forecast_jsonl_path: Path = Path("../shared_weather/polyweather_aga_forecast_updates.jsonl")
    shared_forecast_sqlite_path: Path = Path("../shared_weather/polyweather_aga_weather_forecasts.sqlite")
    hybrid_enabled: bool = True
    xweather_daily_enabled: bool = True
    taf_enabled: bool = True
    benchmark_mode: Literal[
        "shadow_live_plus_replay",
        "replay_only",
        "shadow_live_only",
    ] = "shadow_live_plus_replay"
    baseline_engine: str = "codex_aga_snapshot"
    hybrid_engine: str = "polyweather_aga"

    @field_validator(
        "poll_interval_seconds",
        "forecast_refresh_seconds",
        "metar_refresh_seconds",
        "auto_discover_interval_seconds",
    )
    @classmethod
    def validate_interval(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("interval values must be positive")
        return value

    @field_validator("auto_discover_max_events")
    @classmethod
    def validate_optional_max_events(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("auto_discover_max_events must be positive when set")
        return value

    @field_validator(
        "clob_websocket_warmup_seconds",
        "clob_websocket_ping_seconds",
        "clob_websocket_reconnect_seconds",
        "market_update_debounce_seconds",
    )
    @classmethod
    def validate_seconds(cls, value: float, info: ValidationInfo) -> float:
        if value <= 0:
            raise ValueError(f"{info.field_name} must be positive")
        return value


class AppConfig(BaseModel):
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    events: list[EventConfig] = Field(default_factory=list)

    @field_validator("events")
    @classmethod
    def require_events(cls, value: list[EventConfig]) -> list[EventConfig]:
        if not value:
            raise ValueError("at least one event must be configured")
        return value


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    with config_path.open("rb") as fh:
        raw = tomllib.load(fh)
    return AppConfig.model_validate(raw)


def config_mode(config: AppConfig) -> Literal["fixture", "public-rest", "public-websocket"]:
    if config.runtime.offline_fixture:
        return "fixture"
    if config.runtime.market_data_mode == "websocket":
        return "public-websocket"
    return "public-rest"
