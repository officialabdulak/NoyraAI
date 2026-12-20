import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from app.credit_pricing import (
    WHITELIST_NGN_PER_CREDIT,
    WHITELIST_USD_PER_CREDIT,
    credit_purchase_ngn_per_credit,
    credit_purchase_usd_per_credit,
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


if __name__ == "__main__":
    unittest.main()
