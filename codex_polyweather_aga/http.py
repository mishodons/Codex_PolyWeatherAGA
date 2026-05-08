from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

import aiohttp


class JsonFetcher(Protocol):
    async def fetch_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int | float] | None = None,
        json_body: object | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_s: float = 10.0,
    ) -> object | None:
        ...


class AioHttpJsonFetcher:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session

    async def fetch_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int | float] | None = None,
        json_body: object | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_s: float = 10.0,
    ) -> object | None:
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        request_headers = {
            "Accept": "application/json",
            "User-Agent": "Codex_PolyWeatherAGA/0.1 paper weather research",
        }
        request_headers.update(headers or {})
        async with self.session.request(
            method.upper(),
            url,
            params=params,
            json=json_body,
            headers=request_headers,
            timeout=timeout,
        ) as response:
            if response.status == 204:
                return None
            response.raise_for_status()
            if not response.content_type.startswith("application/json"):
                text = await response.text()
                if not text.strip():
                    return None
                return text
            data: object = await response.json()
            return data
