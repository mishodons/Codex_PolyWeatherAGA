from __future__ import annotations

from datetime import UTC, datetime

from .models import LadderCandidate, PaperOrder

MAX_EVENT_EXPOSURE_PCT = 1.0
KELLY_FRACTION = 0.25


def fractional_kelly_notional(
    *,
    bankroll_usdc: float,
    model_probability: float,
    price: float,
) -> float:
    if bankroll_usdc <= 0:
        raise ValueError("bankroll_usdc must be positive")
    if not 0.0 < price < 1.0:
        return 0.0
    edge_fraction = (model_probability - price) / (1.0 - price)
    stake_fraction = max(0.0, KELLY_FRACTION * edge_fraction)
    return bankroll_usdc * stake_fraction


def size_ladder_orders(
    candidates: list[LadderCandidate],
    *,
    bankroll_usdc: float,
    existing_event_exposure: float = 0.0,
    now: datetime | None = None,
) -> list[PaperOrder]:
    max_event_exposure = bankroll_usdc * MAX_EVENT_EXPOSURE_PCT
    remaining = max(0.0, max_event_exposure - existing_event_exposure)
    if remaining <= 0:
        return []

    created_at = now or datetime.now(UTC)
    orders: list[PaperOrder] = []
    for candidate in sorted(candidates, key=lambda item: item.implied_edge, reverse=True):
        requested = fractional_kelly_notional(
            bankroll_usdc=bankroll_usdc,
            model_probability=candidate.model_probability,
            price=candidate.market_price,
        )
        notional = min(remaining, requested)
        if notional <= 0.0:
            continue
        size = notional / candidate.market_price
        orders.append(
            PaperOrder(
                event_id=candidate.event_id,
                token_id=candidate.bucket.token_id,
                bucket_label=candidate.bucket.label,
                price=candidate.market_price,
                size=size,
                notional=notional,
                model_probability=candidate.model_probability,
                implied_edge=candidate.implied_edge,
                z_score=candidate.z_score,
                created_at=created_at,
            )
        )
        remaining -= notional
        if remaining <= 1e-9:
            break
    return orders
