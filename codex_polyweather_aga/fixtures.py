from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from .config import EventConfig
from .models import ForecastSnapshot, MetarObservation, OrderBookSnapshot


class FixtureWeatherClient:
    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        values_by_event = {
            "nyc-demo-2026-05-05": (71.2, 71.8, 72.1, 72.4, 72.7, 73.0, 73.2, 73.6, 74.0, 74.3),
            "miami-demo-2026-05-05": (84.8, 85.1, 85.5, 85.9, 86.1, 86.4, 86.6, 86.8, 87.0),
            "chicago-demo-2026-05-05": (63.6, 64.0, 64.3, 64.7, 65.0, 65.3, 65.8, 66.1),
        }
        values = values_by_event.get(event.event_id, values_by_event["nyc-demo-2026-05-05"])
        return ForecastSnapshot(
            event_id=event.event_id,
            as_of=datetime.now(UTC),
            target_date=event.settlement_date.isoformat(),
            ensemble_values=values,
            ensemble_mean=float(np.mean(values)),
            ensemble_variance=float(np.var(values)),
        )

    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation:
        temperature_by_event = {
            "nyc-demo-2026-05-05": 72.2,
            "miami-demo-2026-05-05": 85.4,
            "chicago-demo-2026-05-05": 64.2,
        }
        return MetarObservation(
            station_icao=event.station_icao,
            observed_at=datetime.now(UTC),
            temperature=temperature_by_event.get(event.event_id, 72.2),
            raw_text=f"{event.station_icao} fixture observation",
        )


class FixturePolymarketClient:
    async def search(self, query: str, *, limit: int = 10) -> object:
        return {
            "query": query,
            "markets": [
                {
                    "slug": "demo-nyc-high-temperature",
                    "question": "Demo NYC high temperature ladder",
                    "review_required": True,
                }
            ][:limit],
        }

    async def simplified_markets(self, slug: str) -> object:
        return {"slug": slug, "fixture": True}

    async def order_book(self, token_id: str) -> OrderBookSnapshot:
        price_by_token = {
            "demo-yes-le-67": 0.012,
            "demo-yes-68": 0.018,
            "demo-yes-69": 0.014,
            "demo-yes-70": 0.030,
            "demo-yes-71": 0.080,
            "demo-yes-72": 0.140,
            "demo-yes-73": 0.145,
            "demo-yes-74": 0.070,
            "demo-yes-75": 0.015,
            "demo-yes-ge-76": 0.010,
            "miami-demo-yes-le-82": 0.010,
            "miami-demo-yes-83": 0.018,
            "miami-demo-yes-84": 0.035,
            "miami-demo-yes-85": 0.090,
            "miami-demo-yes-86": 0.130,
            "miami-demo-yes-87": 0.070,
            "miami-demo-yes-88": 0.020,
            "miami-demo-yes-ge-89": 0.010,
            "chicago-demo-yes-le-61": 0.012,
            "chicago-demo-yes-62": 0.018,
            "chicago-demo-yes-63": 0.040,
            "chicago-demo-yes-64": 0.100,
            "chicago-demo-yes-65": 0.120,
            "chicago-demo-yes-66": 0.070,
            "chicago-demo-yes-67": 0.015,
            "chicago-demo-yes-ge-68": 0.010,
        }
        return OrderBookSnapshot(
            token_id=token_id,
            captured_at=datetime.now(UTC),
            best_bid=None,
            best_ask=price_by_token.get(token_id, 0.02),
            last_trade_price=None,
        )
