import unittest
from unittest.mock import patch
from decimal import Decimal

from app.gas_networks import supported_native_assets
from ton_core import Address, NetworkGlobalID, WorkchainID

from app.gas_ton import TON_NETWORK_FEE_RESERVE, TonNativeGasAdapter


class TonNativeGasAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = TonNativeGasAdapter()

    def test_ton_is_enabled_for_native_purchase_routing(self):
        self.assertIn("TON", supported_native_assets())

    def test_ton_uses_toncenter_not_alchemy(self):
        self.assertEqual(
            self.adapter._network()["base_url"],
            "https://toncenter.com/api/v2",
        )
        self.assertIn("toncenter.com", self.adapter._network()["base_url"])
        self.assertNotIn("alchemy", self.adapter._network()["base_url"].lower())

    def test_ton_network_fee_reserve_is_positive(self):
        self.assertGreater(TON_NETWORK_FEE_RESERVE, Decimal("0"))

    def test_v5_network_id_is_selected_from_network_mode(self):
        self.assertEqual(self.adapter._sdk_network(), NetworkGlobalID.MAINNET)

    def test_v5_address_normalization_ignores_bounceable_flag(self):
        raw = "0:" + ("11" * 32)
        bounceable = Address(raw).to_str(is_bounceable=True)
        non_bounceable = Address(raw).to_str(is_bounceable=False)
        self.assertEqual(
            self.adapter._raw_address(bounceable),
            self.adapter._raw_address(non_bounceable),
        )

    def test_v5_address_normalization_keeps_account_identity(self):
        first = "0:" + ("11" * 32)
        second = "0:" + ("22" * 32)
        self.assertNotEqual(
            self.adapter._raw_address(first),
            self.adapter._raw_address(second),
        )

    def test_wallet_derivation_uses_supported_sdk_signature(self):
        fake_wallet = type("Wallet", (), {"address": Address("0:" + ("11" * 32))})()
        with patch("app.gas_ton.ToncenterClient"), patch(
            "app.gas_ton.WalletV5R1.from_mnemonic",
            return_value=(fake_wallet, None, None, []),
        ) as derive:
            address = self.adapter.validate_private_key(" ".join(["abandon"] * 23 + ["art"]))
        self.assertEqual(address, fake_wallet.address.to_str(is_bounceable=False))
        self.assertEqual(derive.call_args.kwargs, {"validate": True, "workchain": WorkchainID.BASECHAIN})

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


class NativeGasTonDispatchTests(unittest.TestCase):
    def test_ton_dispatch_drops_evm_only_chain_id(self):
        import asyncio
        from app.gas_networks import NativeGasAdapter

        class FakeTonAdapter:
            def __init__(self):
                self.call = None

            async def estimate_transfer(self, *args, **kwargs):
                self.call = (args, kwargs)
                return "ton-estimate"

        adapter = NativeGasAdapter()
        fake_ton = FakeTonAdapter()
        adapter.ton = fake_ton
        result = asyncio.run(adapter.estimate_transfer(
            "TON", "destination", Decimal("1"), Decimal("2"), chain_id=239
        ))
        self.assertEqual(result, "ton-estimate")
        self.assertEqual(fake_ton.call, (("TON", "destination", Decimal("1"), Decimal("2")), {}))


if __name__ == "__main__":
    unittest.main()


class TonWalletV5RecognitionTests(unittest.IsolatedAsyncioTestCase):
    async def test_v5_wallet_uses_seqno_get_method_not_generic_wallet_flag(self):
        from unittest.mock import AsyncMock

        adapter = TonNativeGasAdapter()
        adapter._request = AsyncMock(side_effect=[
            {"state": "active", "balance": "2500000000"},
            {"exit_code": 0, "stack": [["num", "0x2a"]]},
        ])
        info = await adapter._wallet_info("0:" + ("11" * 32))
        self.assertEqual(info, {"seqno": 42, "balance": 2500000000})
        self.assertEqual(adapter._request.await_args_list[0].args, (
            "getAddressInformation", {"address": "0:" + ("11" * 32)}
        ))
        self.assertEqual(adapter._request.await_args_list[1].args, (
            "runGetMethod",
            {"address": "0:" + ("11" * 32), "method": "seqno", "stack": []},
        ))

    async def test_v5_wallet_rejects_contract_without_seqno_method(self):
        from unittest.mock import AsyncMock
        from app.gas_networks import GasNetworkError

        adapter = TonNativeGasAdapter()
        adapter._request = AsyncMock(side_effect=[
            {"state": "active", "balance": "2500000000"},
            {"exit_code": 11, "stack": []},
        ])
        with self.assertRaisesRegex(GasNetworkError, "seqno method"):
            await adapter._wallet_info("0:" + ("11" * 32))

    async def test_v5_wallet_requires_active_account(self):
        from unittest.mock import AsyncMock
        from app.gas_networks import GasNetworkError

        adapter = TonNativeGasAdapter()
        adapter._request = AsyncMock(return_value={"state": "uninit", "balance": "0"})
        with self.assertRaisesRegex(GasNetworkError, "deployed and active"):
            await adapter._wallet_info("0:" + ("11" * 32))
        adapter._request.assert_awaited_once()
