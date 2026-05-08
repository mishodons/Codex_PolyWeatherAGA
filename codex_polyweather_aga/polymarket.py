from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .http import JsonFetcher
from .models import OrderBookSnapshot

POLYMARKET_SEARCH_URL = "https://gamma-api.polymarket.com/search"
POLYMARKET_SIMPLIFIED_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
POLYMARKET_CLOB_BOOK_URL = "https://clob.polymarket.com/book"


class PolymarketPublicClient:
    def __init__(self, fetcher: JsonFetcher) -> None:
        self.fetcher = fetcher

    async def search(self, query: str, *, limit: int = 10) -> object | None:
        return await self.fetcher.fetch_json(
            "GET",
            POLYMARKET_SEARCH_URL,
            params={"q": query, "limit_per_type": limit},
            timeout_s=15.0,
        )

    async def simplified_markets(self, slug: str) -> object | None:
        return await self.fetcher.fetch_json(
            "GET",
            POLYMARKET_SIMPLIFIED_MARKETS_URL,
            params={"slug": slug},
            timeout_s=15.0,
        )

    async def order_book(self, token_id: str) -> OrderBookSnapshot:
        payload = await self.fetcher.fetch_json(
            "GET",
            POLYMARKET_CLOB_BOOK_URL,
            params={"token_id": token_id},
            timeout_s=15.0,
        )
        return parse_order_book(payload, token_id=token_id)


def _levels(payload: dict[str, Any], name: str) -> list[dict[str, Any]]:
    value = payload.get(name)
    return value if isinstance(value, list) else []


def _price(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _level_price(level: dict[str, Any]) -> float | None:
    return _price(level.get("price") or level.get("p"))


def parse_order_book(payload: object | None, *, token_id: str) -> OrderBookSnapshot:
    if not isinstance(payload, dict):
        raise ValueError("Polymarket order book payload must be an object")
    bids = [_level_price(level) for level in _levels(payload, "bids") if isinstance(level, dict)]
    asks = [_level_price(level) for level in _levels(payload, "asks") if isinstance(level, dict)]
    bid_prices = [price for price in bids if price is not None]
    ask_prices = [price for price in asks if price is not None]
    best_bid = max(bid_prices) if bid_prices else _price(payload.get("best_bid"))
    best_ask = min(ask_prices) if ask_prices else _price(payload.get("best_ask"))
    last_trade_price = _price(payload.get("last_trade_price") or payload.get("last"))
    return OrderBookSnapshot(
        token_id=str(payload.get("asset_id") or payload.get("token_id") or token_id),
        captured_at=datetime.now(UTC),
        best_bid=best_bid,
        best_ask=best_ask,
        last_trade_price=last_trade_price,
    )
