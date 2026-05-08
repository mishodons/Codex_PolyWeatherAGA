from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from codex_polyweather_aga.config import BucketConfig, EventConfig, WhaleStrategyConfig
from codex_polyweather_aga.models import CalibrationState, GaussianForecast, OrderBookSnapshot, PaperPosition
from codex_polyweather_aga.nowcast import NowcastState
from codex_polyweather_aga.portfolio import build_payoff_vector, build_probability_weighted_orders
from codex_polyweather_aga.scoring import (
    ADJACENT_HEDGE,
    BucketScore,
    CENTRAL_BUY,
    CHEAP_TAIL_OVERLAY,
    FORECAST_DISAGREEMENT,
    CORE_INTERVAL,
    REQUIRED_NOWCAST_BUCKET,
    STALE_BUCKET,
    score_temperature_buckets,
)


def event(*, strategy: WhaleStrategyConfig | None = None, offset: float = 0.0) -> EventConfig:
    return EventConfig(
        event_id="evt",
        polymarket_slug="slug",
        station_icao="KNYC",
        latitude=40.0,
        longitude=-73.0,
        unit="fahrenheit",
        settlement_date=date(2026, 5, 5),
        bankroll_usdc=1_000.0,
        reviewed=True,
        station_bias_offset=offset,
        strategy=strategy or WhaleStrategyConfig(),
        yes_tokens=[
            BucketConfig(label="71F", lower=70.5, upper=71.5, token_id="tok-71"),
            BucketConfig(label="72F", lower=71.5, upper=72.5, token_id="tok-72"),
            BucketConfig(label="73F", lower=72.5, upper=73.5, token_id="tok-73"),
            BucketConfig(label="74F", lower=73.5, upper=74.5, token_id="tok-74"),
            BucketConfig(label=">= 76F", lower=75.5, token_id="tok-tail"),
        ],
    )


def forecast(*, mu: float = 72.0, sigma: float = 1.2, ensemble_mean: float = 72.0) -> GaussianForecast:
    return GaussianForecast(
        event_id="evt",
        mu=mu,
        sigma=sigma,
        ensemble_mean=ensemble_mean,
        ensemble_variance=1.0,
        calibration=CalibrationState(event_id="evt", sample_count=30),
    )


def inactive_nowcast() -> NowcastState:
    return NowcastState(
        event_id="evt",
        target_metric="temperature_max",
        current_high=None,
        current_low=None,
        observed_at=None,
        remaining_hours=24.0,
        same_day=False,
    )


def books(prices: dict[str, float]) -> dict[str, OrderBookSnapshot]:
    return {
        token: OrderBookSnapshot(
            token_id=token,
            captured_at=datetime.now(UTC),
            best_bid=None,
            best_ask=price,
        )
        for token, price in prices.items()
    }


def test_full_distribution_scoring_buys_expensive_central_bucket_when_edge_positive() -> None:
    evt = event()
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.18,
                "tok-72": 0.24,
                "tok-73": 0.18,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )
    central = next(score for score in scores if score.bucket.label == "72F")
    assert central.should_buy
    assert CENTRAL_BUY in central.diagnostic_labels
    assert central.ask_price == pytest.approx(0.24)
    assert central.edge > 0.0


def test_core_interval_ladder_can_buy_slightly_negative_expensive_core_bucket() -> None:
    evt = event()
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.20,
                "tok-72": 0.34,
                "tok-73": 0.20,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )

    central = next(score for score in scores if score.bucket.label == "72F")

    assert central.should_buy
    assert central.role == CORE_INTERVAL
    assert CORE_INTERVAL in central.diagnostic_labels
    assert central.edge < 0.0


def test_adjacent_hedge_selection_uses_neighboring_positive_edge_bucket() -> None:
    evt = event()
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.18,
                "tok-72": 0.24,
                "tok-73": 0.12,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )
    hedge = next(score for score in scores if score.bucket.label == "73F")
    assert hedge.should_buy
    assert ADJACENT_HEDGE in hedge.diagnostic_labels


def test_tail_overlay_selection_still_buys_meaningfully_underpriced_tail() -> None:
    evt = event()
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=2.0),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.18,
                "tok-72": 0.24,
                "tok-73": 0.18,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )
    tail = next(score for score in scores if score.bucket.label == ">= 76F")
    assert tail.should_buy
    assert tail.role == CHEAP_TAIL_OVERLAY
    assert tail.edge > 0.0025


def test_nowcast_impossible_buckets_are_forced_to_zero_probability() -> None:
    evt = event()
    active_nowcast = NowcastState(
        event_id="evt",
        target_metric="temperature_max",
        current_high=72.6,
        current_low=None,
        observed_at=datetime.now(UTC),
        remaining_hours=4.0,
        same_day=True,
    )
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(),
        nowcast_state=active_nowcast,
        order_books=books(
            {
                "tok-71": 0.01,
                "tok-72": 0.01,
                "tok-73": 0.12,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )
    impossible = next(score for score in scores if score.bucket.label == "72F")
    assert impossible.model_probability == 0.0
    assert not impossible.should_buy


def test_nowcast_current_bucket_can_cover_expensive_negative_edge_core() -> None:
    strategy = WhaleStrategyConfig(
        max_event_exposure_pct=1.0,
        max_city_day_exposure_pct=1.0,
        max_bucket_exposure_pct=1.0,
        nowcast_current_bucket_min_confidence=0.0,
        nowcast_current_bucket_min_probability=0.50,
    )
    evt = event(strategy=strategy)
    active_nowcast = NowcastState(
        event_id="evt",
        target_metric="temperature_max",
        current_high=72.0,
        current_low=None,
        observed_at=datetime.now(UTC),
        remaining_hours=2.0,
        same_day=True,
    )
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=1.2),
        nowcast_state=active_nowcast,
        order_books=books(
                {
                    "tok-71": 0.01,
                    "tok-72": 0.90,
                    "tok-73": 0.05,
                    "tok-74": 0.01,
                    "tok-tail": 0.01,
            }
        ),
    )
    current_bucket = next(score for score in scores if score.bucket.label == "72F")

    assert current_bucket.should_buy
    assert current_bucket.role == REQUIRED_NOWCAST_BUCKET
    assert REQUIRED_NOWCAST_BUCKET in current_bucket.diagnostic_labels
    assert current_bucket.edge < 0.0

    result = build_probability_weighted_orders(scores, event=evt)
    assert any(order.bucket_label == "72F" for order in result.orders if order.side == "BUY")


def test_nowcast_adjusted_probabilities_do_not_sum_above_one() -> None:
    evt = event()
    active_nowcast = NowcastState(
        event_id="evt",
        target_metric="temperature_max",
        current_high=72.0,
        current_low=None,
        observed_at=datetime.now(UTC),
        remaining_hours=1.0,
        same_day=True,
    )
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=1.2),
        nowcast_state=active_nowcast,
        order_books=books(
            {
                "tok-71": 0.01,
                "tok-72": 0.50,
                "tok-73": 0.20,
                "tok-74": 0.05,
                "tok-tail": 0.01,
            }
        ),
    )

    assert sum(score.model_probability for score in scores) <= 1.0 + 1e-9


def test_core_interval_ladder_rejects_ask_sum_above_payout_guard() -> None:
    strategy = WhaleStrategyConfig(
        core_interval_max_ask_sum=0.98,
        central_min_confidence=0.0,
    )
    evt = event(strategy=strategy)
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=1.2),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.35,
                "tok-72": 0.50,
                "tok-73": 0.35,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )

    assert not any(CORE_INTERVAL in score.diagnostic_labels for score in scores)


def test_low_temperature_nowcast_impossible_buckets_are_forced_to_zero_probability() -> None:
    evt = event()
    evt.target_metric = "temperature_min"
    active_nowcast = NowcastState(
        event_id="evt",
        target_metric="temperature_min",
        current_high=None,
        current_low=72.4,
        observed_at=datetime.now(UTC),
        remaining_hours=4.0,
        same_day=True,
    )
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(),
        nowcast_state=active_nowcast,
        order_books=books(
            {
                "tok-71": 0.01,
                "tok-72": 0.01,
                "tok-73": 0.12,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )
    impossible = next(score for score in scores if score.bucket.label == "74F")
    possible = next(score for score in scores if score.bucket.label == "72F")
    assert impossible.model_probability == 0.0
    assert possible.model_probability > 0.0


def test_forecast_disagreement_label_marks_bias_corrected_candidate() -> None:
    evt = event()
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=26.0, sigma=1.2, ensemble_mean=24.6),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.18,
                "tok-72": 0.24,
                "tok-73": 0.18,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )
    assert any(FORECAST_DISAGREEMENT in score.diagnostic_labels for score in scores)


def test_probability_weighted_sizing_respects_basket_level_cap() -> None:
    strategy = WhaleStrategyConfig(max_event_exposure_pct=0.01, max_bucket_exposure_pct=0.01)
    evt = event(strategy=strategy)
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.12,
                "tok-72": 0.20,
                "tok-73": 0.12,
                "tok-74": 0.04,
                "tok-tail": 0.01,
            }
        ),
    )
    result = build_probability_weighted_orders(scores, event=evt)
    assert sum(order.notional for order in result.orders) <= 10.0 + 1e-9


def test_target_payout_ladder_builds_near_equal_shares_across_selected_buckets() -> None:
    strategy = WhaleStrategyConfig(
        max_event_exposure_pct=1.0,
        max_city_day_exposure_pct=1.0,
        max_bucket_exposure_pct=1.0,
        target_payout_usdc=100.0,
        sizing_mode="target_payout_ladder",
    )
    evt = event(strategy=strategy)
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=1.8),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.18,
                "tok-72": 0.12,
                "tok-73": 0.06,
                "tok-74": 0.015,
                "tok-tail": 0.01,
            }
        ),
    )
    result = build_probability_weighted_orders(scores, event=evt)
    buy_orders = [order for order in result.orders if order.side == "BUY"]
    assert len(buy_orders) >= 2
    sizes = [order.size for order in buy_orders]
    assert max(sizes) - min(sizes) < 1e-6


def test_core_interval_ladder_equalizes_shares_across_mixed_price_buckets() -> None:
    strategy = WhaleStrategyConfig(
        max_event_exposure_pct=1.0,
        max_city_day_exposure_pct=1.0,
        max_bucket_exposure_pct=1.0,
        target_payout_usdc=100.0,
        sizing_mode="target_payout_ladder",
    )
    evt = event(strategy=strategy)
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=1.2),
        nowcast_state=inactive_nowcast(),
        order_books=books(
            {
                "tok-71": 0.20,
                "tok-72": 0.34,
                "tok-73": 0.20,
                "tok-74": 0.06,
                "tok-tail": 0.01,
            }
        ),
    )

    result = build_probability_weighted_orders(scores, event=evt)

    interval_orders = [order for order in result.orders if order.role == CORE_INTERVAL]
    assert len(interval_orders) >= 3
    sizes = [order.size for order in interval_orders]
    assert max(sizes) - min(sizes) < 1e-6
    assert {order.price for order in interval_orders} >= {0.20, 0.34}


def test_payoff_guard_rejects_new_buys_that_leave_every_owned_bucket_negative() -> None:
    evt = event(
        strategy=WhaleStrategyConfig(
            max_event_exposure_pct=1.0,
            max_city_day_exposure_pct=1.0,
            max_bucket_exposure_pct=1.0,
        )
    )
    score = BucketScore(
        event_id=evt.event_id,
        bucket=evt.buckets[2],
        raw_probability=0.25,
        model_probability=0.25,
        nowcast_probability=None,
        ask_price=0.01,
        bid_price=None,
        edge=0.24,
        expected_value=0.24,
        implied_odds_edge=24.0,
        confidence_score=1.0,
        confidence_adjusted_edge=0.24,
        z_score=0.0,
        role=STALE_BUCKET,
        diagnostic_labels=(STALE_BUCKET,),
        rejected_reason=None,
        captured_at=datetime.now(UTC),
    )
    positions = {
        "tok-72": PaperPosition(
            event_id=evt.event_id,
            token_id="tok-72",
            bucket_label="72F",
            net_size=10.0,
            net_cost=200.0,
            avg_entry_price=20.0,
            last_role=CORE_INTERVAL,
        )
    }

    result = build_probability_weighted_orders([score], event=evt, existing_positions=positions)

    assert [order for order in result.orders if order.side == "BUY"] == []
    assert any("payoff guard rejected" in reason for reason in result.rejected_reasons)


def test_tail_prune_generates_paper_sell_when_probability_collapses() -> None:
    strategy = WhaleStrategyConfig(
        max_event_exposure_pct=1.0,
        max_city_day_exposure_pct=1.0,
        max_bucket_exposure_pct=1.0,
        tail_prune_probability=0.01,
        min_trade_notional_usdc=0.01,
    )
    evt = event(strategy=strategy)
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=1.0),
        nowcast_state=inactive_nowcast(),
        order_books={
            **books({"tok-71": 0.18, "tok-72": 0.12, "tok-73": 0.06, "tok-74": 0.02}),
            "tok-tail": OrderBookSnapshot(
                token_id="tok-tail",
                captured_at=datetime.now(UTC),
                best_bid=0.011,
                best_ask=0.02,
            ),
        },
    )
    positions = {
        "tok-tail": PaperPosition(
            event_id=evt.event_id,
            token_id="tok-tail",
            bucket_label=">= 76F",
            net_size=100.0,
            net_cost=1.0,
            avg_entry_price=0.01,
            last_role=CHEAP_TAIL_OVERLAY,
        )
    }
    result = build_probability_weighted_orders(scores, event=evt, existing_positions=positions)
    sells = [order for order in result.orders if order.side == "SELL"]
    assert sells
    assert sells[0].role == "pruned tail"


def test_tail_prune_does_not_sell_only_because_bid_is_profitable() -> None:
    strategy = WhaleStrategyConfig(
        max_event_exposure_pct=1.0,
        max_city_day_exposure_pct=1.0,
        max_bucket_exposure_pct=1.0,
        tail_prune_probability=0.001,
        min_trade_notional_usdc=0.01,
    )
    evt = event(strategy=strategy)
    scores = score_temperature_buckets(
        event=evt,
        forecast=forecast(mu=72.0, sigma=3.0),
        nowcast_state=inactive_nowcast(),
        order_books={
            **books({"tok-71": 0.18, "tok-72": 0.12, "tok-73": 0.06, "tok-74": 0.02}),
            "tok-tail": OrderBookSnapshot(
                token_id="tok-tail",
                captured_at=datetime.now(UTC),
                best_bid=0.02,
                best_ask=0.02,
            ),
        },
    )
    positions = {
        "tok-tail": PaperPosition(
            event_id=evt.event_id,
            token_id="tok-tail",
            bucket_label=">= 76F",
            net_size=100.0,
            net_cost=1.0,
            avg_entry_price=0.01,
            last_role=CHEAP_TAIL_OVERLAY,
        )
    }
    result = build_probability_weighted_orders(scores, event=evt, existing_positions=positions)

    assert [order for order in result.orders if order.side == "SELL"] == []


def test_payoff_vector_reports_bucket_win_and_outside_loss() -> None:
    evt = event()
    vector = build_payoff_vector(
        evt,
        {
            "tok-72": PaperPosition(
                event_id=evt.event_id,
                token_id="tok-72",
                bucket_label="72F",
                net_size=100.0,
                net_cost=20.0,
                avg_entry_price=0.20,
            )
        },
    )
    owned = next(row for row in vector if row["bucket"] == "72F")
    outside = next(row for row in vector if row["bucket"] == "outside owned buckets")
    assert owned["pnl_if_wins"] == pytest.approx(80.0)
    assert outside["pnl_if_wins"] == pytest.approx(-20.0)
