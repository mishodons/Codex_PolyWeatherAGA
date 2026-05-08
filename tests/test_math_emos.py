from __future__ import annotations

from datetime import UTC, datetime

import pytest

from codex_polyweather_aga.emos import fit_gaussian, update_calibration
from codex_polyweather_aga.math_utils import gaussian_crps, gaussian_interval_probability
from codex_polyweather_aga.models import CalibrationState, ForecastSnapshot


def test_gaussian_bucket_probability_integrates_center_mass() -> None:
    probability = gaussian_interval_probability(-1.0, 1.0, mu=0.0, sigma=1.0)
    assert probability == pytest.approx(0.682689, rel=1e-5)


def test_crps_for_observation_at_mean_has_known_value() -> None:
    assert gaussian_crps(observation=0.0, mu=0.0, sigma=1.0) == pytest.approx(
        0.233695,
        rel=1e-5,
    )


def test_emos_fit_uses_rolling_prior_terms() -> None:
    snapshot = ForecastSnapshot(
        event_id="evt",
        as_of=datetime.now(UTC),
        target_date="2026-05-05",
        ensemble_values=(70.0, 72.0, 74.0),
        ensemble_mean=72.0,
        ensemble_variance=8.0 / 3.0,
    )
    state = CalibrationState(event_id="evt", residual_bias=-1.0, residual_variance=1.0)
    forecast = fit_gaussian(snapshot, state)
    assert forecast.mu == pytest.approx(71.0)
    assert forecast.sigma > 2.0


def test_calibration_update_records_first_residual_as_bias() -> None:
    state = CalibrationState(event_id="evt")
    updated = update_calibration(
        state,
        forecast_mu=70.0,
        observed_temperature=72.5,
        now=datetime(2026, 5, 5, tzinfo=UTC),
    )
    assert updated.sample_count == 1
    assert updated.residual_bias == pytest.approx(2.5)
    assert updated.updated_at == datetime(2026, 5, 5, tzinfo=UTC)
