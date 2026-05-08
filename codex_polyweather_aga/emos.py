from __future__ import annotations

from datetime import UTC, datetime
from math import sqrt

import numpy as np

from .math_utils import gaussian_crps
from .models import CalibrationState, ForecastSnapshot, GaussianForecast

MIN_SIGMA = 0.25
RESIDUAL_ALPHA = 0.15


def fit_gaussian(snapshot: ForecastSnapshot, state: CalibrationState) -> GaussianForecast:
    if not snapshot.ensemble_values:
        raise ValueError("forecast snapshot must include ensemble values")
    ensemble_mean = float(np.mean(snapshot.ensemble_values))
    ensemble_variance = float(np.var(snapshot.ensemble_values))
    mu = state.a + state.residual_bias + state.b * ensemble_mean
    variance = state.c + state.residual_variance + state.d * ensemble_variance
    sigma = max(MIN_SIGMA, sqrt(max(MIN_SIGMA * MIN_SIGMA, variance)))
    return GaussianForecast(
        event_id=snapshot.event_id,
        mu=mu,
        sigma=sigma,
        ensemble_mean=ensemble_mean,
        ensemble_variance=ensemble_variance,
        calibration=state,
    )


def update_calibration(
    state: CalibrationState,
    *,
    forecast_mu: float,
    observed_temperature: float,
    now: datetime | None = None,
) -> CalibrationState:
    residual = observed_temperature - forecast_mu
    if state.sample_count <= 0:
        bias = residual
        residual_variance = 0.0
    else:
        alpha = RESIDUAL_ALPHA
        bias = (1.0 - alpha) * state.residual_bias + alpha * residual
        centered = residual - bias
        residual_variance = (1.0 - alpha) * state.residual_variance + alpha * centered * centered

    return CalibrationState(
        event_id=state.event_id,
        a=state.a,
        b=state.b,
        c=state.c,
        d=state.d,
        residual_bias=bias,
        residual_variance=max(0.0, residual_variance),
        sample_count=state.sample_count + 1,
        updated_at=now or datetime.now(UTC),
    )


def crps_against_observation(forecast: GaussianForecast, observed_temperature: float) -> float:
    return gaussian_crps(
        observation=observed_temperature,
        mu=forecast.mu,
        sigma=forecast.sigma,
    )
