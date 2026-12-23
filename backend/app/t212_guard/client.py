from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class T212ApiError(Exception):
    """T212 error.

    ``ambiguous=True`` means the order may or may not have been placed
    (5xx response, or a transport error after the request was sent).
    Callers must NOT retry such an order automatically; it has to be
    reconciled instead. A definitive 4xx rejection is not ambiguous:
    the order was definitely not placed.
    """

    def __init__(self, status_code: int, message: str, ambiguous: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.ambiguous = ambiguous or status_code >= 500


class Trading212Client:
    """Thin async HTTP client for Trading 212 API (demo or live) tracking x-ratelimit headers."""

    def __init__(self, api_key: str, env: str = "demo"):
        self.api_key = api_key
        self.base_url = (
            "https://live.trading212.com/api/v0"
            if env == "live"
            else "https://demo.trading212.com/api/v0"
        )
        self.last_ratelimit_headers: dict[str, str] = {}

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self.api_key, "Content-Type": "application/json"}

    def _capture_ratelimit(self, resp: httpx.Response) -> None:
        self.last_ratelimit_headers = {
            k.lower(): v for k, v in resp.headers.items() if k.lower().startswith("x-ratelimit")
        }

    async def get_instruments(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(f"{self.base_url}/equity/metadata/instruments", headers=self._headers())
            self._capture_ratelimit(resp)
            if resp.status_code >= 400:
                raise T212ApiError(resp.status_code, resp.text)
            return resp.json()

    async def get_exchanges(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{self.base_url}/equity/metadata/exchanges", headers=self._headers())
            self._capture_ratelimit(resp)
            if resp.status_code >= 400:
                raise T212ApiError(resp.status_code, resp.text)
            return resp.json()

    async def get_positions(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{self.base_url}/equity/portfolio", headers=self._headers())
            self._capture_ratelimit(resp)
            if resp.status_code >= 400:
                raise T212ApiError(resp.status_code, resp.text)
            return resp.json()

    async def get_account_summary(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{self.base_url}/equity/account/cash", headers=self._headers())
            self._capture_ratelimit(resp)
            if resp.status_code >= 400:
                raise T212ApiError(resp.status_code, resp.text)
            return resp.json()

    async def place_market_order(self, ticker: str, quantity: Decimal) -> dict[str, Any]:
        """Place a market order (positive quantity = buy, negative = sell).

        Transport errors are raised as ambiguous T212ApiError(0): the
        request may have reached T212, so the caller must reconcile
        rather than retry.
        """
        payload = {"ticker": ticker, "quantity": str(quantity)}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{self.base_url}/equity/orders/market",
                    headers=self._headers(),
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise T212ApiError(0, f"Transport error placing order: {exc}", ambiguous=True) from exc
        self._capture_ratelimit(resp)
        if resp.status_code >= 400:
            raise T212ApiError(resp.status_code, resp.text)
        return resp.json()

    async def get_order(self, order_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{self.base_url}/equity/orders/{order_id}", headers=self._headers())
            self._capture_ratelimit(resp)
            if resp.status_code >= 400:
                raise T212ApiError(resp.status_code, resp.text)
            return resp.json()
