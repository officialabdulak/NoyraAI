import asyncio
from types import SimpleNamespace

from app.payments import PaymentService


class FakeLogEth:
    def __init__(self, logs):
        self.logs = logs

    def get_logs(self, _filter):
        return self.logs


def _transfer_log(token, block_number, amount):
    return {
        "address": token,
        "blockNumber": block_number,
        "data": int(amount).to_bytes(32, "big"),
    }


def test_gas_deposit_requires_chain_confirmations_before_sweep():
    token = "0x0000000000000000000000000000000000000002"
    deposit = "0x0000000000000000000000000000000000000001"
    eth = FakeLogEth([_transfer_log(token, 101, 10_000_000)])
    w3 = SimpleNamespace(eth=eth)

    state = asyncio.run(
        PaymentService()._gas_deposit_confirmation_state(
            {"gas_scan_from_block": 100},
            {"chain_id": 8453, "network_name": "Base"},
            deposit, token, w3, 105,
        )
    )

    assert state["total_raw"] == 10_000_000
    assert state["confirmed_raw"] == 10_000_000
    assert state["pending_raw"] == 0
    assert state["required_confirmations"] == 5


def test_gas_deposit_with_unconfirmed_transfer_stays_pending():
    token = "0x0000000000000000000000000000000000000002"
    deposit = "0x0000000000000000000000000000000000000001"
    eth = FakeLogEth([_transfer_log(token, 103, 10_000_000)])
    w3 = SimpleNamespace(eth=eth)

    state = asyncio.run(
        PaymentService()._gas_deposit_confirmation_state(
            {"gas_scan_from_block": 100},
            {"chain_id": 8453, "network_name": "Base"},
            deposit, token, w3, 105,
        )
    )

    assert state["confirmed_raw"] == 0
    assert state["pending_raw"] == 10_000_000
    assert state["current_confirmations"] == 3
    assert state["required_confirmations"] == 5
