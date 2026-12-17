import unittest
from decimal import Decimal

from app.credit_pricing import (
    WHITELIST_NGN_PER_CREDIT,
    WHITELIST_USD_PER_CREDIT,
)


class CreditPurchaseWhitelistPricingTests(unittest.TestCase):
    def test_naira_whitelist_rate_is_one_naira_per_credit(self):
        self.assertEqual(Decimal(1000) * WHITELIST_NGN_PER_CREDIT, Decimal("1000"))

    def test_crypto_whitelist_rate_is_75_cents_per_thousand_credits(self):
        self.assertEqual(Decimal(1000) * WHITELIST_USD_PER_CREDIT, Decimal("0.75"))


if __name__ == "__main__":
    unittest.main()
