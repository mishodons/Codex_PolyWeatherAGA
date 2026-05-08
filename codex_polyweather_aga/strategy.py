from __future__ import annotations

from datetime import UTC, datetime

from .math_utils import gaussian_interval_probability
from .models import GaussianForecast, LadderCandidate, OrderBookSnapshot, TemperatureBucket

MAX_YES_PRICE = 0.015
MIN_IMPLIED_EDGE = 0.0025
MIN_ABS_Z = 1.5


def bucket_probability(forecast: GaussianForecast, bucket: TemperatureBucket) -> float:
    lower, upper = bucket.bounds()
    return gaussian_interval_probability(lower, upper, mu=forecast.mu, sigma=forecast.sigma)


def bucket_z_score(forecast: GaussianForecast, bucket: TemperatureBucket) -> float:
    return (bucket.center_for_z() - forecast.mu) / forecast.sigma


def build_ladder_candidates(
    *,
    event_id: str,
    forecast: GaussianForecast,
    buckets: tuple[TemperatureBucket, ...],
    order_books: dict[str, OrderBookSnapshot],
    max_yes_price: float = MAX_YES_PRICE,
    min_implied_edge: float = MIN_IMPLIED_EDGE,
    min_abs_z: float = MIN_ABS_Z,
    now: datetime | None = None,
) -> tuple[list[LadderCandidate], list[str]]:
    captured_at = now or datetime.now(UTC)
    selected: list[LadderCandidate] = []
    skipped: list[str] = []

    for bucket in buckets:
        book = order_books.get(bucket.token_id)
        if book is None:
            skipped.append(f"{bucket.label}: missing order book")
            continue
        price = book.executable_yes_price
        if price is None:
            skipped.append(f"{bucket.label}: no ask/last price")
            continue
        if price <= 0.0 or price >= 1.0:
            skipped.append(f"{bucket.label}: invalid price {price}")
            continue

        probability = bucket_probability(forecast, bucket)
        edge = probability - price
        z_score = bucket_z_score(forecast, bucket)
        if abs(z_score) < min_abs_z:
            skipped.append(f"{bucket.label}: z {z_score:.2f} inside tail threshold")
            continue
        if price > max_yes_price:
            skipped.append(f"{bucket.label}: price {price:.4f} above {max_yes_price:.4f}")
            continue
        if edge < min_implied_edge:
            skipped.append(f"{bucket.label}: edge {edge:.4f} below {min_implied_edge:.4f}")
            continue

        selected.append(
            LadderCandidate(
                event_id=event_id,
                bucket=bucket,
                model_probability=probability,
                market_price=price,
                implied_edge=edge,
                z_score=z_score,
                captured_at=captured_at,
            )
        )

    return selected, skipped
