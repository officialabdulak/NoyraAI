import hashlib
import unittest
from decimal import Decimal
from unittest.mock import patch

from eth_account import Account

from app.gas_networks import GasNetworkError, NativeGasAdapter, supported_native_assets
from app.gas_pricing import ASSETS, calculate_gas_quote
from app.gas_tron import TronNativeGasAdapter, TRON_MAINNET_CHAIN_ID, TRON_SHASTA_CHAIN_ID


class TronNativeGasAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = TronNativeGasAdapter()

    def test_trx_is_registered_for_native_purchases(self):
        self.assertIn("TRX", supported_native_assets())
        self.assertEqual(ASSETS["TRX"]["decimals"], 6)
        self.assertEqual(ASSETS["TRX"]["coingecko_id"], "tron")

    def test_tron_network_ids_are_distinct(self):
        with patch("app.gas_tron.get_settings", return_value=type("S", (), {"GAS_NATIVE_PURCHASES_TESTNET_ONLY": False})()):
            self.assertEqual(self.adapter._network()["chain_id"], TRON_MAINNET_CHAIN_ID)
        with patch("app.gas_tron.get_settings", return_value=type("S", (), {"GAS_NATIVE_PURCHASES_TESTNET_ONLY": True})()):
            self.assertEqual(self.adapter._network()["chain_id"], TRON_SHASTA_CHAIN_ID)

    def test_base58check_destination_validation(self):
        address = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
        self.assertEqual(self.adapter.validate_destination(address), address)
        with self.assertRaises(GasNetworkError):
            self.adapter.validate_destination("T9yD-invalid-address")

    def test_wallet_key_derivation_uses_existing_encrypted_wallet_validator(self):
        address = self.adapter.validate_private_key("1" * 64)
        self.assertTrue(address.startswith("T"))
        self.assertEqual(len(address), 34)

    def test_unsigned_transfer_hash_is_verified_before_signing(self):
        key = "1" * 64
        raw_data_hex = "0a020001"
        txid = hashlib.sha256(bytes.fromhex(raw_data_hex)).hexdigest()
        tx = {"txID": txid, "raw_data_hex": raw_data_hex}
        signed = self.adapter._sign(tx, key)
        self.assertEqual(len(signed["signature"]), 1)
        self.assertEqual(len(signed["signature"][0]), 130)
        signature = signed["signature"][0]
        recovered = Account._recover_hash(bytes.fromhex(txid), signature="0x" + signature[:128] + f"{int(signature[128:], 16) + 27:02x}")
        self.assertEqual(recovered.lower(), Account.from_key(key).address.lower())

    def test_changed_transaction_hash_is_rejected(self):
        with self.assertRaises(GasNetworkError):
            self.adapter._sign({"txID": "00" * 32, "raw_data_hex": "0a020001"}, "1" * 64)

    def test_bandwidth_reserve_includes_signature_and_result_margin(self):
        self.assertGreaterEqual(self.adapter._bandwidth("00" * 100), 100 + 72 + 64)

    def test_trx_quote_uses_six_decimal_precision(self):
        quote = calculate_gas_quote("TRX", Decimal("1"), Decimal("0.25"))
        self.assertEqual(quote.native_amount, Decimal("4.000000"))


class NativeGasTronDispatchTests(unittest.TestCase):
    def test_trx_uses_dedicated_adapter(self):
        adapter = NativeGasAdapter()
        self.assertIs(adapter.tron.__class__, TronNativeGasAdapter)

    def test_trx_destination_validation_is_chain_specific(self):
        adapter = NativeGasAdapter()
        self.assertEqual(
            adapter.validate_native_destination("TRX", "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"),
            "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb",
        )


if __name__ == "__main__":
    unittest.main()
