import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from decimal import Decimal

from app.gas_pricing import (
    GasPricingError,
    SERVICE_FEE_RATE,
    calculate_gas_quote,
)


class GasPricingQuoteTests(unittest.TestCase):
    def test_quote_adds_two_percent_fee_and_converts_at_live_price(self):
        quote = calculate_gas_quote("ETH", "10", "2500")
        self.assertEqual(quote.requested_usd, Decimal("10.00000000"))
        self.assertEqual(quote.service_fee_usd, Decimal("0.20000000"))
        self.assertEqual(quote.total_debit_usd, Decimal("10.20000000"))
        self.assertEqual(quote.native_amount, Decimal("0.004000000000000000"))
        self.assertEqual(quote.price_source, "CoinGecko")

    def test_quote_uses_asset_native_precision(self):
        sol = calculate_gas_quote("SOL", "10", "100")
        ton = calculate_gas_quote("TON", "10", "5")
        self.assertEqual(sol.native_amount, Decimal("0.100000000"))
        self.assertEqual(ton.native_amount, Decimal("2.000000000"))

    def test_quote_expires_after_sixty_seconds(self):
        now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        quote = calculate_gas_quote("BNB", "10", "500", now=now)
        self.assertEqual((quote.expires_at - quote.quoted_at).total_seconds(), 60)

    def test_unsupported_asset_and_invalid_prices_are_rejected(self):
        for args in (
            ("ARB", "10", "1"),
            ("ETH", "0", "2500"),
            ("ETH", "10", "0"),
        ):
            with self.subTest(args=args):
                with self.assertRaises(GasPricingError):
                    calculate_gas_quote(*args)

    def test_service_fee_is_two_percent(self):
        self.assertEqual(SERVICE_FEE_RATE, Decimal("0.02"))


class _FakePriceResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {"binancecoin": {"usd": 900}}
        self.headers = headers or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeAsyncClient:
    def __init__(self, response):
        self.response = response
        self.calls = 0
        self.last_kwargs = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, *_args, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        return self.response


class GasPriceServiceCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_price_cache_reuses_price_for_sixty_seconds(self):
        from app.gas_pricing import GasPriceService

        client = _FakeAsyncClient(_FakePriceResponse())
        service = GasPriceService()
        with patch("app.gas_pricing.httpx.AsyncClient", return_value=client):
            first = await service.get_market_price_usd("BNB")
            second = await service.get_market_price_usd("BNB")

        self.assertEqual(first, Decimal("900"))
        self.assertEqual(second, first)
        self.assertEqual(client.calls, 1)

    async def test_coingecko_key_is_sent_as_demo_api_header(self):
        from app.gas_pricing import GasPriceService
        from app.config import get_settings

        client = _FakeAsyncClient(_FakePriceResponse())
        service = GasPriceService()
        settings = get_settings()
        previous = settings.COINGECKO_API_KEY
        settings.COINGECKO_API_KEY = "demo-test-key"
        try:
            with patch("app.gas_pricing.httpx.AsyncClient", return_value=client):
                await service.get_market_price_usd("BNB")
        finally:
            settings.COINGECKO_API_KEY = previous

        self.assertEqual(client.last_kwargs["headers"]["x-cg-demo-api-key"], "demo-test-key")

    async def test_rate_limit_uses_retry_after_and_prevents_retry_storm(self):
        from app.gas_pricing import GasPriceService

        client = _FakeAsyncClient(
            _FakePriceResponse(status_code=429, headers={"Retry-After": "45"})
        )
        service = GasPriceService()
        loop = asyncio.get_running_loop()
        before = loop.time()
        with patch("app.gas_pricing.httpx.AsyncClient", return_value=client):
            with self.assertRaises(GasPricingError):
                await service.get_market_price_usd("BNB")
            with self.assertRaises(GasPricingError):
                await service.get_market_price_usd("BNB")

        self.assertEqual(client.calls, 1)
        self.assertGreaterEqual(service._rate_limited_until, before + 44)


if __name__ == "__main__":
    unittest.main()
