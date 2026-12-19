import pytest

from app.gas_wallets import GasWalletValidationError, validate_non_evm_wallet


SEED = "01" * 32


@pytest.mark.parametrize("network", ["sui", "aptos", "near"])
def test_ed25519_wallets_derive_deterministic_public_addresses(network):
    first = validate_non_evm_wallet(network, SEED)
    second = validate_non_evm_wallet(network, SEED)
    assert first == second
    assert len(first.removeprefix("0x")) == 64


def test_tron_wallet_derives_base58check_address():
    address = validate_non_evm_wallet("tron", "01" * 32)
    assert address.startswith("T")
    assert 30 <= len(address) <= 36


def test_sei_wallet_derives_bech32_address():
    address = validate_non_evm_wallet("sei", "01" * 32)
    assert address.startswith("sei1")
    assert len(address) > 30


@pytest.mark.parametrize("network", ["tron", "sui", "aptos", "near", "sei"])
def test_non_evm_wallet_rejects_invalid_private_key(network):
    with pytest.raises(GasWalletValidationError):
        validate_non_evm_wallet(network, "not-a-private-key")


def test_non_evm_wallet_rejects_unknown_network():
    with pytest.raises(GasWalletValidationError):
        validate_non_evm_wallet("unknown", SEED)
