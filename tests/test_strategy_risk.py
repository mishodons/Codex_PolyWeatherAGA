from __future__ import annotations

from datetime import UTC, datetime

from codex_polyweather_aga.models import CalibrationState, GaussianForecast, OrderBookSnapshot, TemperatureBucket
from codex_polyweather_aga.risk import MAX_EVENT_EXPOSURE_PCT, fractional_kelly_notional, size_ladder_orders
from codex_polyweather_aga.strategy import build_ladder_candidates


def forecast() -> GaussianForecast:
    return GaussianForecast(
        event_id="evt",
        mu=72.0,
        sigma=2.0,
        ensemble_mean=72.0,
        ensemble_variance=1.0,
        calibration=CalibrationState(event_id="evt"),
    )


def test_strategy_selects_cheap_positive_edge_tail_bucket() -> None:
    bucket = TemperatureBucket(label=">= 76F", lower=75.5, token_id="tok")
    candidates, skipped = build_ladder_candidates(
        event_id="evt",
        forecast=forecast(),
        buckets=(bucket,),
        order_books={
            "tok": OrderBookSnapshot(
                token_id="tok",
                captured_at=datetime.now(UTC),
                best_bid=None,
                best_ask=0.01,
            )
        },
    )
    assert skipped == []
    assert len(candidates) == 1
    assert candidates[0].implied_edge > 0.0025
    assert candidates[0].z_score > 1.5


def test_strategy_skips_inside_distribution_bucket() -> None:
    bucket = TemperatureBucket(label="72F", lower=71.5, upper=72.5, token_id="tok")
    candidates, skipped = build_ladder_candidates(
        event_id="evt",
        forecast=forecast(),
        buckets=(bucket,),
        order_books={
            "tok": OrderBookSnapshot(
                token_id="tok",
                captured_at=datetime.now(UTC),
                best_bid=None,
                best_ask=0.01,
            )
        },
    )
    assert candidates == []
    assert "inside tail threshold" in skipped[0]


def test_fractional_kelly_and_event_cap() -> None:
    notional = fractional_kelly_notional(bankroll_usdc=1000.0, model_probability=0.05, price=0.01)
    assert notional > 0.0
    bucket = TemperatureBucket(label=">= 76F", lower=75.5, token_id="tok")
    candidates, _ = build_ladder_candidates(
        event_id="evt",
        forecast=forecast(),
        buckets=(bucket,),
        order_books={
            "tok": OrderBookSnapshot(
                token_id="tok",
                captured_at=datetime.now(UTC),
                best_bid=None,
                best_ask=0.01,
            )
        },
    )
    orders = size_ladder_orders(candidates, bankroll_usdc=1000.0)
    assert sum(order.notional for order in orders) <= 1000.0 * MAX_EVENT_EXPOSURE_PCT + 1e-9
