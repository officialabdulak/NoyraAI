import unittest
from decimal import Decimal

from app.gas import GasError, naira_to_usd, normalize_usd


class GasUsdConversionTests(unittest.TestCase):
    def test_naira_deposit_uses_fixed_sixteen_hundred_rate(self):
        self.assertEqual(naira_to_usd("16000"), Decimal("10.00000000"))

    def test_naira_conversion_preserves_eight_decimal_places(self):
        self.assertEqual(naira_to_usd("1600.50"), Decimal("1.00031250"))

    def test_crypto_usd_amount_is_rounded_down_to_ledger_precision(self):
        self.assertEqual(normalize_usd("10.123456789"), Decimal("10.12345678"))

    def test_zero_and_negative_amounts_are_rejected(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(GasError):
                    normalize_usd(value)

    def test_invalid_naira_amount_is_rejected(self):
        with self.assertRaises(GasError):
            naira_to_usd("not-a-number")


if __name__ == "__main__":
    unittest.main()
