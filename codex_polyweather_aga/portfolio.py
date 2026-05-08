from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import EventConfig
from .models import PaperOrder, PaperPosition
from .scoring import (
    ADJACENT_HEDGE,
    CENTRAL_BUY,
    CHEAP_TAIL_OVERLAY,
    CORE_BUCKET,
    CORE_INTERVAL,
    IMPOSSIBLE_BUCKET,
    NOWCAST_REPRICING,
    PRUNED_TAIL,
    REQUIRED_NOWCAST_BUCKET,
    STALE_BUCKET,
    BucketScore,
)


@dataclass(frozen=True)
class LadderBuildResult:
    orders: list[PaperOrder]
    rejected_reasons: list[str]
    selected_scores: list[BucketScore]
    scored_count: int
    payoff_vector: list[dict[str, object]]


def build_probability_weighted_orders(
    scores: list[BucketScore],
    *,
    event: EventConfig,
    existing_event_exposure: float = 0.0,
    existing_positions: dict[str, PaperPosition] | None = None,
    now: datetime | None = None,
    allow_new_buys: bool = True,
    new_buy_block_reason: str | None = None,
) -> LadderBuildResult:
    positions = existing_positions or {}
    bankroll = event.bankroll_usdc
    hard_cap = min(
        bankroll * event.strategy.max_event_exposure_pct,
        bankroll * event.strategy.max_city_day_exposure_pct,
    )
    if event.strategy.max_cost_per_basket_usdc is not None:
        hard_cap = min(hard_cap, event.strategy.max_cost_per_basket_usdc)
    remaining = max(0.0, hard_cap - existing_event_exposure)
    created_at = now or datetime.now(UTC)
    selected = [score for score in scores if score.should_buy]
    rejected = [
        f"{score.bucket.label}: {score.rejected_reason}"
        for score in scores
        if score.rejected_reason is not None
    ]
    orders: list[PaperOrder] = _build_tail_prune_orders(
        scores=scores,
        event=event,
        positions=positions,
        created_at=created_at,
    )
    if not allow_new_buys:
        reason = new_buy_block_reason or "new buys blocked"
        rejected.extend(f"{score.bucket.label}: {reason}" for score in selected)
        return LadderBuildResult(
            orders,
            rejected,
            [],
            len(scores),
            build_payoff_vector(event, positions, orders),
        )
    if remaining <= 0.0:
        rejected.extend(f"{score.bucket.label}: basket exposure cap exhausted" for score in selected)
        return LadderBuildResult(
            orders,
            rejected,
            [],
            len(scores),
            build_payoff_vector(event, positions, orders),
        )

    has_core_interval = any(CORE_INTERVAL in score.diagnostic_labels for score in selected)
    remaining *= _local_window_scale(event, created_at)
    stale_scale = event.strategy.stale_budget_scale_when_core_interval if has_core_interval else 1.0
    tail_scale = event.strategy.tail_budget_scale_when_core_interval if has_core_interval else 1.0
    role_remaining = {
        CORE_INTERVAL: remaining * event.strategy.central_budget_pct,
        REQUIRED_NOWCAST_BUCKET: remaining * event.strategy.central_budget_pct,
        CORE_BUCKET: remaining * event.strategy.central_budget_pct,
        CENTRAL_BUY: remaining * event.strategy.central_budget_pct,
        ADJACENT_HEDGE: remaining * event.strategy.adjacent_budget_pct,
        CHEAP_TAIL_OVERLAY: remaining * event.strategy.tail_budget_pct * tail_scale,
        NOWCAST_REPRICING: remaining * event.strategy.opportunistic_budget_pct,
        STALE_BUCKET: remaining * event.strategy.opportunistic_budget_pct * stale_scale,
    }
    per_bucket_cap = bankroll * event.strategy.max_bucket_exposure_pct
    selected_scores: list[BucketScore] = []

    if has_core_interval:
        interval_orders, interval_scores, spent = _build_core_interval_orders(
            selected,
            event=event,
            positions=positions,
            created_at=created_at,
            budget=min(remaining, role_remaining[CORE_INTERVAL]),
            per_bucket_cap=per_bucket_cap,
        )
        orders.extend(interval_orders)
        selected_scores.extend(interval_scores)
        remaining = max(0.0, remaining - spent)
        role_remaining[CORE_INTERVAL] = max(0.0, role_remaining[CORE_INTERVAL] - spent)

    ordered_tokens = {order.token_id for order in orders if order.side == "BUY"}
    remaining_selected = [score for score in selected if score.bucket.token_id not in ordered_tokens]
    for score in sorted(
        remaining_selected,
        key=lambda candidate: _allocation_priority(candidate, has_core_interval=has_core_interval),
        reverse=True,
    ):
        ask = score.ask_price
        if ask is None:
            continue
        role = _primary_role(score)
        available_for_role = role_remaining.get(role, remaining)
        requested = _requested_notional(score, event, positions)
        notional = min(remaining, available_for_role, per_bucket_cap, requested)
        if notional < event.strategy.min_trade_notional_usdc:
            rejected.append(f"{score.bucket.label}: role/bucket cap exhausted")
            continue
        orders.append(
            PaperOrder(
                event_id=score.event_id,
                token_id=score.bucket.token_id,
                bucket_label=score.bucket.label,
                price=ask,
                size=notional / ask,
                notional=notional,
                model_probability=score.model_probability,
                implied_edge=score.edge,
                z_score=score.z_score,
                created_at=created_at,
                expected_value=score.expected_value,
                confidence_score=score.confidence_score,
                confidence_adjusted_edge=score.confidence_adjusted_edge,
                role=role,
                diagnostic_labels=score.diagnostic_labels,
                simulated_fill=True,
                side="BUY",
            )
        )
        selected_scores.append(score)
        remaining -= notional
        role_remaining[role] = max(0.0, role_remaining.get(role, 0.0) - notional)
        if remaining <= 1e-9:
            break

    payoff_vector = build_payoff_vector(event, positions, orders)
    if _all_owned_bucket_payouts_negative(payoff_vector):
        rejected_buy_orders = [order for order in orders if order.side == "BUY"]
        if rejected_buy_orders:
            rejected.extend(
                f"{order.bucket_label}: payoff guard rejected all-negative owned basket"
                for order in rejected_buy_orders
            )
            rejected_tokens = {order.token_id for order in rejected_buy_orders}
            orders = [order for order in orders if order.side != "BUY"]
            selected_scores = [
                score for score in selected_scores if score.bucket.token_id not in rejected_tokens
            ]
            payoff_vector = build_payoff_vector(event, positions, orders)

    return LadderBuildResult(
        orders,
        rejected,
        selected_scores,
        len(scores),
        payoff_vector,
    )


def build_payoff_vector(
    event: EventConfig,
    positions: dict[str, PaperPosition],
    pending_orders: list[PaperOrder] | None = None,
) -> list[dict[str, object]]:
    net_sizes: dict[str, float] = {}
    net_costs: dict[str, float] = {}
    for token_id, position in positions.items():
        net_sizes[token_id] = position.net_size
        net_costs[token_id] = position.net_cost
    for order in pending_orders or []:
        net_sizes[order.token_id] = net_sizes.get(order.token_id, 0.0) + (
            order.size if order.side == "BUY" else -order.size
        )
        net_costs[order.token_id] = net_costs.get(order.token_id, 0.0) + order.notional

    net_cost = sum(net_costs.values())
    vector: list[dict[str, object]] = []
    for bucket in event.buckets:
        net_size = net_sizes.get(bucket.token_id, 0.0)
        vector.append(
            {
                "bucket": bucket.label,
                "token_id": bucket.token_id,
                "net_shares": net_size,
                "pnl_if_wins": net_size - net_cost,
            }
        )
    vector.append(
        {
            "bucket": "outside owned buckets",
            "token_id": None,
            "net_shares": 0.0,
            "pnl_if_wins": -net_cost,
        }
    )
    return vector


def _all_owned_bucket_payouts_negative(payoff_vector: list[dict[str, object]]) -> bool:
    owned_pnls: list[float] = []
    for row in payoff_vector:
        net_shares = row.get("net_shares")
        pnl_if_wins = row.get("pnl_if_wins")
        if row.get("token_id") is None:
            continue
        if not isinstance(net_shares, int | float) or not isinstance(pnl_if_wins, int | float):
            continue
        if float(net_shares) > 1e-9:
            owned_pnls.append(float(pnl_if_wins))
    return bool(owned_pnls) and all(pnl < 0.0 for pnl in owned_pnls)


def _allocation_priority(score: BucketScore, *, has_core_interval: bool = False) -> float:
    role_bonus = {
        CORE_INTERVAL: 1.60,
        REQUIRED_NOWCAST_BUCKET: 1.75,
        CORE_BUCKET: 1.30,
        CENTRAL_BUY: 1.25,
        ADJACENT_HEDGE: 1.05,
        NOWCAST_REPRICING: 1.15,
        STALE_BUCKET: 0.65 if has_core_interval else 1.10,
        CHEAP_TAIL_OVERLAY: 0.55 if has_core_interval else 0.90,
    }.get(_primary_role(score), 0.75)
    return role_bonus * score.confidence_adjusted_edge * max(score.model_probability, 0.001)


def _primary_role(score: BucketScore) -> str:
    for role in (
        CORE_INTERVAL,
        REQUIRED_NOWCAST_BUCKET,
        CORE_BUCKET,
        CENTRAL_BUY,
        ADJACENT_HEDGE,
        NOWCAST_REPRICING,
        STALE_BUCKET,
        CHEAP_TAIL_OVERLAY,
    ):
        if role in score.diagnostic_labels:
            return role
    return score.role


def _build_core_interval_orders(
    scores: list[BucketScore],
    *,
    event: EventConfig,
    positions: dict[str, PaperPosition],
    created_at: datetime,
    budget: float,
    per_bucket_cap: float,
) -> tuple[list[PaperOrder], list[BucketScore], float]:
    interval_scores = [
        score
        for score in scores
        if score.should_buy and CORE_INTERVAL in score.diagnostic_labels and score.ask_price is not None
    ]
    if budget <= 0.0 or not interval_scores:
        return [], [], 0.0
    ask_sum = sum(float(score.ask_price) for score in interval_scores if score.ask_price is not None)
    if ask_sum <= 0.0:
        return [], [], 0.0
    confidence = min(score.confidence_score for score in interval_scores)
    configured_target_shares = event.strategy.target_payout_usdc * max(
        event.strategy.target_payout_confidence_floor,
        min(1.0, confidence),
    )
    budget_target_shares = budget / ask_sum
    target_shares = min(configured_target_shares, budget_target_shares)
    orders: list[PaperOrder] = []
    selected_scores: list[BucketScore] = []
    spent = 0.0
    for score in sorted(interval_scores, key=lambda candidate: candidate.bucket.center_for_z()):
        ask = score.ask_price
        if ask is None:
            continue
        position = positions.get(score.bucket.token_id)
        net_size = 0.0 if position is None else max(0.0, position.net_size)
        size = max(0.0, target_shares - net_size)
        notional = min(size * ask, per_bucket_cap, max(0.0, budget - spent))
        if notional < event.strategy.min_trade_notional_usdc:
            continue
        orders.append(
            PaperOrder(
                event_id=score.event_id,
                token_id=score.bucket.token_id,
                bucket_label=score.bucket.label,
                price=ask,
                size=notional / ask,
                notional=notional,
                model_probability=score.model_probability,
                implied_edge=score.edge,
                z_score=score.z_score,
                created_at=created_at,
                expected_value=score.expected_value,
                confidence_score=score.confidence_score,
                confidence_adjusted_edge=score.confidence_adjusted_edge,
                role=CORE_INTERVAL,
                diagnostic_labels=score.diagnostic_labels,
                simulated_fill=True,
                side="BUY",
            )
        )
        selected_scores.append(score)
        spent += notional
        if spent >= budget - 1e-9:
            break
    return orders, selected_scores, spent


def _requested_notional(
    score: BucketScore,
    event: EventConfig,
    positions: dict[str, PaperPosition],
) -> float:
    ask = score.ask_price
    if ask is None or ask <= 0.0 or ask >= 1.0:
        return 0.0
    if event.strategy.sizing_mode in {"target_payout_ladder", "hybrid"}:
        target_shares = event.strategy.target_payout_usdc * max(
            event.strategy.target_payout_confidence_floor,
            min(1.0, score.confidence_score),
        )
        if CHEAP_TAIL_OVERLAY in score.diagnostic_labels:
            target_shares *= event.strategy.tail_target_payout_pct
        existing_size = positions.get(score.bucket.token_id)
        net_size = 0.0 if existing_size is None else max(0.0, existing_size.net_size)
        target_notional = max(0.0, target_shares - net_size) * ask
        if event.strategy.sizing_mode == "target_payout_ladder":
            return target_notional
    else:
        target_notional = 0.0

    kelly_fraction = {
        CORE_INTERVAL: event.strategy.central_kelly_fraction,
        REQUIRED_NOWCAST_BUCKET: event.strategy.central_kelly_fraction,
        CORE_BUCKET: event.strategy.central_kelly_fraction,
        CENTRAL_BUY: event.strategy.central_kelly_fraction,
        ADJACENT_HEDGE: event.strategy.adjacent_kelly_fraction,
        CHEAP_TAIL_OVERLAY: event.strategy.tail_kelly_fraction,
        NOWCAST_REPRICING: event.strategy.opportunistic_kelly_fraction,
        STALE_BUCKET: event.strategy.opportunistic_kelly_fraction,
    }.get(_primary_role(score), event.strategy.opportunistic_kelly_fraction)
    kelly_edge = max(0.0, (score.model_probability - ask) / (1.0 - ask))
    variance_penalty = 1.0 / (1.0 + max(0.0, abs(score.z_score) - 2.0))
    kelly_notional = (
        event.bankroll_usdc
        * kelly_fraction
        * kelly_edge
        * score.confidence_score
        * variance_penalty
    )
    if event.strategy.sizing_mode == "hybrid":
        return min(target_notional, max(kelly_notional, target_notional * 0.5))
    return kelly_notional


def _build_tail_prune_orders(
    *,
    scores: list[BucketScore],
    event: EventConfig,
    positions: dict[str, PaperPosition],
    created_at: datetime,
) -> list[PaperOrder]:
    orders: list[PaperOrder] = []
    for score in scores:
        position = positions.get(score.bucket.token_id)
        bid = score.bid_price
        if position is None or position.net_size <= 0.0 or bid is None or bid <= 0.0:
            continue
        avg_entry = position.avg_entry_price
        if avg_entry is None:
            continue
        is_tail = CHEAP_TAIL_OVERLAY in score.diagnostic_labels or position.last_role == CHEAP_TAIL_OVERLAY
        probability_collapsed = score.model_probability <= event.strategy.tail_prune_probability
        impossible = IMPOSSIBLE_BUCKET in score.diagnostic_labels or score.nowcast_probability == 0.0
        profitable_exit = bid >= avg_entry + event.strategy.tail_prune_min_profit
        if not is_tail or not (probability_collapsed and (impossible or profitable_exit)):
            continue
        sell_size = position.net_size * event.strategy.tail_prune_fraction
        proceeds = sell_size * bid
        if proceeds < event.strategy.min_trade_notional_usdc:
            continue
        orders.append(
            PaperOrder(
                event_id=score.event_id,
                token_id=score.bucket.token_id,
                bucket_label=score.bucket.label,
                price=bid,
                size=sell_size,
                notional=-proceeds,
                model_probability=score.model_probability,
                implied_edge=score.edge,
                z_score=score.z_score,
                created_at=created_at,
                expected_value=score.expected_value,
                confidence_score=score.confidence_score,
                confidence_adjusted_edge=score.confidence_adjusted_edge,
                role=PRUNED_TAIL,
                diagnostic_labels=(*score.diagnostic_labels, PRUNED_TAIL),
                simulated_fill=True,
                side="SELL",
            )
        )
    return orders


def _local_window_scale(event: EventConfig, now: datetime) -> float:
    try:
        local_now = now.astimezone(ZoneInfo(event.timezone))
    except ZoneInfoNotFoundError:
        local_now = now
    start = event.strategy.trade_window_start_hour
    end = event.strategy.trade_window_end_hour
    hour = local_now.hour
    inside = start <= hour <= end if start <= end else hour >= start or hour <= end
    return 1.0 if inside else event.strategy.off_window_new_position_scale
