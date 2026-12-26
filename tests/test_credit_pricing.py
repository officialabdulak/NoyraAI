import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from app.credit_pricing import (
    WHITELIST_NGN_PER_CREDIT,
    WHITELIST_USD_PER_CREDIT,
    credit_purchase_ngn_per_credit,
    credit_purchase_usd_per_credit,
    x_service_credits_per_unit,
    x_service_rate,
    x_service_total_credits,
    x_views_credits_per_1000,
)


class CreditPurchaseWhitelistPricingTests(unittest.IsolatedAsyncioTestCase):
    async def test_special_rates_are_disabled_during_bonus_campaign(self):
        with patch("app.credit_pricing.is_credit_purchase_bonus_campaign_active", new=AsyncMock(return_value=True)):
            self.assertIsNone(await credit_purchase_ngn_per_credit(123))
            self.assertIsNone(await credit_purchase_usd_per_credit(123))

    async def test_special_rates_resume_after_bonus_campaign(self):
        with (
            patch("app.credit_pricing.is_credit_purchase_bonus_campaign_active", new=AsyncMock(return_value=False)),
            patch("app.credit_pricing.is_credit_purchase_whitelisted", new=AsyncMock(return_value=True)),
        ):
            self.assertEqual(await credit_purchase_ngn_per_credit(123), WHITELIST_NGN_PER_CREDIT)
            self.assertEqual(await credit_purchase_usd_per_credit(123), WHITELIST_USD_PER_CREDIT)

    def test_naira_whitelist_rate_is_one_naira_per_credit(self):
        self.assertEqual(Decimal(1000) * WHITELIST_NGN_PER_CREDIT, Decimal("1000"))

    def test_crypto_whitelist_rate_is_75_cents_per_thousand_credits(self):
        self.assertEqual(Decimal(1000) * WHITELIST_USD_PER_CREDIT, Decimal("0.75"))


    async def test_regular_x_service_rates_remain_unchanged(self):
        rates = {"likes_regular":"2.5","reposts_regular":"12","bookmarks_regular":"4","views_slow_regular":"10","views_quick_regular":"15"}
        with (
            patch("app.credit_pricing.is_credit_purchase_whitelisted", new=AsyncMock(return_value=False)),
            patch("app.secure_config.get_x_boost_rate", new=AsyncMock(side_effect=lambda key: rates[key])),
        ):
            self.assertEqual(await x_service_rate(123, "likes"), Decimal("2.5"))
            self.assertEqual(await x_service_credits_per_unit(123, "likes"), Decimal("2.5"))
            self.assertEqual(await x_service_total_credits(123, "likes", 15), 38)
            self.assertEqual(await x_service_total_credits(123, "likes", 25), 63)
            self.assertEqual(await x_service_total_credits(123, "likes", 50), 125)
            self.assertEqual(await x_service_total_credits(123, "likes", 100), 250)
            self.assertEqual(await x_service_credits_per_unit(123, "reposts"), 12)
            self.assertEqual(await x_service_credits_per_unit(123, "bookmarks"), 4)
            self.assertEqual(await x_views_credits_per_1000(123, "slow"), 10)
            self.assertEqual(await x_views_credits_per_1000(123, "quick"), 15)

    async def test_whitelisted_x_service_rates_use_special_prices(self):
        rates = {"likes_special":"3","reposts_special":"15","bookmarks_special":"5","views_slow_special":"15","views_quick_special":"20"}
        with (
            patch("app.credit_pricing.is_credit_purchase_whitelisted", new=AsyncMock(return_value=True)),
            patch("app.secure_config.get_x_boost_rate", new=AsyncMock(side_effect=lambda key: rates[key])),
        ):
            self.assertEqual(await x_service_rate(123, "likes"), Decimal("3"))
            self.assertEqual(await x_service_total_credits(123, "likes", 15), 45)
            self.assertEqual(await x_service_total_credits(123, "likes", 25), 75)
            self.assertEqual(await x_service_credits_per_unit(123, "reposts"), 15)
            self.assertEqual(await x_service_credits_per_unit(123, "bookmarks"), 5)
            self.assertEqual(await x_views_credits_per_1000(123, "slow"), 15)
            self.assertEqual(await x_views_credits_per_1000(123, "quick"), 20)

    async def test_unknown_service_pricing_is_rejected(self):
        with self.assertRaises(ValueError):
            await x_service_credits_per_unit(123, "followers")
        with self.assertRaises(ValueError):
            await x_views_credits_per_1000(123, "unknown")


if __name__ == "__main__":
    unittest.main()
