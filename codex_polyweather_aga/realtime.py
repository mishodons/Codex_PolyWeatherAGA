from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Generic, Mapping, Protocol, TypeVar

import aiohttp

from .config import EventConfig
from .models import ForecastSnapshot, MetarObservation, OrderBookSnapshot, TafReport, XWeatherDailyForecast
from .polymarket import PolymarketPublicClient, parse_order_book

T = TypeVar("T")


class ForecastClientProtocol(Protocol):
    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        ...


class MetarClientProtocol(Protocol):
    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation | None:
        ...

    async def fetch_recent_metars(self, event: EventConfig) -> list[MetarObservation]:
        ...


@dataclass(frozen=True)
class _CacheEntry(Generic[T]):
    monotonic_at: float
    value: T


class CachedForecastClient:
    def __init__(
        self,
        wrapped: ForecastClientProtocol,
        *,
        ttl_seconds: int,
        min_request_spacing_seconds: float = 2.0,
        failure_ttl_seconds: int = 900,
    ) -> None:
        self.wrapped = wrapped
        self.source_name = str(getattr(wrapped, "source_name", "forecast"))
        self.ttl_seconds = ttl_seconds
        self.min_request_spacing_seconds = min_request_spacing_seconds
        self.failure_ttl_seconds = failure_ttl_seconds
        self._cache: dict[str, _CacheEntry[ForecastSnapshot]] = {}
        self._daily_cache: dict[str, _CacheEntry[XWeatherDailyForecast | None]] = {}
        self._failure_cache: dict[str, _CacheEntry[str]] = {}
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        now = time.monotonic()
        cache_key = _forecast_cache_key(event)
        cached = self._cache.get(cache_key)
        if cached is not None and now - cached.monotonic_at < self.ttl_seconds:
            return cached.value
        failure = self._failure_cache.get(cache_key)
        if failure is not None and now - failure.monotonic_at < self.failure_ttl_seconds:
            if cached is not None:
                return cached.value
            raise RuntimeError(failure.value)
        try:
            snapshot = await self._fetch_wrapped_with_spacing(event)
        except Exception as exc:
            if cached is not None:
                return cached.value
            self._failure_cache[cache_key] = _CacheEntry(
                monotonic_at=time.monotonic(),
                value=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._cache[cache_key] = _CacheEntry(monotonic_at=now, value=snapshot)
        self._failure_cache.pop(cache_key, None)
        return snapshot

    async def fetch_daily_forecast(self, event: EventConfig) -> XWeatherDailyForecast | None:
        now = time.monotonic()
        cache_key = _forecast_cache_key(event)
        cached = self._daily_cache.get(cache_key)
        if cached is not None and now - cached.monotonic_at < self.ttl_seconds:
            return cached.value
        fetch_daily = getattr(self.wrapped, "fetch_daily_forecast", None)
        if fetch_daily is None:
            self._daily_cache[cache_key] = _CacheEntry(monotonic_at=now, value=None)
            return None
        try:
            daily = await fetch_daily(event)
        except Exception:
            return cached.value if cached is not None else None
        self._daily_cache[cache_key] = _CacheEntry(monotonic_at=now, value=daily)
        return daily

    async def _fetch_wrapped_with_spacing(self, event: EventConfig) -> ForecastSnapshot:
        async with self._request_lock:
            elapsed = time.monotonic() - self._last_request_at
            wait_seconds = self.min_request_spacing_seconds - elapsed
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
            try:
                return await self.wrapped.fetch_forecast(event)
            finally:
                self._last_request_at = time.monotonic()


class CachedMetarClient:
    def __init__(self, wrapped: MetarClientProtocol, *, ttl_seconds: int) -> None:
        self.wrapped = wrapped
        self.ttl_seconds = ttl_seconds
        self._cache: dict[str, _CacheEntry[MetarObservation | None]] = {}
        self._recent_cache: dict[str, _CacheEntry[list[MetarObservation]]] = {}
        self._taf_cache: dict[str, _CacheEntry[TafReport | None]] = {}

    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation | None:
        observations = await self.fetch_recent_metars(event)
        if observations:
            return observations[0]
        return None

    async def fetch_recent_metars(self, event: EventConfig) -> list[MetarObservation]:
        now = time.monotonic()
        cache_key = _metar_cache_key(event)
        cached = self._recent_cache.get(cache_key)
        if cached is not None and now - cached.monotonic_at < self.ttl_seconds:
            return cached.value
        try:
            observations = await self.wrapped.fetch_recent_metars(event)
        except Exception:
            return cached.value if cached is not None else []
        self._recent_cache[cache_key] = _CacheEntry(monotonic_at=now, value=observations)
        if observations:
            self._cache[cache_key] = _CacheEntry(monotonic_at=now, value=observations[0])
        return observations

    async def fetch_taf(self, event: EventConfig) -> TafReport | None:
        now = time.monotonic()
        cache_key = _metar_cache_key(event)
        cached = self._taf_cache.get(cache_key)
        if cached is not None and now - cached.monotonic_at < self.ttl_seconds:
            return cached.value
        fetch_taf = getattr(self.wrapped, "fetch_taf", None)
        if fetch_taf is None:
            self._taf_cache[cache_key] = _CacheEntry(monotonic_at=now, value=None)
            return None
        try:
            report = await fetch_taf(event)
        except Exception:
            return cached.value if cached is not None else None
        self._taf_cache[cache_key] = _CacheEntry(monotonic_at=now, value=report)
        return report


def _forecast_cache_key(event: EventConfig) -> str:
    latitude = round(event.latitude, 4)
    longitude = round(event.longitude, 4)
    return f"{latitude}:{longitude}:{event.unit}:{event.target_metric}:{event.settlement_date}"


def _metar_cache_key(event: EventConfig) -> str:
    return f"{event.station_icao.upper()}:{event.unit}"


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _message_objects(payload: object) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        messages: list[dict[str, Any]] = []
        for item in payload:
            messages.extend(_message_objects(item))
        return messages
    if isinstance(payload, dict):
        return [payload]
    return []


def _token_id(payload: Mapping[str, Any], fallback: str | None = None) -> str | None:
    raw = (
        payload.get("asset_id")
        or payload.get("assetId")
        or payload.get("token_id")
        or payload.get("tokenId")
        or fallback
    )
    return str(raw) if raw is not None else None


def _level_map(payload: Mapping[str, Any], side: str) -> dict[float, float]:
    raw_levels = payload.get(side)
    if not isinstance(raw_levels, list):
        return {}
    levels: dict[float, float] = {}
    for raw_level in raw_levels:
        if not isinstance(raw_level, Mapping):
            continue
        price = _as_float(raw_level.get("price") or raw_level.get("p"))
        size = _as_float(raw_level.get("size") or raw_level.get("q"))
        if price is not None and size is not None and size > 0:
            levels[price] = size
    return levels


def _with_previous(
    *,
    token_id: str,
    previous: Mapping[str, OrderBookSnapshot],
    best_bid: float | None,
    best_ask: float | None,
    last_trade_price: float | None,
) -> OrderBookSnapshot:
    prior = previous.get(token_id)
    return OrderBookSnapshot(
        token_id=token_id,
        captured_at=datetime.now(UTC),
        best_bid=best_bid if best_bid is not None else (prior.best_bid if prior else None),
        best_ask=best_ask if best_ask is not None else (prior.best_ask if prior else None),
        last_trade_price=(
            last_trade_price
            if last_trade_price is not None
            else (prior.last_trade_price if prior else None)
        ),
    )


def _snapshot_from_price_change(
    change: Mapping[str, Any],
    *,
    previous: Mapping[str, OrderBookSnapshot],
) -> OrderBookSnapshot | None:
    token_id = _token_id(change)
    if token_id is None:
        return None

    best_bid = _as_float(change.get("best_bid") or change.get("bid"))
    best_ask = _as_float(change.get("best_ask") or change.get("ask"))

    return _with_previous(
        token_id=token_id,
        previous=previous,
        best_bid=best_bid,
        best_ask=best_ask,
        last_trade_price=_as_float(change.get("last_trade_price") or change.get("last")),
    )


def parse_market_channel_messages(
    payload: object,
    *,
    previous: Mapping[str, OrderBookSnapshot] | None = None,
) -> list[OrderBookSnapshot]:
    previous_books = previous or {}
    snapshots: list[OrderBookSnapshot] = []
    for message in _message_objects(payload):
        nested = message.get("data") or message.get("payload")
        if isinstance(nested, (dict, list)):
            snapshots.extend(parse_market_channel_messages(nested, previous=previous_books))

        event_type = str(message.get("event_type") or message.get("type") or "").lower()
        if event_type in {"book", "orderbook"} or "bids" in message or "asks" in message:
            token_id = _token_id(message)
            if token_id is not None:
                snapshots.append(parse_order_book(message, token_id=token_id))
            continue

        changes = message.get("changes")
        if event_type == "price_change" or isinstance(changes, list):
            rows = changes if isinstance(changes, list) else [message]
            for row in rows:
                if isinstance(row, Mapping):
                    snapshot = _snapshot_from_price_change(row, previous=previous_books)
                    if snapshot is not None:
                        snapshots.append(snapshot)
            continue

        if event_type == "last_trade_price":
            token_id = _token_id(message)
            if token_id is not None:
                snapshots.append(
                    _with_previous(
                        token_id=token_id,
                        previous=previous_books,
                        best_bid=None,
                        best_ask=None,
                        last_trade_price=_as_float(
                            message.get("last_trade_price") or message.get("price")
                        ),
                    )
                )
    return snapshots


class RealtimePolymarketMarketClient:
    def __init__(
        self,
        *,
        session: aiohttp.ClientSession,
        rest_client: PolymarketPublicClient,
        token_ids: list[str],
        websocket_url: str,
        ping_seconds: float,
        reconnect_seconds: float,
        missing_book_wait_seconds: float = 2.0,
    ) -> None:
        self.session = session
        self.rest_client = rest_client
        self.token_ids = sorted(set(token_ids))
        self.websocket_url = websocket_url
        self.ping_seconds = ping_seconds
        self.reconnect_seconds = reconnect_seconds
        self.missing_book_wait_seconds = missing_book_wait_seconds
        self._books: dict[str, OrderBookSnapshot] = {}
        self._book_levels: dict[str, dict[str, dict[float, float]]] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._ready = asyncio.Event()
        self._condition = asyncio.Condition()
        self._sequence = 0
        self._message_count = 0
        self._last_error: str | None = None

    @property
    def update_sequence(self) -> int:
        return self._sequence

    @property
    def message_count(self) -> int:
        return self._message_count

    @property
    def last_error(self) -> str | None:
        return self._last_error

    async def search(self, query: str, *, limit: int = 10) -> object | None:
        return await self.rest_client.search(query, limit=limit)

    async def simplified_markets(self, slug: str) -> object | None:
        return await self.rest_client.simplified_markets(slug)

    async def start(self) -> None:
        if self._task is None:
            self._stopping = False
            self._task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        self._stopping = True
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None

    async def wait_until_ready(self, timeout_s: float) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout_s)
        except TimeoutError:
            return False
        return True

    async def wait_for_update(self, *, after_sequence: int, timeout_s: float) -> int:
        async with self._condition:
            if self._sequence > after_sequence:
                return self._sequence
            try:
                await asyncio.wait_for(
                    self._condition.wait_for(lambda: self._sequence > after_sequence),
                    timeout=timeout_s,
                )
            except TimeoutError:
                return self._sequence
            return self._sequence

    async def order_book(self, token_id: str) -> OrderBookSnapshot:
        snapshot = self._books.get(token_id)
        if snapshot is not None:
            return snapshot

        sequence = self.update_sequence
        await self.wait_for_update(after_sequence=sequence, timeout_s=self.missing_book_wait_seconds)
        snapshot = self._books.get(token_id)
        if snapshot is not None:
            return snapshot
        return OrderBookSnapshot(
            token_id=token_id,
            captured_at=datetime.now(UTC),
            best_bid=None,
            best_ask=None,
            last_trade_price=None,
        )

    async def _run_forever(self) -> None:
        while not self._stopping:
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
            if not self._stopping:
                await asyncio.sleep(self.reconnect_seconds)

    async def _connect_once(self) -> None:
        async with self.session.ws_connect(self.websocket_url, heartbeat=None) as websocket:
            await websocket.send_json({"assets_ids": self.token_ids, "type": "market"})
            ping_task = asyncio.create_task(self._send_pings(websocket))
            try:
                async for message in websocket:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        await self._handle_text_message(str(message.data))
                    elif message.type in {aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR}:
                        break
            finally:
                ping_task.cancel()
                try:
                    await ping_task
                except asyncio.CancelledError:
                    pass

    async def _send_pings(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        while not self._stopping:
            await asyncio.sleep(self.ping_seconds)
            await websocket.send_str("PING")

    async def _handle_text_message(self, text: str) -> None:
        stripped = text.strip()
        if not stripped or stripped.upper() == "PONG":
            return
        try:
            payload: object = json.loads(stripped)
        except json.JSONDecodeError:
            return
        snapshots = self._snapshots_from_payload(payload)
        await self._store_snapshots(snapshots)

    def _snapshots_from_payload(self, payload: object) -> list[OrderBookSnapshot]:
        snapshots: list[OrderBookSnapshot] = []
        for message in _message_objects(payload):
            nested = message.get("data") or message.get("payload")
            if isinstance(nested, (dict, list)):
                snapshots.extend(self._snapshots_from_payload(nested))

            event_type = str(message.get("event_type") or message.get("type") or "").lower()
            if event_type in {"book", "orderbook"} or "bids" in message or "asks" in message:
                token_id = _token_id(message)
                if token_id is not None:
                    self._book_levels[token_id] = {
                        "bids": _level_map(message, "bids"),
                        "asks": _level_map(message, "asks"),
                    }
                    snapshots.append(parse_order_book(message, token_id=token_id))
                continue

            changes = message.get("changes")
            if event_type == "price_change" or isinstance(changes, list):
                rows = changes if isinstance(changes, list) else [message]
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    level_snapshot = self._snapshot_from_level_change(row)
                    if level_snapshot is not None:
                        snapshots.append(level_snapshot)
                        continue
                    snapshot = _snapshot_from_price_change(row, previous=self._books)
                    if snapshot is not None:
                        snapshots.append(snapshot)
                continue

            if event_type == "last_trade_price":
                token_id = _token_id(message)
                if token_id is not None:
                    snapshots.append(
                        _with_previous(
                            token_id=token_id,
                            previous=self._books,
                            best_bid=None,
                            best_ask=None,
                            last_trade_price=_as_float(
                                message.get("last_trade_price") or message.get("price")
                            ),
                        )
                    )
        return snapshots

    def _snapshot_from_level_change(self, change: Mapping[str, Any]) -> OrderBookSnapshot | None:
        token_id = _token_id(change)
        if token_id is None or token_id not in self._book_levels:
            return None
        price = _as_float(change.get("price"))
        size = _as_float(change.get("size") or change.get("new_size") or change.get("newSize"))
        side = str(change.get("side") or "").upper()
        if price is None or size is None:
            return None
        if side in {"BUY", "BID"}:
            side_key = "bids"
        elif side in {"SELL", "ASK"}:
            side_key = "asks"
        else:
            return None

        levels = self._book_levels[token_id][side_key]
        if size <= 0:
            levels.pop(price, None)
        else:
            levels[price] = size
        book_levels = self._book_levels[token_id]
        best_bid = max(book_levels["bids"]) if book_levels["bids"] else None
        best_ask = min(book_levels["asks"]) if book_levels["asks"] else None
        return _with_previous(
            token_id=token_id,
            previous=self._books,
            best_bid=best_bid,
            best_ask=best_ask,
            last_trade_price=None,
        )

    async def _store_snapshots(self, snapshots: list[OrderBookSnapshot]) -> None:
        selected = [snapshot for snapshot in snapshots if snapshot.token_id in self.token_ids]
        if not selected:
            return
        async with self._condition:
            for snapshot in selected:
                self._books[snapshot.token_id] = snapshot
            self._message_count += 1
            self._sequence += 1
            self._ready.set()
            self._condition.notify_all()
