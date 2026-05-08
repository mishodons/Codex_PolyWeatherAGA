from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite

from .config import EventConfig
from .nowcast import NowcastState, nowcast_adjusted_probability
from .strategy import bucket_probability, bucket_z_score
from .models import GaussianForecast, OrderBookSnapshot, TemperatureBucket

CENTRAL_BUY = "central bucket buy"
CORE_BUCKET = "core bucket"
CORE_INTERVAL = "core interval ladder"
REQUIRED_NOWCAST_BUCKET = "required nowcast core"
NO_HOLE_LADDER = "no-hole ladder filler"
ADJACENT_HEDGE = "adjacent hedge"
CHEAP_TAIL_OVERLAY = "cheap tail overlay"
PRUNED_TAIL = "pruned tail"
IMPOSSIBLE_BUCKET = "impossible bucket"
STALE_BUCKET = "stale bucket candidate"
NOWCAST_REPRICING = "nowcast repricing candidate"
FULL_BASKET_ARB = "full-basket arb candidate"
FORECAST_DISAGREEMENT = "forecast-disagreement candidate"


@dataclass(frozen=True)
class BucketScore:
    event_id: str
    bucket: TemperatureBucket
    raw_probability: float
    model_probability: float
    nowcast_probability: float | None
    ask_price: float | None
    bid_price: float | None
    edge: float
    expected_value: float
    implied_odds_edge: float
    confidence_score: float
    confidence_adjusted_edge: float
    z_score: float
    role: str
    diagnostic_labels: tuple[str, ...]
    rejected_reason: str | None
    captured_at: datetime

    @property
    def should_buy(self) -> bool:
        return self.rejected_reason is None and self.ask_price is not None and self.role != "reject"


def confidence_score(
    *,
    forecast: GaussianForecast,
    event: EventConfig,
    nowcast_state: NowcastState,
) -> float:
    calibration_factor = min(1.0, forecast.calibration.sample_count / 30.0)
    spread_factor = 1.0 / (1.0 + forecast.sigma / max(event.bucket_size * 3.0, 0.1))
    nowcast_factor = 1.0 if nowcast_state.is_active else 0.45
    bias_gap = abs(forecast.mu - forecast.ensemble_mean)
    bias_penalty = min(0.20, bias_gap / max(forecast.sigma * 10.0, 1.0))
    score = 0.30 + 0.25 * calibration_factor + 0.25 * spread_factor + 0.20 * nowcast_factor
    return max(0.05, min(1.0, score - bias_penalty))


def _ask(book: OrderBookSnapshot | None) -> float | None:
    return None if book is None else book.executable_yes_price


def _safe_implied_odds_edge(probability: float, price: float | None) -> float:
    if price is None or price <= 0.0:
        return 0.0
    return probability / price - 1.0


def _basket_edge(order_books: dict[str, OrderBookSnapshot], buckets: tuple[TemperatureBucket, ...]) -> float | None:
    asks: list[float] = []
    for bucket in buckets:
        ask = _ask(order_books.get(bucket.token_id))
        if ask is None:
            return None
        asks.append(ask)
    return 1.0 - sum(asks)


def _central_index(probabilities: list[float]) -> int:
    return max(range(len(probabilities)), key=lambda idx: probabilities[idx])


def score_temperature_buckets(
    *,
    event: EventConfig,
    forecast: GaussianForecast,
    nowcast_state: NowcastState,
    order_books: dict[str, OrderBookSnapshot],
    now: datetime | None = None,
) -> list[BucketScore]:
    captured_at = now or datetime.now(UTC)
    raw_probabilities = [bucket_probability(forecast, bucket) for bucket in event.buckets]
    model_probabilities: list[float] = []
    nowcast_probabilities: list[float | None] = []
    for bucket, raw_probability in zip(event.buckets, raw_probabilities, strict=True):
        model_probability, nowcast_probability = nowcast_adjusted_probability(
            raw_probability=raw_probability,
            forecast=forecast,
            bucket=bucket,
            state=nowcast_state,
            configured_weight=event.strategy.nowcast_blend_weight,
            current_bucket_time_decay_hours=event.strategy.nowcast_current_bucket_time_decay_hours,
        )
        model_probabilities.append(model_probability)
        nowcast_probabilities.append(nowcast_probability)
    model_probabilities = _normalize_probability_vector(model_probabilities)

    central_idx = _central_index(model_probabilities or raw_probabilities) if raw_probabilities else 0
    required_nowcast_idx = _nowcast_bucket_index(event.buckets, nowcast_state)
    core_interval_indexes, core_interval_edge = _core_interval(
        probabilities=model_probabilities,
        order_books=order_books,
        event=event,
        central_idx=central_idx,
        required_idx=required_nowcast_idx,
    )
    basket_edge = _basket_edge(order_books, event.buckets)
    confidence = confidence_score(forecast=forecast, event=event, nowcast_state=nowcast_state)
    forecast_disagreement = (
        abs(forecast.mu - forecast.ensemble_mean)
        >= event.strategy.forecast_disagreement_threshold
    )

    scores: list[BucketScore] = []
    for idx, bucket in enumerate(event.buckets):
        book = order_books.get(bucket.token_id)
        ask = _ask(book)
        bid = None if book is None else book.best_bid
        raw_probability = raw_probabilities[idx]
        model_probability = model_probabilities[idx]
        nowcast_probability = nowcast_probabilities[idx]
        z_score = bucket_z_score(forecast, bucket)
        edge = model_probability - ask if ask is not None else 0.0
        implied_odds_edge = _safe_implied_odds_edge(model_probability, ask)
        confidence_adjusted_edge = edge * confidence
        labels: list[str] = []
        rejected_reason: str | None = None
        role = "reject"

        if ask is None:
            rejected_reason = "missing ask/last price"
        elif ask <= 0.0 or ask >= 1.0 or not isfinite(ask):
            rejected_reason = f"invalid ask price {ask}"
        else:
            is_central = idx == central_idx
            is_adjacent = abs(idx - central_idx) <= event.strategy.adjacent_width and not is_central
            is_tail = abs(z_score) >= event.strategy.tail_min_abs_z
            is_core_interval = idx in core_interval_indexes
            is_required_nowcast = (
                event.strategy.nowcast_current_bucket_enabled and idx == required_nowcast_idx
            )
            is_no_hole_filler = is_core_interval and not (
                is_central or is_required_nowcast or model_probability >= max(0.10, 1.5 * ask)
            )
            if basket_edge is not None and basket_edge >= event.strategy.full_basket_edge_threshold:
                labels.append(FULL_BASKET_ARB)
            if forecast_disagreement:
                labels.append(FORECAST_DISAGREEMENT)
            if model_probability <= 1e-9 and nowcast_probability == 0.0:
                labels.append(IMPOSSIBLE_BUCKET)
            if is_required_nowcast:
                labels.append(REQUIRED_NOWCAST_BUCKET)
            if is_core_interval:
                labels.append(CORE_INTERVAL)
            if is_no_hole_filler:
                labels.append(NO_HOLE_LADDER)
            if is_central:
                labels.append(CENTRAL_BUY)
            if (
                is_core_interval
                or is_required_nowcast
                or is_central
                or model_probability >= max(0.10, 1.5 * ask)
            ):
                labels.append(CORE_BUCKET)
            if is_adjacent:
                labels.append(ADJACENT_HEDGE)
            if is_tail and ask <= event.strategy.cheap_tail_max_price:
                labels.append(CHEAP_TAIL_OVERLAY)
            if edge >= event.strategy.stale_edge_threshold and ask <= 0.10:
                labels.append(STALE_BUCKET)
            if _is_nowcast_repricing(bucket, nowcast_state) and edge >= event.strategy.nowcast_min_edge:
                labels.append(NOWCAST_REPRICING)

            role = _role_from_labels(labels)
            rejected_reason = _rejection_reason(
                role=role,
                ask=ask,
                edge=edge,
                confidence=confidence,
                confidence_adjusted_edge=confidence_adjusted_edge,
                model_probability=model_probability,
                core_interval_edge=core_interval_edge,
                nowcast_probability=nowcast_probability,
                event=event,
            )

        scores.append(
            BucketScore(
                event_id=event.event_id,
                bucket=bucket,
                raw_probability=raw_probability,
                model_probability=model_probability,
                nowcast_probability=nowcast_probability,
                ask_price=ask,
                bid_price=bid,
                edge=edge,
                expected_value=edge,
                implied_odds_edge=implied_odds_edge,
                confidence_score=confidence,
                confidence_adjusted_edge=confidence_adjusted_edge,
                z_score=z_score,
                role=role,
                diagnostic_labels=tuple(labels),
                rejected_reason=rejected_reason,
                captured_at=captured_at,
            )
        )
    return scores


def _normalize_probability_vector(probabilities: list[float]) -> list[float]:
    total = sum(probability for probability in probabilities if probability > 0.0 and isfinite(probability))
    if total <= 1.0 or total <= 0.0:
        return probabilities
    return [max(0.0, probability) / total for probability in probabilities]


def _core_interval(
    *,
    probabilities: list[float],
    order_books: dict[str, OrderBookSnapshot],
    event: EventConfig,
    central_idx: int,
    required_idx: int | None,
) -> tuple[set[int], float | None]:
    if not event.strategy.core_interval_enabled or not probabilities:
        return set(), None
    selected = {central_idx}
    if required_idx is not None:
        selected.add(required_idx)
    left = central_idx - 1
    right = central_idx + 1
    while len(selected) < event.strategy.core_interval_max_bucket_count:
        candidates: list[tuple[float, int]] = []
        if left >= 0:
            candidates.append((probabilities[left], left))
        if right < len(probabilities):
            candidates.append((probabilities[right], right))
        if not candidates:
            break
        _, idx = max(candidates)
        selected.add(idx)
        if idx == left:
            left -= 1
        else:
            right += 1
        if sum(probabilities[item] for item in selected) >= event.strategy.core_interval_min_probability:
            break
    if event.strategy.no_hole_ladder_enabled and selected:
        selected = set(range(min(selected), max(selected) + 1))

    interval_asks: list[float] = []
    eligible: set[int] = set()
    for idx in sorted(selected):
        bucket = event.buckets[idx]
        ask = _ask(order_books.get(bucket.token_id))
        if ask is None or ask <= 0.0 or ask > event.strategy.core_interval_max_ask:
            continue
        eligible.add(idx)
        interval_asks.append(ask)
    if not eligible:
        return set(), None
    interval_probability = sum(probabilities[idx] for idx in eligible)
    interval_ask_sum = sum(interval_asks)
    interval_edge = interval_probability - interval_ask_sum
    if interval_ask_sum > event.strategy.core_interval_max_ask_sum:
        return set(), interval_edge
    if interval_edge < event.strategy.core_interval_min_total_edge:
        return set(), interval_edge
    return eligible, interval_edge


def _nowcast_bucket_index(
    buckets: tuple[TemperatureBucket, ...],
    nowcast_state: NowcastState,
) -> int | None:
    if not nowcast_state.is_active:
        return None
    observation = nowcast_state.active_observation
    if observation is None:
        return None
    for idx, bucket in enumerate(buckets):
        lower, upper = bucket.bounds()
        if lower <= observation < upper:
            return idx
    return None


def _is_nowcast_repricing(bucket: TemperatureBucket, nowcast_state: NowcastState) -> bool:
    if not nowcast_state.is_active:
        return False
    lower, upper = bucket.bounds()
    observation = nowcast_state.active_observation
    if observation is None:
        return False
    if lower <= observation < upper:
        return True
    if nowcast_state.target_metric == "temperature_min":
        if upper < observation:
            return observation - upper <= 2.0
        return False
    if lower > observation:
        return lower - observation <= 2.0
    return False


def _role_from_labels(labels: list[str]) -> str:
    for label in (
        REQUIRED_NOWCAST_BUCKET,
        CORE_INTERVAL,
        CENTRAL_BUY,
        ADJACENT_HEDGE,
        NOWCAST_REPRICING,
        CHEAP_TAIL_OVERLAY,
        STALE_BUCKET,
        CORE_BUCKET,
    ):
        if label in labels:
            return label
    return "reject"


def _rejection_reason(
    *,
    role: str,
    ask: float,
    edge: float,
    confidence: float,
    confidence_adjusted_edge: float,
    model_probability: float,
    core_interval_edge: float | None,
    nowcast_probability: float | None,
    event: EventConfig,
) -> str | None:
    if role == REQUIRED_NOWCAST_BUCKET:
        if ask > event.strategy.nowcast_current_bucket_max_ask:
            return (
                f"nowcast core ask {ask:.4f} above "
                f"{event.strategy.nowcast_current_bucket_max_ask:.4f}"
            )
        if model_probability < event.strategy.nowcast_current_bucket_min_probability:
            return (
                f"nowcast core probability {model_probability:.4f} below "
                f"{event.strategy.nowcast_current_bucket_min_probability:.4f}"
            )
        if confidence < event.strategy.nowcast_current_bucket_min_confidence:
            return (
                f"nowcast core confidence {confidence:.3f} below "
                f"{event.strategy.nowcast_current_bucket_min_confidence:.3f}"
            )
        if nowcast_probability == 0.0:
            return "nowcast core bucket is impossible"
        return None
    if role == CORE_INTERVAL:
        if core_interval_edge is None:
            return "core interval unavailable"
        if core_interval_edge < event.strategy.core_interval_min_total_edge:
            return (
                f"core interval edge {core_interval_edge:.4f} below "
                f"{event.strategy.core_interval_min_total_edge:.4f}"
            )
        if edge < -event.strategy.core_interval_max_individual_negative_edge:
            return (
                f"core bucket individual edge {edge:.4f} below "
                f"-{event.strategy.core_interval_max_individual_negative_edge:.4f}"
            )
        if model_probability < event.strategy.core_interval_min_bucket_probability:
            return (
                f"core bucket probability {model_probability:.4f} below "
                f"{event.strategy.core_interval_min_bucket_probability:.4f}"
            )
        if confidence < event.strategy.central_min_confidence:
            return (
                f"core interval confidence {confidence:.3f} below "
                f"{event.strategy.central_min_confidence:.3f}"
            )
        if ask > event.strategy.core_interval_max_ask:
            return f"core interval ask {ask:.4f} above {event.strategy.core_interval_max_ask:.4f}"
        return None
    if edge < event.strategy.min_edge:
        return f"edge {edge:.4f} below {event.strategy.min_edge:.4f}"
    if confidence_adjusted_edge < event.strategy.min_confidence_adjusted_edge:
        return (
            f"confidence-adjusted edge {confidence_adjusted_edge:.4f} below "
            f"{event.strategy.min_confidence_adjusted_edge:.4f}"
        )
    if role in {CENTRAL_BUY, CORE_BUCKET}:
        if edge < event.strategy.central_min_edge:
            return f"central edge {edge:.4f} below {event.strategy.central_min_edge:.4f}"
        if confidence < event.strategy.central_min_confidence:
            return (
                f"central confidence {confidence:.3f} below "
                f"{event.strategy.central_min_confidence:.3f}"
            )
        if ask > event.strategy.central_max_price:
            return f"central ask {ask:.4f} above {event.strategy.central_max_price:.4f}"
        return None
    if role == ADJACENT_HEDGE:
        if edge < event.strategy.adjacent_min_edge:
            return f"adjacent edge {edge:.4f} below {event.strategy.adjacent_min_edge:.4f}"
        if ask > event.strategy.adjacent_max_price:
            return f"adjacent ask {ask:.4f} above {event.strategy.adjacent_max_price:.4f}"
        return None
    if role == CHEAP_TAIL_OVERLAY:
        if edge < event.strategy.tail_min_edge:
            return f"tail edge {edge:.4f} below {event.strategy.tail_min_edge:.4f}"
        if ask > event.strategy.cheap_tail_max_price:
            return f"tail ask {ask:.4f} above {event.strategy.cheap_tail_max_price:.4f}"
        return None
    if role in {NOWCAST_REPRICING, STALE_BUCKET}:
        return None
    return "no whale-style buy label"
