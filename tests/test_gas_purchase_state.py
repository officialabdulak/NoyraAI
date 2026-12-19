import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
from web3 import Web3

import app.gas as gas_module
from app.gas import GasError, GasService

@pytest.fixture(autouse=True)
def default_gas_settings(monkeypatch):
    monkeypatch.setattr(
        gas_module,
        "get_settings",
        lambda: SimpleNamespace(
            GAS_TEST_CREDITS_ENABLED=False,
            GAS_NATIVE_PURCHASES_ENABLED=False,
            GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
            super_admin_ids={123},
        ),
    )
from app.gas_networks import (
    EvmNativeGasAdapter,
    SolanaNativeGasAdapter,
    native_gas_adapter,
    supported_native_assets,
    GasNetworkError,
    supported_evm_assets,
    validate_native_destination,
)
from app.gas_pricing import calculate_gas_quote


def test_only_evm_assets_are_enabled_in_the_current_native_adapter():
    assert supported_evm_assets() == ("ETH", "BNB", "POL", "AVAX", "CELO", "XDAI", "MNT", "S", "CRO", "BERA", "MON", "HYPE", "SEI")


def test_native_destination_validation_is_chain_specific():
    address = "0x0000000000000000000000000000000000000001"
    assert validate_native_destination("ETH", address) == Web3.to_checksum_address(address)
    with pytest.raises(GasNetworkError):
        validate_native_destination("SOL", address)
    with pytest.raises(GasNetworkError):
        validate_native_destination("BNB", "not-an-address")


def test_quote_includes_service_fee_and_separate_network_fee():
    quote = calculate_gas_quote(
        "ETH", "10", "2500",
        network_fee_usd="0.01234567",
        network_fee_native="0.000004938268",
    )
    assert quote.service_fee_usd == Decimal("0.20000000")
    assert quote.network_fee_usd == Decimal("0.01234567")
    assert quote.total_debit_usd == Decimal("10.21234567")
    assert quote.native_amount == Decimal("0.004000000000000000")


def test_network_fee_must_be_non_negative_and_finite():
    for value in ("-0.01", "NaN", "Infinity"):
        with pytest.raises(Exception):
            calculate_gas_quote("ETH", "10", "2500", network_fee_usd=value)


def test_evm_fee_estimate_uses_the_selected_network_and_hot_wallet(monkeypatch):
    adapter = EvmNativeGasAdapter()
    hot_address = "0x0000000000000000000000000000000000000002"

    class FakeEth:
        gas_price = 100

        def estimate_gas(self, tx):
            assert tx["from"] == hot_address
            assert tx["to"] == Web3.to_checksum_address("0x0000000000000000000000000000000000000001")
            return 21_000

        def get_balance(self, address):
            assert address == hot_address
            return 10**20

    fake_w3 = SimpleNamespace(eth=FakeEth())

    async def fake_web3(asset, chain_id=None):
        assert asset == "ETH"
        return fake_w3, {
            "network": "Ethereum",
            "chain_id": 1,
            "explorer": "https://etherscan.io",
            "poa": False,
        }

    monkeypatch.setattr(adapter, "_web3", fake_web3)
    monkeypatch.setattr(gas_module, "pool", lambda: None)
    monkeypatch.setattr("app.gas_networks._hot_account", lambda network=None: SimpleNamespace(address=hot_address))

    estimate = asyncio.run(adapter.estimate_transfer(
        "ETH",
        "0x0000000000000000000000000000000000000001",
        Decimal("0.004"),
        Decimal("2500"),
    ))
    assert estimate.chain_id == 1
    assert estimate.gas_limit == 25_200
    assert estimate.max_fee_per_gas == 120
    assert estimate.network_fee_native == Decimal(25_200 * 120) / Decimal(10**18)
    assert estimate.network_fee_usd > 0


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeConnection:
    def __init__(self, quote, balance, test_balance="0"):
        self.quote = quote
        self.balance = Decimal(str(balance))
        self.test_balance = Decimal(str(test_balance))
        self.ledger = []
        self.test_ledger = []
        self.executed = []

    def transaction(self):
        return FakeTransaction()

    async def fetchrow(self, sql, *args):
        if "SELECT * FROM gas_purchase_quotes" in sql:
            return dict(self.quote)
        if "SELECT balance_usd FROM gas_test_accounts" in sql:
            return {"balance_usd": self.test_balance}
        if "SELECT balance_usd FROM gas_accounts" in sql:
            return {"balance_usd": self.balance}
        if "UPDATE gas_purchase_quotes" in sql and "SET status='paid_reserved'" in sql:
            self.quote["status"] = "paid_reserved"
            return dict(self.quote)
        if "UPDATE gas_purchase_quotes" in sql and "SET status='payment_pending'" in sql:
            self.quote["status"] = "payment_pending"
            return dict(self.quote)
        if "UPDATE gas_purchase_quotes" in sql and "status='reserved'" in sql:
            self.quote["status"] = "reserved"
            if "test_only=$2" in sql:
                self.quote["test_only"] = bool(args[1])
            return dict(self.quote)
        if "UPDATE gas_purchase_quotes" in sql and "status='completed'" in sql:
            self.quote["status"] = "completed"
            self.quote["actual_network_fee_native"] = args[2]
            self.quote["actual_network_fee_usd"] = args[3]
            self.quote["actual_total_debit_usd"] = args[4]
            return dict(self.quote)
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        if "UPDATE gas_accounts SET balance_usd" in sql:
            self.balance = Decimal(str(args[1]))
        if "UPDATE gas_test_accounts SET balance_usd" in sql:
            self.test_balance = Decimal(str(args[1]))
        if "INSERT INTO gas_ledger" in sql:
            self.ledger.append((sql, args))
        if "INSERT INTO gas_test_ledger" in sql:
            self.test_ledger.append((sql, args))
        return "OK"


class FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_args):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return FakeAcquire(self.conn)


def _quote_row(status="quoted", expires_in_seconds=60, total="10.20000000"):
    from datetime import datetime, timedelta, timezone
    return {
        "id": __import__("uuid").uuid4(),
        "telegram_id": 123,
        "asset": "ETH",
        "network": "Ethereum",
        "chain_id": 1,
        "destination_address": "0x0000000000000000000000000000000000000001",
        "requested_usd": Decimal("10"),
        "service_fee_usd": Decimal("0.20"),
        "network_fee_usd": Decimal("0"),
        "total_debit_usd": Decimal(total),
        "market_price_usd": Decimal("2500"),
        "native_amount": Decimal("0.004"),
        "native_network_fee": Decimal("0"),
        "status": status,
        "expires_at": datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds),
        "session_id": __import__("uuid").uuid4(),
        "session_expires_at": datetime.now(timezone.utc) + timedelta(minutes=15),
    }


def test_reserve_purchase_atomically_debits_gas_and_writes_one_ledger_entry(monkeypatch):
    quote = _quote_row()
    conn = FakeConnection(quote, "25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=False,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=False,
        super_admin_ids=set(),
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert result["status"] == "reserved"
    assert conn.balance == Decimal("14.80000000")
    assert len(conn.ledger) == 1
    assert conn.ledger[0][1][1] == Decimal("-10.20000000")
    assert conn.ledger[0][1][3] == f"gas-purchase:{quote['id']}"


def test_grant_test_credit_touches_only_test_account_and_ledger(monkeypatch):
    quote = _quote_row()
    conn = FakeConnection(quote, "8")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=True,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    balance = asyncio.run(GasService().grant_test_credit(123, "10"))

    assert balance == Decimal("10")
    assert conn.balance == Decimal("8")
    assert conn.test_balance == Decimal("10")
    assert not conn.ledger
    assert len(conn.test_ledger) == 1
    assert conn.test_ledger[0][1][1] == Decimal("10")


def test_test_credit_reserve_uses_only_isolated_test_account_and_ledger(monkeypatch):
    quote = _quote_row()
    quote["network"] = "Ethereum Sepolia"
    quote["chain_id"] = 11155111
    conn = FakeConnection(quote, "25", test_balance="25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=True,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert result["test_only"] is True
    assert conn.balance == Decimal("25")
    assert conn.test_balance == Decimal("14.80000000")
    assert not conn.ledger
    assert len(conn.test_ledger) == 1
    assert conn.test_ledger[0][1][1] == Decimal("-10.20000000")


def test_test_credit_mode_blocks_non_admin_native_spending(monkeypatch):
    quote = _quote_row()
    quote["network"] = "Ethereum Sepolia"
    quote["chain_id"] = 11155111
    conn = FakeConnection(quote, "25", test_balance="25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=True,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="locked"):
        asyncio.run(GasService().reserve_purchase(456, str(quote["id"])))

    assert conn.balance == Decimal("25")
    assert conn.test_balance == Decimal("25")
    assert not conn.ledger and not conn.test_ledger


def test_super_admin_uses_testnet_balance_when_native_purchases_are_disabled(monkeypatch):
    quote = _quote_row()
    quote["network"] = "Ethereum Sepolia"
    quote["chain_id"] = 11155111
    conn = FakeConnection(quote, "25", test_balance="25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=False,
        GAS_NATIVE_PURCHASES_ENABLED=False,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert result["status"] == "reserved"
    assert result["test_only"] is True
    assert conn.balance == Decimal("25")
    assert conn.test_balance == Decimal("14.80000000")
    assert not conn.ledger
    assert len(conn.test_ledger) == 1


def test_super_admin_uses_testnet_balance_when_test_credits_toggle_is_off(monkeypatch):
    quote = _quote_row()
    quote["network"] = "Ethereum Sepolia"
    quote["chain_id"] = 11155111
    conn = FakeConnection(quote, "25", test_balance="25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=False,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert result["test_only"] is True
    assert conn.balance == Decimal("25")
    assert conn.test_balance == Decimal("14.80000000")
    assert not conn.ledger
    assert len(conn.test_ledger) == 1


def test_test_credit_grants_still_require_test_credits_toggle(monkeypatch):
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=False,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    with pytest.raises(GasError, match="Test USD Gas credits are not enabled"):
        asyncio.run(GasService().grant_test_credit(123, "10"))


def test_non_admin_remains_locked_when_native_testnet_purchases_are_disabled(monkeypatch):
    quote = _quote_row()
    conn = FakeConnection(quote, "25", test_balance="25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=True,
        GAS_NATIVE_PURCHASES_ENABLED=False,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="locked"):
        asyncio.run(GasService().reserve_purchase(456, str(quote["id"])))

    assert conn.balance == Decimal("25")
    assert conn.test_balance == Decimal("25")
    assert not conn.ledger and not conn.test_ledger


def test_test_credit_mode_rejects_mainnet_quote_without_touching_either_balance(monkeypatch):
    quote = _quote_row()
    conn = FakeConnection(quote, "25")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=True,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        super_admin_ids={123},
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="testnet quote"):
        asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert conn.balance == Decimal("25")
    assert conn.test_balance == Decimal("0")
    assert not conn.ledger and not conn.test_ledger


def test_reserve_purchase_rejects_insufficient_balance_without_debit(monkeypatch):
    quote = _quote_row()
    conn = FakeConnection(quote, "5")
    monkeypatch.setattr(gas_module, "get_settings", lambda: SimpleNamespace(
        GAS_TEST_CREDITS_ENABLED=False,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=False,
        super_admin_ids=set(),
    ))
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="Insufficient"):
        asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert conn.balance == Decimal("5")
    assert not conn.ledger


def test_reserve_purchase_rejects_expired_quote(monkeypatch):
    quote = _quote_row(expires_in_seconds=-1)
    conn = FakeConnection(quote, "25")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="expired"):
        asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert conn.balance == Decimal("25")
    assert not conn.ledger


def test_reserve_purchase_rejects_quote_after_session_deadline(monkeypatch):
    from datetime import datetime, timedelta, timezone

    quote = _quote_row(expires_in_seconds=30)
    quote["session_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    conn = FakeConnection(quote, "25")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="expired"):
        asyncio.run(GasService().reserve_purchase(123, str(quote["id"])))

    assert conn.balance == Decimal("25")
    assert not conn.ledger


def test_explicit_testnet_mode_selects_existing_testnets(monkeypatch):
    from app import gas_networks

    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=True),
    )
    eth = gas_networks._network_config("ETH")
    bnb = gas_networks._network_config("BNB")
    assert eth["chain_id"] == 11155111
    assert eth["rpc_setting"] == "ETHEREUM_SEPOLIA_RPC_URL"
    assert bnb["chain_id"] == 97
    assert bnb["rpc_setting"] == "BNB_TESTNET_RPC_URL"


def test_native_purchase_enable_flag_does_not_override_selected_network_mode(monkeypatch):
    from app import gas_networks

    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(
            GAS_NATIVE_PURCHASES_ENABLED=True,
            GAS_NATIVE_PURCHASES_TESTNET_ONLY=False,
        ),
    )
    assert gas_networks._network_config("ETH")["chain_id"] == 1

    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(
            GAS_NATIVE_PURCHASES_ENABLED=False,
            GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        ),
    )
    assert gas_networks._network_config("ETH")["chain_id"] == 11155111


def test_complete_purchase_refunds_unused_network_fee(monkeypatch):
    quote = _quote_row(status="broadcast", total="10.40000000")
    quote["network_fee_usd"] = Decimal("0.20000000")
    quote["tx_hash"] = "0xabc"
    conn = FakeConnection(quote, "14.60000000")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(
        GasService().complete_purchase(123, str(quote["id"]), "0xabc", "0.00004")
    )

    assert result["status"] == "completed"
    assert result["actual_network_fee_usd"] == Decimal("0.10000000")
    assert result["actual_total_debit_usd"] == Decimal("10.30000000")
    assert conn.balance == Decimal("14.70000000")
    assert len(conn.ledger) == 1
    assert conn.ledger[0][1][1] == Decimal("0.10000000")
    assert conn.ledger[0][1][3] == f"gas-network-fee-adjustment:{quote['id']}"


def test_failed_broadcast_refunds_purchase_but_keeps_actual_network_fee(monkeypatch):
    quote = _quote_row(status="broadcast", total="10.40000000")
    quote["network_fee_usd"] = Decimal("0.20000000")
    quote["market_price_usd"] = Decimal("2500")
    quote["tx_hash"] = "0xfailed"
    conn = FakeConnection(quote, "14.60000000")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    balance = asyncio.run(
        GasService().refund_purchase(
            123, str(quote["id"]), "Transaction reverted",
            confirmed_failure=True, actual_network_fee_native="0.00004",
        )
    )

    assert balance == Decimal("24.90000000")
    assert conn.ledger[0][1][1] == Decimal("10.30000000")
    assert conn.ledger[0][1][3] == f"gas-refund:{quote['id']}"


def test_gas_network_error_carries_actual_fee_for_failed_receipts():
    from app.gas_networks import GasNetworkError

    error = GasNetworkError(
        "Transaction reverted",
        definitive_failure=True,
        actual_network_fee_native="0.0000123",
    )
    assert error.definitive_failure is True
    assert error.actual_network_fee_native == Decimal("0.0000123")


def test_saved_chain_id_overrides_later_admin_network_mode(monkeypatch):
    from app import gas_networks

    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=False),
    )
    assert gas_networks._network_config("ETH")["chain_id"] == 1
    assert gas_networks._network_config("ETH", 11155111)["chain_id"] == 11155111
    assert gas_networks._network_config("BNB", 97)["chain_id"] == 97


def test_sol_is_enabled_only_with_a_separate_solana_adapter():
    assert {"ETH", "BNB", "SOL", "TON", "POL", "AVAX", "CELO", "XDAI", "MNT", "S", "SEI"}.issubset(set(supported_native_assets()))
    assert SolanaNativeGasAdapter().validate_destination(
        "11111111111111111111111111111111"
    ) == "11111111111111111111111111111111"


def test_additional_evm_mainnets_resolve_only_by_their_chain_id(monkeypatch):
    from app.gas_networks import _network_config
    monkeypatch.setattr("app.gas_networks.get_settings", lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=True))
    assert _network_config("ETH", 8453)["network"] == "Base"
    assert _network_config("ETH", 42161)["network"] == "Arbitrum One"
    assert _network_config("ETH", 10)["network"] == "Optimism"
    assert _network_config("POL", 137)["network"] == "Polygon PoS"
    assert _network_config("AVAX", 43114)["network"] == "Avalanche C-Chain"
    assert _network_config("ETH", 84532) is None
    assert _network_config("BNB", 8453) is None


def test_sei_evm_mainnet_and_testnet_are_explicitly_chain_id_bound(monkeypatch):
    from app.gas_networks import _network_config

    monkeypatch.setattr(
        "app.gas_networks.get_settings",
        lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=True),
    )
    mainnet = _network_config("SEI", 1329)
    testnet = _network_config("SEI", 1328)
    assert mainnet["network"] == "Sei"
    assert mainnet["wallet_key_id"] == "sei:mainnet"
    assert mainnet["rpc_url"] == "https://evm-rpc.sei-apis.com"
    assert testnet["network"] == "Sei Testnet"
    assert testnet["wallet_key_id"] == "sei:testnet"
    assert testnet["rpc_url"] == "https://evm-rpc-testnet.sei-apis.com"
    assert _network_config("ETH", 1329) is None


def test_sei_mainnet_requires_multichain_mainnet_approval(monkeypatch):
    from app.gas_networks import GasNetworkError, _ensure_multichain_mainnet_enabled, _network_config

    network = _network_config("SEI", 1329)
    monkeypatch.setattr(
        "app.gas_networks.get_settings",
        lambda: SimpleNamespace(GAS_MULTICHAIN_MAINNET_ENABLED=False),
    )
    with pytest.raises(GasNetworkError, match="Mainnet transfers are locked"):
        _ensure_multichain_mainnet_enabled(network)


def test_additional_native_assets_have_explicit_price_sources():
    from app.gas_pricing import ASSETS
    for symbol in ("POL", "AVAX", "CELO", "XDAI", "MNT", "S", "SEI"):
        assert ASSETS[symbol]["coingecko_id"]
        assert ASSETS[symbol]["decimals"] == 18


def test_solana_rejects_evm_addresses_and_invalid_destinations():
    adapter = SolanaNativeGasAdapter()
    with pytest.raises(GasNetworkError):
        adapter.validate_destination("0x0000000000000000000000000000000000000001")
    with pytest.raises(GasNetworkError):
        adapter.validate_destination("not-a-solana-address")


def test_solana_wallet_key_validation_derives_public_address():
    from solders.keypair import Keypair
    adapter = SolanaNativeGasAdapter()
    keypair = Keypair()
    encoded = str(keypair)
    assert adapter.validate_private_key(encoded) == str(keypair.pubkey())


def test_solana_devnet_is_the_default_network(monkeypatch):
    from app import gas_networks
    monkeypatch.setattr(
        gas_networks, "get_settings",
        lambda: SimpleNamespace(
            GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
            SOLANA_DEVNET_RPC_URL="https://api.devnet.solana.com",
            SOLANA_MAINNET_RPC_URL="https://api.mainnet-beta.solana.com",
        ),
    )
    network = SolanaNativeGasAdapter()._network()
    assert network["network"] == "Solana Devnet"
    assert network["chain_id"] == 101
    assert network["rpc_url"] == "https://api.devnet.solana.com"


def test_native_adapter_dispatches_destination_validation_by_asset():
    sol_address = "11111111111111111111111111111111"
    assert native_gas_adapter.validate_native_destination("SOL", sol_address) == sol_address
    evm_address = "0x0000000000000000000000000000000000000001"
    assert native_gas_adapter.validate_native_destination("ETH", evm_address)



def test_solana_broadcast_encrypts_signed_transaction_with_shared_fernet(monkeypatch):
    from app import gas_networks

    adapter = SolanaNativeGasAdapter()
    persisted = []

    class FakeFernet:
        def encrypt(self, raw):
            assert raw == b"signed-solana-transaction"
            return b"encrypted-solana-transaction"

    class FakeKeypair:
        def pubkey(self):
            return "solana-hot-wallet"

    class FakeTransaction:
        signatures = ["solana-signature"]

        def __bytes__(self):
            return b"signed-solana-transaction"

    monkeypatch.setattr(gas_networks, "_fernet", lambda: FakeFernet())
    monkeypatch.setattr(adapter, "_keypair", lambda: FakeKeypair())
    monkeypatch.setattr(adapter, "validate_destination", lambda _destination: "solana-destination")

    async def fake_blockhash():
        return "recent-blockhash", 123

    async def fake_rpc(method, _params):
        if method == "getFeeForMessage":
            return {"value": 1}
        if method == "getBalance":
            return {"value": 2_000_000_000}
        if method == "sendTransaction":
            return "solana-signature"
        raise AssertionError(f"Unexpected Solana RPC method: {method}")

    async def fake_wait(_signature, estimate):
        return gas_networks.NativeTransferResult(
            tx_hash="solana-signature",
            explorer_url=estimate.explorer_url,
            gas_used=1,
            effective_gas_price=1,
            network_fee_native=Decimal("0.000000001"),
        )

    async def persist(signature, encrypted):
        persisted.append((signature, encrypted))

    monkeypatch.setattr(adapter, "_latest_blockhash", fake_blockhash)
    monkeypatch.setattr(adapter, "_build_transaction", lambda *_args: (b"message", FakeTransaction()))
    monkeypatch.setattr(adapter, "_rpc", fake_rpc)
    monkeypatch.setattr(adapter, "_wait_for_result", fake_wait)

    estimate = gas_networks.NativeTransferEstimate(
        asset="SOL",
        network="Solana Devnet",
        chain_id=101,
        explorer_url="https://explorer.solana.com",
        wallet_address="solana-hot-wallet",
        destination_address="solana-destination",
        gas_limit=1,
        max_fee_per_gas=100,
        network_fee_native=Decimal("0.000001"),
        network_fee_usd=Decimal("0.001"),
    )

    result = asyncio.run(
        adapter.broadcast_transfer(
            "SOL",
            "solana-destination",
            Decimal("1"),
            estimate,
            persist_before_broadcast=persist,
        )
    )

    assert result.tx_hash == "solana-signature"
    assert persisted == [("solana-signature", "encrypted-solana-transaction")]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.018109380000000000", "0.02"),
        ("1.23456789", "1.23"),
        ("0.00089123", "0.0009"),
        ("0.00008912", "0.00009"),
        ("0.000000001", "0.000000001"),
        ("0", "0.00"),
    ],
)
def test_format_native_amount_is_compact_and_preserves_tiny_nonzero_values(raw, expected):
    from app.gas import format_native_amount

    assert format_native_amount(raw) == expected



def test_begin_native_payment_keeps_quote_and_extends_checkout_window(monkeypatch):
    quote = _quote_row()
    conn = FakeConnection(quote, "0")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(GasService().begin_native_payment(123, str(quote["id"])))

    assert result["status"] == "payment_pending"
    assert conn.balance == Decimal("0")
    assert not conn.ledger


def test_verified_naira_payment_claims_quote_without_debiting_usd_gas(monkeypatch):
    quote = _quote_row(status="payment_pending")
    quote["payment_reference"] = "NOYRA-TEST"
    conn = FakeConnection(quote, "0")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    result = asyncio.run(
        GasService().reserve_paid_native_purchase(123, str(quote["id"]), "NOYRA-TEST")
    )

    assert result["status"] == "paid_reserved"
    assert conn.balance == Decimal("0")
    assert not conn.ledger and not conn.test_ledger


def test_naira_paid_native_order_cannot_be_refunded_as_usd_gas(monkeypatch):
    quote = _quote_row(status="broadcast")
    quote["payment_reference"] = "NOYRA-TEST"
    quote["tx_hash"] = "0xpaid"
    conn = FakeConnection(quote, "0")
    monkeypatch.setattr(gas_module, "pool", lambda: FakePool(conn))

    with pytest.raises(GasError, match="Paystack refund reconciliation"):
        asyncio.run(
            GasService().refund_purchase(
                123, str(quote["id"]), "confirmed chain failure",
                confirmed_failure=True,
            )
        )

    assert conn.balance == Decimal("0")
    assert not conn.ledger and not conn.test_ledger
