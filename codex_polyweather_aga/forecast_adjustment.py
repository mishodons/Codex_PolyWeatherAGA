from __future__ import annotations

from statistics import mean

from .config import EventConfig
from .models import GaussianForecast


def configured_forecast_offset(event: EventConfig) -> float:
    offset = (
        event.station_bias_offset
        + event.settlement_bias_offset
        + event.public_forecast_offset
    )
    if event.alternate_model_offsets:
        offset += mean(event.alternate_model_offsets)
    return offset


def apply_configured_biases(forecast: GaussianForecast, event: EventConfig) -> GaussianForecast:
    offset = configured_forecast_offset(event)
    if offset == 0.0:
        return forecast
    return GaussianForecast(
        event_id=forecast.event_id,
        mu=forecast.mu + offset,
        sigma=forecast.sigma,
        ensemble_mean=forecast.ensemble_mean,
        ensemble_variance=forecast.ensemble_variance,
        calibration=forecast.calibration,
    )
