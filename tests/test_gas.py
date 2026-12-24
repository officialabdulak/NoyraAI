import asyncio
import unittest
from decimal import Decimal

from app.gas import GasError, GasService, naira_to_usd, normalize_usd


class GasUsdConversionTests(unittest.TestCase):
    def test_naira_deposit_uses_default_gas_rate(self):
        self.assertEqual(naira_to_usd("16000"), Decimal("10.00000000"))

    def test_naira_conversion_accepts_rate_snapshot(self):
        self.assertEqual(naira_to_usd("17000", rate="1700"), Decimal("10.00000000"))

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


class FakeGasDepositConnection:
    def __init__(self, status="swept"):
        self.payment = {
            "id": 41,
            "telegram_id": 123,
            "amount": Decimal("10.25"),
            "tx_hash": "balance-check:deposit",
            "sweep_tx_hash": "0xsweep",
            "status": status,
            "purpose": "gas",
            "token_symbol": "USDC",
            "payment_method_id": 7,
            "network_name": "Base",
        }
        self.balance = Decimal("5.00")
        self.ledger = []

    async def fetchrow(self, sql, *args):
        if "FROM payments p" in sql:
            return dict(self.payment)
        if "SELECT balance_usd FROM gas_accounts" in sql:
            return {"balance_usd": self.balance}
        if "SELECT id FROM gas_ledger WHERE source_payment_id" in sql:
            if self.ledger:
                return {"id": 1}
            return None
        return None

    async def execute(self, sql, *args):
        if "UPDATE gas_accounts SET balance_usd" in sql:
            self.balance = Decimal(str(args[1]))
        if "INSERT INTO gas_ledger" in sql:
            self.ledger.append(args)
        return "OK"


class GasCryptoSweepCreditTests(unittest.TestCase):
    def test_gas_is_not_credited_before_treasury_sweep(self):
        connection = FakeGasDepositConnection(status="sweeping")
        with self.assertRaises(GasError):
            asyncio.run(GasService().credit_crypto_after_sweep(connection, 41))
        self.assertEqual(connection.balance, Decimal("5.00"))
        self.assertEqual(connection.ledger, [])

    def test_swept_crypto_payment_is_credited_once(self):
        connection = FakeGasDepositConnection(status="swept")
        first = asyncio.run(GasService().credit_crypto_after_sweep(connection, 41))
        second = asyncio.run(GasService().credit_crypto_after_sweep(connection, 41))
        self.assertEqual(first, Decimal("15.25"))
        self.assertEqual(second, Decimal("15.25"))
        self.assertEqual(connection.balance, Decimal("15.25"))
        self.assertEqual(len(connection.ledger), 1)


class FakeGasNairaConnection:
    def __init__(self):
        self.payment = {
            "reference": "gas-test-ref",
            "telegram_id": 123,
            "purpose": "gas",
            "amount_kobo": 1600000,
            "ngn_per_usd": Decimal("1600"),
            "status": "pending",
        }
        self.balance = Decimal("0")
        self.ledger = []

    async def fetchrow(self, sql, *args):
        if "FROM paystack_transactions" in sql:
            return dict(self.payment)
        if "SELECT balance_usd FROM gas_accounts" in sql:
            return {"balance_usd": self.balance}
        if "SELECT id FROM gas_ledger WHERE reference" in sql:
            return {"id": 1} if self.ledger else None
        return None

    async def execute(self, sql, *args):
        if "UPDATE gas_accounts SET balance_usd" in sql:
            self.balance = Decimal(str(args[1]))
        if "INSERT INTO gas_ledger" in sql:
            self.ledger.append(args)
        return "OK"


class GasNairaCreditTests(unittest.TestCase):
    def test_verified_naira_payment_uses_checkout_rate_snapshot(self):
        connection = FakeGasNairaConnection()
        connection.payment["amount_kobo"] = 1700000
        connection.payment["ngn_per_usd"] = Decimal("1700")
        balance = asyncio.run(
            GasService().credit_naira_after_verification(
                connection, "gas-test-ref", 123, Decimal("17000")
            )
        )
        self.assertEqual(balance, Decimal("10.00000000"))
        self.assertEqual(connection.balance, Decimal("10.00000000"))

    def test_verified_naira_payment_credits_usd_at_fixed_rate(self):
        connection = FakeGasNairaConnection()
        first = asyncio.run(
            GasService().credit_naira_after_verification(
                connection, "gas-test-ref", 123, Decimal("16000")
            )
        )
        second = asyncio.run(
            GasService().credit_naira_after_verification(
                connection, "gas-test-ref", 123, Decimal("16000")
            )
        )
        self.assertEqual(first, Decimal("10.00000000"))
        self.assertEqual(second, Decimal("10.00000000"))
        self.assertEqual(connection.balance, Decimal("10.00000000"))
        self.assertEqual(len(connection.ledger), 1)

    def test_naira_payment_for_another_user_is_rejected(self):
        connection = FakeGasNairaConnection()
        with self.assertRaises(GasError):
            asyncio.run(
                GasService().credit_naira_after_verification(
                    connection, "gas-test-ref", 999, Decimal("16000")
                )
            )
        self.assertEqual(connection.balance, Decimal("0"))
        self.assertEqual(connection.ledger, [])
