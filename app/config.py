from __future__ import annotations

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Core service
    BOT_TOKEN: str = ""
    # Controls one-time import of missing Railway settings into encrypted Neon config.
    NEON_CONFIG_MIGRATION_ENABLED: bool = True
    # Independent Oaaketh engagement-group bot. Its token is stored only in encrypted Neon runtime config.
    OAAKETH_BOT_TOKEN: str = ""
    OAAKETH_BOT_ENABLED: bool = False
    # Independent VIP submission bot; stored only in encrypted runtime config.
    OAAKETH_VIP_BOT_TOKEN: str = ""
    # Encrypted JSON configuration for Oaak.eth groups and forum topic IDs.
    OAAKETH_GROUPS_JSON: str = "[]"
    DATABASE_URL: str

    SUPER_ADMIN_IDS: str = ""

    # SMM provider APIs (Super Admin-only; keys stored encrypted in Neon)
    OWLET_API_KEY: str = ""
    OWLET_API_URL: str = "https://theowlet.com/api/v2"
    THE_OWLET_API_KEY: str = ""
    THE_OWLET_API_URL: str = "https://the-owlet.com/api/v2"
    RSS_API_KEY: str = ""
    RSS_API_URL: str = "https://reallysimplesocial.com/api/v2"
    # CoinGecko Demo/paid API key; managed through encrypted System / Bot Status.
    COINGECKO_API_KEY: str = ""

    # Personal Telegram account Raid Reader (set secrets in Railway only)
    TELEGRAM_API_ID: int = 0
    TELEGRAM_API_HASH: str = "0"
    TELEGRAM_SESSION: str = "0"  # Legacy single-account setting; retained for safe migration.
    RAID_READER_ENCRYPTION_KEY: str = ""
    PUBLIC_BASE_URL: str = ""

    # Paystack hosted Naira checkout; credentials are stored encrypted via Noyra settings.
    PAYSTACK_SECRET_KEY: str = ""
    PAYSTACK_WEBHOOK_SECRET: str = ""
    PAYSTACK_CUSTOMER_EMAIL: str = ""
    PAYSTACK_NGN_PER_USD: str = ""  # Credits/subscriptions Naira conversion rate
    GAS_NGN_PER_USD: str = "1600"  # USD Gas deposit and native Gas checkout rate
    PAYSTACK_ENABLED: bool = False

    # AI routing
    REPLY_GENERATOR_PROVIDER: str = "deepseek"
    REPLY_JUDGE_PROVIDER: str = "deepseek"

    QUALITY_JUDGE_ENABLED: bool = True
    MODEL_PRICING_JSON: str = "{}"

    MAX_GENERATION_ATTEMPTS: int = 4
    MAX_REPLY_WORDS: int = 10

    GENERATION_TEMPERATURE: float = 0.92
    JUDGE_TEMPERATURE: float = 0.15

    # DeepSeek
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_MODEL: str = "deepseek-v4-flash"
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    DEEPSEEK_THINKING_ENABLED: bool = False

    # OpenAI
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-5-mini"
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"

    # xAI / Grok
    XAI_API_KEY: str = ""
    XAI_MODEL: str = "grok-3-mini"
    XAI_BASE_URL: str = "https://api.x.ai/v1"

    # Anthropic
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-3-5-haiku-latest"
    ANTHROPIC_BASE_URL: str = "https://api.anthropic.com"

    # Gemini
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-2.5-flash"
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com"

    # X data providers; API keys are stored encrypted in Neon runtime config.
    SOCIALDATA_API_KEY: str = ""
    TWITTERAPIS_API_KEY: str = ""

    # Deterministic reply quality thresholds
    MAX_SEQUENCE_SIMILARITY: float = 0.78
    MAX_NGRAM_JACCARD: float = 0.48
    OPENING_WORD_COUNT: int = 3
    MAX_OPENING_REUSE: int = 2

    # On-chain credit payments. Secrets must only be set in Railway variables.
    PAYMENT_MODE_ENABLED: bool = False
    WALLET_ENCRYPTION_KEY: str = ""
    # Optional legacy Fernet key used only to recover wallets encrypted before key rotation.
    # Supplied directly by Railway and deliberately excluded from encrypted runtime config.
    WALLET_ENCRYPTION_KEY_PREVIOUS: str = ""
    GAS_WALLET_PRIVATE_KEY: str = ""
    GAS_SOLANA_WALLET_PRIVATE_KEY: str = ""
    GAS_TON_WALLET_MNEMONIC: str = ""
    # Per-network, per-environment EVM wallet credentials; encrypted in Neon runtime config.
    GAS_MULTICHAIN_WALLETS_JSON: str = "{}"
    GAS_NON_EVM_WALLETS_JSON: str = "{}"
    GAS_MULTICHAIN_MAINNET_ENABLED: bool = False
    # Hard safety lock: Mainnet transaction broadcasts stay disabled until explicitly approved.
    GAS_MAINNET_BROADCAST_ENABLED: bool = False
    # Independent TRON-only Mainnet release switch; does not unlock other chains.
    GAS_TRON_MAINNET_BROADCAST_ENABLED: bool = False
    # Independent zkSync Era-only Mainnet release switch; locked by default and
    # does not unlock any other chain.
    GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED: bool = False
    # Public inputs for the zkSync Mainnet toggle guard (no secrets). The guard
    # fails closed while any of them is unset.
    GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS: str = ""
    GAS_ZKSYNC_MIN_RESERVE_ETH: str = "0"
    GAS_ZKSYNC_REPRESENTATIVE_TRANSFER_ETH: str = "0.01"
    GAS_ZKSYNC_TESTNET_VALIDATION_TX: str = ""
    # Encrypted (AES-GCM, Neon) per-network/per-environment readiness locks for the
    # Coming Soon Gas networks. Empty means every network is LOCKED. Not a Railway variable.
    GAS_NETWORK_READINESS_JSON: str = "{}"
    TONCENTER_API_KEY: str = ""
    SOLANA_DEVNET_RPC_URL: str = "https://api.devnet.solana.com"
    SOLANA_MAINNET_RPC_URL: str = "https://api.mainnet-beta.solana.com"
    # User-facing Gas purchase/deposit callback switch. Keep False while the feature is closed.
    GAS_WORKER_ENABLED: bool = False
    # Independent background reconciliation switch; can be enabled for RAM testing without opening Gas UI.
    GAS_RECONCILIATION_WORKER_ENABLED: bool = False
    GAS_NATIVE_PURCHASES_ENABLED: bool = False
    GAS_NATIVE_PURCHASES_TESTNET_ONLY: bool = False
    GAS_TEST_CREDITS_ENABLED: bool = False
    ETHEREUM_SEPOLIA_RPC_URL: str = "https://ethereum-sepolia-rpc.publicnode.com"
    BNB_TESTNET_RPC_URL: str = "https://data-seed-prebsc-1-s1.binance.org:8545"
    TREASURY_ADDRESS: str = ""
    CREDITS_PER_USD: int = 1000
    CREDITS_PER_SUCCESSFUL_REPLY: int = 1
    BASE_RPC_URL: str = "https://mainnet.base.org"
    ARBITRUM_RPC_URL: str = "https://arb1.arbitrum.io/rpc"
    ETHEREUM_RPC_URL: str = "https://ethereum-rpc.publicnode.com"
    BNB_RPC_URL: str = "https://bsc-dataseed.binance.org"
    PAYMENT_CONFIRMATIONS: int = 12

    # Logging
    LOG_LEVEL: str = "INFO"

    @field_validator(
        "REPLY_GENERATOR_PROVIDER",
        "REPLY_JUDGE_PROVIDER",
        mode="before",
    )
    @classmethod
    def normalize_provider_name(
        cls,
        value,
    ):
        return str(
            value
            or ""
        ).strip().lower()

    @field_validator(
        "MAX_GENERATION_ATTEMPTS",
        mode="after",
    )
    @classmethod
    def validate_generation_attempts(
        cls,
        value: int,
    ) -> int:
        if value < 1:
            return 1

        if value > 10:
            return 10

        return value

    @field_validator(
        "MAX_REPLY_WORDS",
        mode="after",
    )
    @classmethod
    def validate_max_reply_words(
        cls,
        value: int,
    ) -> int:
        value = int(value)

        if value < 3:
            return 3

        if value > 30:
            return 30

        return value

    @field_validator(
        "GENERATION_TEMPERATURE",
        "JUDGE_TEMPERATURE",
        mode="after",
    )
    @classmethod
    def validate_temperature(
        cls,
        value: float,
    ) -> float:
        if value < 0:
            return 0.0

        if value > 2:
            return 2.0

        return value

    @field_validator(
        "MAX_SEQUENCE_SIMILARITY",
        "MAX_NGRAM_JACCARD",
        mode="after",
    )
    @classmethod
    def validate_similarity_threshold(
        cls,
        value: float,
    ) -> float:
        if value < 0:
            return 0.0

        if value > 1:
            return 1.0

        return value

    @field_validator(
        "OPENING_WORD_COUNT",
        "MAX_OPENING_REUSE",
        mode="after",
    )
    @classmethod
    def validate_positive_integer(
        cls,
        value: int,
    ) -> int:
        return max(
            1,
            int(value),
        )

    @property
    def super_admin_ids(
        self,
    ) -> set[int]:
        output: set[int] = set()

        for item in (
            self.SUPER_ADMIN_IDS
            or ""
        ).split(","):
            value = item.strip()

            if not value:
                continue

            try:
                output.add(
                    int(value)
                )
            except ValueError:
                continue


        return output


@lru_cache
def get_settings() -> Settings:
    return Settings()
