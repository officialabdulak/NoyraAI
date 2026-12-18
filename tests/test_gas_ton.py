import unittest
from decimal import Decimal

from app.gas_networks import supported_native_assets
from app.gas_ton import TON_NETWORK_FEE_RESERVE, TonNativeGasAdapter


class TonNativeGasAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = TonNativeGasAdapter()

    def test_ton_is_enabled_for_native_purchase_routing(self):
        self.assertIn("TON", supported_native_assets())

    def test_ton_uses_toncenter_not_alchemy(self):
        self.assertEqual(
            self.adapter._network()["base_url"],
            "https://testnet.toncenter.com/api/v2",
        )
        self.assertIn("toncenter.com", self.adapter._network()["base_url"])
        self.assertNotIn("alchemy", self.adapter._network()["base_url"].lower())

    def test_ton_network_fee_reserve_is_positive(self):
        self.assertGreater(TON_NETWORK_FEE_RESERVE, Decimal("0"))

    def test_message_hash_match_supports_hex_and_base64(self):
        raw = bytes(range(32))
        import base64
        hex_hash = raw.hex()
        b64_hash = base64.b64encode(raw).decode("ascii")
        self.assertTrue(self.adapter._message_hash_matches(hex_hash, b64_hash))

    def test_message_hash_mismatch_is_rejected(self):
        self.assertFalse(self.adapter._message_hash_matches("aa" * 32, "bb" * 32))

    def test_invalid_destination_is_rejected(self):
        with self.assertRaises(Exception):
            self.adapter.validate_destination("not-a-ton-address")


if __name__ == "__main__":
    unittest.main()
