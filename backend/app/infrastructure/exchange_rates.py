"""Daily USD exchange rates from a public API, cached in memory for twelve hours."""

from __future__ import annotations

import logging
import time

import httpx

logger = logging.getLogger(__name__)

RATES_URL = "https://open.er-api.com/v6/latest/USD"
CACHE_SECONDS = 12 * 60 * 60


class OpenErApiRates:
    """Fetch units per one USD; any failure returns None and leaves the cache alone."""

    _cache: dict[str, float] | None = None
    _cached_at: float = 0.0
    _updated: str = ""

    def __init__(self) -> None:
        self.updated = ""

    async def usd_rates(self) -> dict[str, float] | None:
        cls = type(self)
        now = time.monotonic()
        if cls._cache is not None and now - cls._cached_at < CACHE_SECONDS:
            self.updated = cls._updated
            return cls._cache
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(RATES_URL)
                response.raise_for_status()
                data = response.json()
            if data.get("result") != "success":
                raise ValueError(f"exchange rate API returned {data.get('result')!r}")
            rates = {str(code): float(rate) for code, rate in (data.get("rates") or {}).items()}
            if not rates:
                raise ValueError("exchange rate API returned no rates")
            cls._cache = rates
            cls._cached_at = now
            cls._updated = str(data.get("time_last_update_utc") or "")
            self.updated = cls._updated
            return rates
        except Exception as exc:
            logger.warning("Could not fetch USD exchange rates; prices stay as written", exc_info=exc)
            return None
