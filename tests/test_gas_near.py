import asyncio
import hashlib
import base64

import pytest
from solders.keypair import Keypair

from app import gas_near
from app.gas_wallets import _base58_encode


class R:
    def raise_for_status(self): pass
    def json(self): return {"result": {"chain_id": "testnet", "sync_info": {"latest_block_height": "8"}}}


class C:
    def __init__(self, *, timeout): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def post(self, *a, **k): return R()


def test_near_probe_read_only():
    result = asyncio.run(gas_near.probe_testnet(client_factory=C))
    assert result["chain_id"] == "testnet"
    assert result["broadcast_enabled"] is False
    assert result["user_purchases_enabled"] is False


def test_near_transfer_borsh_fields_and_signature_are_deterministic():
    pair = Keypair.from_seed(bytes.fromhex("11" * 32))
    block_hash = _base58_encode(bytes(range(32)))
    kwargs = dict(
        private_key=pair.to_bytes().hex(),
        signer_id="sender.testnet",
        receiver_id="receiver.testnet",
        nonce=9,
        block_hash=block_hash,
        amount_yocto=123456789,
    )
    first = gas_near.sign_transfer_transaction(**kwargs)
    second = gas_near.sign_transfer_transaction(**kwargs)
    assert first == second
    assert first.transaction_bytes.startswith(b"\x0e\x00\x00\x00sender.testnet")
    assert first.transaction_bytes[-21] == 1  # one action
    assert first.transaction_bytes[-17] == 3  # Action::Transfer (after the u32 action count and before the u128 amount)
    assert first.transaction_bytes[-16:] == (123456789).to_bytes(16, "little")
    digest = hashlib.sha256(first.transaction_bytes).digest()
    assert first.transaction_hash == _base58_encode(digest)
    assert first.signed_bytes[:-65] == first.transaction_bytes
    assert first.signed_bytes[-65] == 0  # Signature::ED25519
    assert base64.b64decode(first.signed_base64) == first.signed_bytes


@pytest.mark.parametrize("nonce,amount", [(0, 1), (-1, 1), (2**64, 1), (1, 0), (1, -1), (1, 2**128)])
def test_near_transfer_rejects_invalid_nonce_and_amount(nonce, amount):
    pair = Keypair.from_seed(bytes.fromhex("22" * 32))
    with pytest.raises(ValueError):
        gas_near.build_transfer_transaction(
            signer_id="sender.testnet", receiver_id="receiver.testnet",
            public_key=bytes(pair.pubkey()), nonce=nonce,
            block_hash=_base58_encode(bytes(range(32))), amount_yocto=amount,
        )


def test_near_transfer_rejects_bad_block_hash():
    pair = Keypair.from_seed(bytes.fromhex("33" * 32))
    with pytest.raises(ValueError):
        gas_near.build_transfer_transaction(
            signer_id="sender.testnet", receiver_id="receiver.testnet",
            public_key=bytes(pair.pubkey()), nonce=1, block_hash="bad",
            amount_yocto=1,
        )


class RpcResponse:
    def __init__(self, payload): self.payload = payload
    def raise_for_status(self): pass
    def json(self): return self.payload


class ContextClient:
    def __init__(self, *, timeout): self.calls = []
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def post(self, url, *, json):
        self.calls.append(json)
        if json["method"] == "query" and json["params"]["request_type"] == "view_access_key":
            return RpcResponse({"result": {"nonce": 14}})
        if json["method"] == "status":
            return RpcResponse({"result": {"sync_info": {
                "latest_block_hash": _base58_encode(bytes(range(32))),
                "latest_block_height": "100",
            }}})
        if json["method"] == "query":
            return RpcResponse({"result": {"amount": "123456789"}})
        raise AssertionError(json)


def test_near_signing_context_reads_access_nonce_and_final_block():
    result = asyncio.run(gas_near.fetch_signing_context(
        "sender.testnet", "ed25519:" + _base58_encode(b"p" * 32), client_factory=ContextClient
    ))
    assert result == {
        "nonce": 15,
        "block_hash": _base58_encode(bytes(range(32))),
        "block_height": 100,
    }


def test_near_balance_is_returned_as_exact_yocto_integer():
    assert asyncio.run(gas_near.fetch_balance_yocto(
        "sender.testnet", client_factory=ContextClient
    )) == 123456789
