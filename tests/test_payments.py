import asyncio
import os
from decimal import Decimal
from types import SimpleNamespace

from cryptography.fernet import Fernet
from eth_account import Account

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

import pytest

from app.payments import DEFAULT_METHODS, PaymentError, PaymentService, credits_for_deposit, referral_commission_due
import app.payments as payments_module
from app.repository import launch_reward_for_position


def test_default_payment_methods_are_known_evm_stablecoins():
    expected_decimals = {
        "usdc_base": 6,
        "usdc_arbitrum": 6,
        "usdc_ethereum": 6,
        "usdt_ethereum": 6,
        "usdt_bnb": 18,
        "usdc_bnb": 18,
        "usdt_arbitrum": 6,
        "usdt_polygon": 6,
    }
    assert {method["code"] for method in DEFAULT_METHODS} == set(expected_decimals)
    assert all(method["token_symbol"] in {"USDC", "USDT"} for method in DEFAULT_METHODS)
    assert {method["code"]: method["token_decimals"] for method in DEFAULT_METHODS} == expected_decimals
    assert all(method["rpc_url"].startswith("https://") for method in DEFAULT_METHODS)
    arb_usdt0 = next(method for method in DEFAULT_METHODS if method["code"] == "usdt_arbitrum")
    assert arb_usdt0["token_address"].lower() == "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9"
    assert arb_usdt0["token_decimals"] == 6
    assert "USDT0" in arb_usdt0["display_name"]


def test_custom_volatile_tokens_are_rejected_before_database_access():
    service = PaymentService()
    with pytest.raises(PaymentError, match="USD-pegged stablecoins"):
        asyncio.run(service.add_custom_method(
            code="volatile",
            display_name="Volatile token",
            network_name="Base",
            chain_id=8453,
            rpc_url="https://mainnet.base.org",
            explorer_url="https://basescan.org",
            token_symbol="ABC",
            token_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            token_decimals=6,
        ))


def test_custom_method_rejects_invalid_decimals_before_database_access():
    service = PaymentService()
    with pytest.raises(PaymentError, match="decimals"):
        asyncio.run(service.add_custom_method(
            code="bad_decimals",
            display_name="USDC",
            network_name="Base",
            chain_id=8453,
            rpc_url="https://mainnet.base.org",
            explorer_url="https://basescan.org",
            token_symbol="USDC",
            token_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            token_decimals=99,
        ))


def test_overpayment_credits_are_based_on_actual_confirmed_deposit():
    assert credits_for_deposit(Decimal("1.00"), 1000) == 1000
    assert credits_for_deposit(Decimal("1.05"), 1000) == 1050
    assert credits_for_deposit(Decimal("1.10"), 1000) == 1100


def test_fractional_credit_remainders_are_rounded_down():
    assert credits_for_deposit(Decimal("0.0019"), 1000) == 1
    assert credits_for_deposit(Decimal("0.0009"), 1000) == 0


@pytest.mark.parametrize(
    ("position", "expected"),
    [
        (1, 100),
        (50, 100),
        (51, 100),
        (100, 100),
        (101, 100),
        (200, 100),
        (201, 100),
    ],
)
def test_signup_trial_reward_is_100_credits(position, expected):
    assert launch_reward_for_position(position) == expected


@pytest.mark.parametrize(
    ("purchased_before", "commission_before", "purchase_credits", "expected_commission"),
    [
        (0, 0, 1000, 50),
        (0, 0, 500, 25),
        (0, 0, 100, 5),
        (0, 0, 19, 0),
        (10, 0, 10, 1),
        (19, 0, 1, 1),
        (1000, 50, 500, 25),
        (1500, 75, 0, 0),
    ],
)
def test_referral_commission_accumulates_fractional_credits(
    purchased_before, commission_before, purchase_credits, expected_commission
):
    assert referral_commission_due(
        purchased_before, commission_before, purchase_credits
    ) == expected_commission



def _wallet_service(current_key: bytes, previous_key: bytes = b""):
    service = PaymentService.__new__(PaymentService)
    service.fernet = Fernet(current_key)
    service.settings = SimpleNamespace(
        WALLET_ENCRYPTION_KEY_PREVIOUS=previous_key.decode() if previous_key else ""
    )
    return service


def test_legacy_wallet_key_can_decrypt_only_with_matching_address():
    current_key = Fernet.generate_key()
    previous_key = Fernet.generate_key()
    account = Account.create()
    encrypted = Fernet(previous_key).encrypt(account.key.hex().encode()).decode()

    private_key, used_previous = _wallet_service(
        current_key, previous_key
    )._decrypt_deposit_wallet_key(encrypted, account.address)

    assert private_key == account.key.hex()
    assert used_previous is True


def test_legacy_wallet_key_recovery_refuses_wrong_key_without_changing_wallet():
    current_key = Fernet.generate_key()
    wrong_previous_key = Fernet.generate_key()
    original_key = Fernet.generate_key()
    account = __import__("eth_account").Account.create()
    encrypted = Fernet(original_key).encrypt(account.key.hex().encode()).decode()

    with pytest.raises(PaymentError, match="manual key recovery is required"):
        _wallet_service(
            current_key, wrong_previous_key
        )._decrypt_deposit_wallet_key(encrypted, account.address)


def test_current_wallet_key_is_used_without_legacy_rotation():
    current_key = Fernet.generate_key()
    previous_key = Fernet.generate_key()
    account = __import__("eth_account").Account.create()
    encrypted = Fernet(current_key).encrypt(account.key.hex().encode()).decode()

    private_key, used_previous = _wallet_service(
        current_key, previous_key
    )._decrypt_deposit_wallet_key(encrypted, account.address)

    assert private_key == account.key.hex()
    assert used_previous is False


def test_wallet_key_address_mismatch_is_rejected():
    current_key = Fernet.generate_key()
    account = __import__("eth_account").Account.create()
    encrypted = Fernet(current_key).encrypt(account.key.hex().encode()).decode()
    other_account = __import__("eth_account").Account.create()

    with pytest.raises(PaymentError, match="key/address mismatch"):
        _wallet_service(current_key)._decrypt_deposit_wallet_key(
            encrypted, other_account.address
        )


def test_previous_wallet_encryption_key_is_not_persisted_in_runtime_config():
    from app.secure_config import _EXCLUDED_KEYS

    assert "WALLET_ENCRYPTION_KEY_PREVIOUS" in _EXCLUDED_KEYS



def test_expired_checkout_releases_only_after_zero_balance_check(monkeypatch):
    import app.payments as payments_module

    zero_id = "zero-intent"
    funded_id = "funded-intent"
    unresolved_id = "rpc-intent"
    rows = [
        {"id": zero_id, "deposit_address": "0x0000000000000000000000000000000000000001", "chain_id": 56,
         "rpc_url": "https://rpc.example", "token_address": "0x0000000000000000000000000000000000000004", "network_name": "BNB"},
        {"id": funded_id, "deposit_address": "0x0000000000000000000000000000000000000002", "chain_id": 56,
         "rpc_url": "https://rpc.example", "token_address": "0x0000000000000000000000000000000000000004", "network_name": "BNB"},
        {"id": unresolved_id, "deposit_address": "0x0000000000000000000000000000000000000003", "chain_id": 56,
         "rpc_url": "https://rpc.example", "token_address": "0x0000000000000000000000000000000000000004", "network_name": "BNB"},
    ]

    class FakePool:
        def __init__(self):
            self.released = []

        async def fetch(self, *_args):
            return rows

        async def execute(self, _sql, intent_id):
            self.released.append(intent_id)
            return "UPDATE 1"

    class FakeEth:
        def __init__(self, balance):
            self.balance = balance

        def contract(self, **_kwargs):
            return SimpleNamespace(
                functions=SimpleNamespace(
                    balanceOf=lambda _address: SimpleNamespace(
                        call=lambda: self.balance
                    )
                )
            )

    fake_pool = FakePool()
    monkeypatch.setattr(payments_module, "pool", lambda: fake_pool)
    service = PaymentService.__new__(PaymentService)

    async def fake_web3(method):
        if method["id"] == unresolved_id:
            raise RuntimeError("RPC unavailable")
        balance = 0 if method["id"] == zero_id else 500
        return SimpleNamespace(eth=FakeEth(balance))

    service._web3_for_method = fake_web3
    result = asyncio.run(service.release_expired_empty_checkouts(123))

    assert result == {"released": 1, "funded": 1, "unresolved": 1}
    assert fake_pool.released == [zero_id]



def test_subscription_intent_is_created_with_subscription_purpose(monkeypatch):
    class FakePool:
        async def fetchrow(self, query, *args):
            return {
                "id": "standard_1m",
                "name": "Standard 1M",
                "price_usd": Decimal("3"),
                "duration_days": 30,
                "is_custom": False,
            }

    service = PaymentService.__new__(PaymentService)
    service.credits_per_usd = 1000
    captured = {}

    async def fake_create_intent(telegram_id, credits, method_id, **kwargs):
        captured.update({
            "telegram_id": telegram_id,
            "credits": credits,
            "method_id": method_id,
            **kwargs,
        })
        return {"id": "intent-1", "purpose": kwargs["purpose"], "plan_id": kwargs["plan_id"]}

    monkeypatch.setattr(payments_module, "pool", lambda: FakePool())
    monkeypatch.setattr(service, "create_intent", fake_create_intent)

    result = asyncio.run(service.create_subscription_intent(12345, "standard_1m", 7))

    assert captured["purpose"] == "subscription"
    assert captured["plan_id"] == "standard_1m"
    assert captured["credits"] == 3000
    assert result["purpose"] == "subscription"
    assert result["plan_id"] == "standard_1m"


def test_referral_commission_notification_retries_and_deduplicates(monkeypatch):
    class FakePool:
        def __init__(self):
            self.claimed = False
            self.sent = False
            self.last_error = None

        async def execute(self, sql, *args):
            if "SET claimed_at=NULL,last_error=$2" in sql:
                self.claimed = False
                self.last_error = args[1]
            elif "SET sent_at=NOW(),claimed_at=NULL,last_error=NULL" in sql:
                self.sent = True
                self.claimed = False
                self.last_error = None
            return "OK"

        async def fetch(self, _sql, *_args):
            return [] if self.sent else [{"reference": "referral-purchase:payment-123"}]

        async def fetchrow(self, sql, *_args):
            if "RETURNING referrer_telegram_id,commission,commission_percent" not in sql:
                return None
            if self.sent or self.claimed:
                return None
            self.claimed = True
            return {
                "referrer_telegram_id": 987654,
                "commission": 50,
                "commission_percent": 5,
            }

    class FakeBot:
        def __init__(self):
            self.messages = []
            self.fail_once = True

        async def send_message(self, telegram_id, message, **kwargs):
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("Telegram temporarily unavailable")
            self.messages.append((telegram_id, message, kwargs))

    fake_pool = FakePool()
    bot = FakeBot()
    service = PaymentService.__new__(PaymentService)
    monkeypatch.setattr(payments_module, "pool", lambda: fake_pool)

    first = asyncio.run(service.notify_unalerted_referral_commissions(bot))
    assert first == 0
    assert fake_pool.sent is False
    assert fake_pool.claimed is False
    assert "temporarily unavailable" in fake_pool.last_error

    second = asyncio.run(service.notify_unalerted_referral_commissions(bot))
    assert second == 1
    assert fake_pool.sent is True
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == 987654
    assert "+50 credits (5%)." in bot.messages[0][1]

    third = asyncio.run(service.notify_unalerted_referral_commissions(bot))
    assert third == 0
    assert len(bot.messages) == 1


def test_wallet_audit_checks_both_wallet_tables_and_matches_addresses(monkeypatch):
    current_key = Fernet.generate_key()
    legacy_account = Account.create()
    generated_account = Account.create()
    legacy_rows = [{
        "address": legacy_account.address,
        "encrypted_private_key": Fernet(current_key).encrypt(legacy_account.key.hex().encode()).decode(),
    }]
    generated_rows = [{
        "address": generated_account.address,
        "encrypted_private_key": Fernet(current_key).encrypt(generated_account.key.hex().encode()).decode(),
    }]

    class FakePool:
        async def fetch(self, query):
            if "user_payment_wallet_generations" in query:
                return generated_rows
            if "user_payment_wallets" in query:
                return legacy_rows
            raise AssertionError("Unexpected wallet audit query")

    service = PaymentService.__new__(PaymentService)
    service.fernet = Fernet(current_key)
    service.settings = SimpleNamespace(
        WALLET_ENCRYPTION_KEY=current_key.decode(),
        WALLET_ENCRYPTION_KEY_PREVIOUS="",
    )
    monkeypatch.setattr(payments_module, "pool", lambda: FakePool())

    result = asyncio.run(service.audit_wallet_encryption())

    assert result["legacy_wallets"]["current_key_verified"] == 1
    assert result["generated_wallets"]["current_key_verified"] == 1
    assert result["legacy_wallets"]["undecryptable"] == 0
    assert result["generated_wallets"]["address_mismatch"] == 0
    assert all("private_key" not in wallet for section in (result["legacy_wallets"], result["generated_wallets"])
               for wallet in section["wallets"])


def test_wallet_audit_flags_address_mismatch_without_changing_ciphertext(monkeypatch):
    current_key = Fernet.generate_key()
    account = Account.create()
    other = Account.create()
    encrypted = Fernet(current_key).encrypt(account.key.hex().encode()).decode()

    class FakePool:
        async def fetch(self, query):
            return [{"address": other.address, "encrypted_private_key": encrypted}]

    service = PaymentService.__new__(PaymentService)
    service.fernet = Fernet(current_key)
    service.settings = SimpleNamespace(
        WALLET_ENCRYPTION_KEY=current_key.decode(),
        WALLET_ENCRYPTION_KEY_PREVIOUS="",
    )
    monkeypatch.setattr(payments_module, "pool", lambda: FakePool())

    result = asyncio.run(service.audit_wallet_encryption())

    assert result["legacy_wallets"]["address_mismatch"] == 1
    assert result["legacy_wallets"]["current_key_verified"] == 0
    assert Fernet(current_key).decrypt(encrypted.encode()).decode() == account.key.hex()



def test_wallet_audit_reports_legacy_fallback_separately(monkeypatch):
    current_key = Fernet.generate_key()
    previous_key = Fernet.generate_key()
    account = Account.create()
    encrypted = Fernet(previous_key).encrypt(account.key.hex().encode()).decode()

    class FakePool:
        async def fetch(self, _query):
            return [{"address": account.address, "encrypted_private_key": encrypted}]

    service = PaymentService.__new__(PaymentService)
    service.fernet = Fernet(current_key)
    service.settings = SimpleNamespace(
        WALLET_ENCRYPTION_KEY=current_key.decode(),
        WALLET_ENCRYPTION_KEY_PREVIOUS=previous_key.decode(),
    )
    monkeypatch.setattr(payments_module, "pool", lambda: FakePool())

    result = asyncio.run(service.audit_wallet_encryption())

    assert result["legacy_wallets"]["previous_key_only"] == 1
    assert result["legacy_wallets"]["current_key_verified"] == 0
    assert result["legacy_wallets"]["wallets"][0]["key_source"] == "previous"


def test_wallet_rotation_entrypoint_is_removed():
    assert not hasattr(PaymentService, "rotate_wallet_encryption_key_once")


def test_sweep_audit_checks_receipt_and_matching_transfer_amount(monkeypatch):
    from decimal import Decimal

    treasury = "0x00000000000000000000000000000000000000A1"
    deposit = "0x00000000000000000000000000000000000000A2"
    token = "0x00000000000000000000000000000000000000A3"
    rows = [
        {
            "payment_id": 1, "payment_status": "swept", "amount": Decimal("1"),
            "sweep_tx_hash": "0x" + "1" * 64, "deposit_address": deposit,
            "chain_id": 56, "rpc_url": "https://rpc.example", "network_name": "BNB",
            "token_address": token, "token_symbol": "USDT", "token_decimals": 6,
        },
        {
            "payment_id": 2, "payment_status": "swept", "amount": Decimal("1"),
            "sweep_tx_hash": "0x" + "2" * 64, "deposit_address": deposit,
            "chain_id": 56, "rpc_url": "https://rpc.example", "network_name": "BNB",
            "token_address": token, "token_symbol": "USDT", "token_decimals": 6,
        },
        {
            "payment_id": 3, "payment_status": "sweep_pending", "amount": Decimal("1"),
            "sweep_tx_hash": None, "deposit_address": deposit,
            "chain_id": 56, "rpc_url": "https://rpc.example", "network_name": "BNB",
            "token_address": token, "token_symbol": "USDT", "token_decimals": 6,
        },
    ]

    class FakePool:
        async def fetch(self, _query):
            return rows

    class FakeTransferEvent:
        def process_receipt(self, receipt, errors):
            value = 1_000_000 if receipt["tx"] == rows[0]["sweep_tx_hash"] else 500_000
            return [{
                "address": token,
                "args": {"from": deposit, "to": treasury, "value": value},
            }]

    class FakeContract:
        events = SimpleNamespace(Transfer=lambda: FakeTransferEvent())

    class FakeEth:
        def get_transaction_receipt(self, tx_hash):
            return {"status": 1, "tx": tx_hash}

        def contract(self, **_kwargs):
            return FakeContract()

    fake_web3 = SimpleNamespace(eth=FakeEth())
    service = PaymentService.__new__(PaymentService)

    async def fake_web3_for_method(_method):
        return fake_web3

    monkeypatch.setattr(service, "_web3_for_method", fake_web3_for_method)
    monkeypatch.setattr(payments_module, "pool", lambda: FakePool())
    monkeypatch.setattr(
        payments_module, "get_settings",
        lambda: SimpleNamespace(TREASURY_ADDRESS=treasury),
    )

    result = asyncio.run(service.audit_sweep_receipts())

    assert result["total"] == 3
    assert result["verified"] == 1
    assert result["missing_matching_transfer"] == 1
    assert result["missing_sweep_hash"] == 1


def test_verified_credit_wallet_upsert_explicitly_casts_bigint_parameters():
    import inspect

    source = inspect.getsource(PaymentService._credit_verified_payment)
    assert "VALUES($1,$2::BIGINT,$2::BIGINT,CASE WHEN $3 THEN 0::BIGINT ELSE $2::BIGINT END)" in source
