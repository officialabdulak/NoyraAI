import pytest

from solders.keypair import Keypair

from app.gas_wallets import GasWalletValidationError, _base58_encode, validate_non_evm_wallet


SEED = "01" * 32


@pytest.mark.parametrize("network", ["sui", "aptos", "near"])
def test_ed25519_wallets_derive_deterministic_public_addresses(network):
    first = validate_non_evm_wallet(network, SEED)
    second = validate_non_evm_wallet(network, SEED)
    assert first == second
    if network == "near":
        assert first.startswith("ed25519:")
        assert len(first.split(":", 1)[1]) == 44
    else:
        assert len(first.removeprefix("0x")) == 64


def test_tron_wallet_derives_base58check_address():
    address = validate_non_evm_wallet("tron", "01" * 32)
    assert address.startswith("T")
    assert 30 <= len(address) <= 36




@pytest.mark.parametrize("network", ["tron", "sui", "aptos", "near", "inj", "atom"])
def test_non_evm_wallet_rejects_invalid_private_key(network):
    with pytest.raises(GasWalletValidationError):
        validate_non_evm_wallet(network, "not-a-private-key")


def test_non_evm_wallet_rejects_unknown_network():
    with pytest.raises(GasWalletValidationError):
        validate_non_evm_wallet("unknown", SEED)


def test_near_accepts_meteor_ed25519_base58_private_key():
    pair = Keypair.from_seed(bytes.fromhex("01" * 32))
    meteor_export = "ed25519:" + _base58_encode(pair.to_bytes())
    address = validate_non_evm_wallet("near", meteor_export)
    assert address == "ed25519:" + _base58_encode(bytes(pair.pubkey()))


def test_near_accepts_64_byte_hex_secret_key():
    pair = Keypair.from_seed(bytes.fromhex("02" * 32))
    address = validate_non_evm_wallet("near", pair.to_bytes().hex())
    assert address == "ed25519:" + _base58_encode(bytes(pair.pubkey()))


def test_near_rejects_mismatched_64_byte_secret_key():
    pair = Keypair.from_seed(bytes.fromhex("03" * 32))
    mismatched = bytearray(pair.to_bytes())
    mismatched[-1] ^= 1
    with pytest.raises(GasWalletValidationError):
        validate_non_evm_wallet("near", bytes(mismatched).hex())


@pytest.mark.parametrize(("network", "prefix"), [("inj", "inj1"), ("atom", "cosmos1")])
def test_cosmos_family_wallets_derive_chain_specific_bech32_addresses(network, prefix):
    address = validate_non_evm_wallet(network, SEED)
    assert address.startswith(prefix)
    assert 39 <= len(address) <= 45



@pytest.mark.parametrize(("network", "prefix"), [("inj", "inj1"), ("atom", "cosmos1")])
def test_cosmos_destination_validation_checks_prefix_and_bech32_checksum(network, prefix):
    from app.gas_wallets import validate_non_evm_destination

    address = validate_non_evm_wallet(network, SEED)
    assert address.startswith(prefix)
    assert validate_non_evm_destination(network, address) == address


@pytest.mark.parametrize(("network", "address"), [
    ("inj", "cosmos1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqmcn030"),
    ("atom", "inj1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqmcn030"),
    ("inj", "inj1not-a-valid-checksum"),
])
def test_cosmos_destination_validation_rejects_wrong_prefix_or_checksum(network, address):
    from app.gas_wallets import validate_non_evm_destination

    with pytest.raises(GasWalletValidationError):
        validate_non_evm_destination(network, address)


def test_near_destination_validation_accepts_account_ids_and_rejects_invalid_names():
    from app.gas_wallets import validate_non_evm_destination

    assert validate_non_evm_destination("near", "alice.testnet") == "alice.testnet"
    with pytest.raises(GasWalletValidationError):
        validate_non_evm_destination("near", "not a near account")
