import asyncio

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app import gas_cosmos
from app.gas_wallets import _cosmos_address


class R:
    def raise_for_status(self):
        pass

    def json(self):
        return {"result": {"node_info": {"network": "provider"}, "sync_info": {"latest_block_height": "10"}}}


class C:
    def __init__(self, *, timeout):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get(self, url):
        return R()


def test_cosmos_theta_probe_read_only():
    result = asyncio.run(gas_cosmos.probe_testnet(client_factory=C))
    assert result["chain_id"] == "provider"
    assert result["broadcast_enabled"] is False
    assert result["user_purchases_enabled"] is False


def test_cosmos_direct_sign_builds_verifiable_offline_tx():
    private_key = "11" * 32
    destination = _cosmos_address("22" * 32, "cosmos")
    result = gas_cosmos.build_signed_testnet_transfer(
        private_key=private_key,
        destination=destination,
        amount=125000,
        denom="uatom",
        fee_amount=500,
        gas_limit=200000,
        sequence=0,
        account_number=0,
        chain_id=gas_cosmos.TESTNET_CHAIN_ID,
    )
    signature = bytes.fromhex(result["signature"])
    assert len(signature) == 64
    assert result["sender"] == _cosmos_address(private_key, "cosmos")
    assert result["destination"] == destination
    assert result["broadcasted"] is False
    assert result["user_purchases_enabled"] is False

    public_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256K1(), bytes.fromhex(result["public_key"])
    )
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    public_key.verify(
        encode_dss_signature(r, s),
        __import__("base64").b64decode(result["sign_doc_bytes"]),
        ec.ECDSA(hashes.SHA256()),
    )
    assert s <= gas_cosmos._SECP256K1_ORDER // 2


def test_cosmos_signing_rejects_non_testnet_chain():
    with pytest.raises(ValueError, match="Provider Testnet"):
        gas_cosmos.build_signed_testnet_transfer(
            private_key="11" * 32,
            destination=_cosmos_address("22" * 32, "cosmos"),
            amount=1,
            denom="uatom",
            fee_amount=1,
            gas_limit=1,
            sequence=0,
            account_number=0,
            chain_id="cosmoshub-4",
        )


def test_cosmos_signing_rejects_invalid_amount_and_destination():
    common = {
        "private_key": "11" * 32,
        "destination": _cosmos_address("22" * 32, "cosmos"),
        "denom": "uatom",
        "fee_amount": 1,
        "gas_limit": 1,
        "sequence": 0,
        "account_number": 0,
        "chain_id": gas_cosmos.TESTNET_CHAIN_ID,
    }
    with pytest.raises(ValueError, match="amount"):
        gas_cosmos.build_signed_testnet_transfer(**common, amount=0)
    with pytest.raises(Exception):
        gas_cosmos.build_signed_testnet_transfer(**{**common, "destination": "cosmos1invalid"}, amount=1)



def test_cosmos_adapter_targets_active_provider_testnet_and_stays_locked():
    assert gas_cosmos.TESTNET_CHAIN_ID == "provider"
    assert "provider-sentry-01.hub-testnet.polypore.xyz" in gas_cosmos.TESTNET_RPC
    assert "provider-sentry-01.hub-testnet.polypore.xyz" in gas_cosmos.TESTNET_REST
    assert gas_cosmos.MAINNET_BROADCAST_PERMITTED is False
    assert gas_cosmos.TESTNET_BROADCAST_ENABLED is False
    assert gas_cosmos.USER_PURCHASES_ENABLED is False


def test_cosmos_tx_hash_is_sha256_uppercase():
    raw = b"cosmos provider testnet tx"
    import hashlib
    assert gas_cosmos.cosmos_tx_hash(raw) == hashlib.sha256(raw).hexdigest().upper()
