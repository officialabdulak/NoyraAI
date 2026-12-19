from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from typing import Any, Awaitable, Callable

from eth_account import Account
from eth_account.signers.local import LocalAccount
from cryptography.fernet import Fernet, InvalidToken
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from web3.exceptions import TransactionNotFound
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction
import httpx

from .config import get_settings


logger = logging.getLogger(__name__)

WEI_PER_NATIVE = Decimal(10) ** 18


class GasNetworkError(RuntimeError):
    """A chain operation failed; definitive_failure controls safe refunds."""

    def __init__(
        self,
        message: str,
        *,
        definitive_failure: bool = False,
        actual_network_fee_native: Decimal | int | str = "0",
        manual_review: bool = False,
    ):
        super().__init__(message)
        self.definitive_failure = bool(definitive_failure)
        self.actual_network_fee_native = Decimal(str(actual_network_fee_native))
        self.manual_review = bool(manual_review)


@dataclass(frozen=True)
class NativeTransferEstimate:
    asset: str
    network: str
    chain_id: int
    explorer_url: str
    wallet_address: str
    destination_address: str
    gas_limit: int
    max_fee_per_gas: int
    network_fee_native: Decimal
    network_fee_usd: Decimal


@dataclass(frozen=True)
class NativeTransferResult:
    tx_hash: str
    explorer_url: str
    gas_used: int
    effective_gas_price: int
    network_fee_native: Decimal


_NETWORKS: dict[str, dict[str, Any]] = {
    "ETH": {
        "network": "Ethereum",
        "chain_id": 1,
        "rpc_setting": "ETHEREUM_RPC_URL",
        "explorer": "https://etherscan.io",
        "poa": False,
    },
    "BNB": {
        "network": "BNB Smart Chain",
        "chain_id": 56,
        "rpc_setting": "BNB_RPC_URL",
        "explorer": "https://bscscan.com",
        "poa": True,
    },
}


# Additional EVM mainnets are selected by their persisted chain ID, never by
# token symbol alone. Public RPCs are defaults; each endpoint is chain-ID checked.
_EXTRA_EVM_NETWORKS: dict[int, dict[str, Any]] = {
    8453: {"network": "Base", "asset": "ETH", "rpc_url": "https://base-rpc.publicnode.com", "rpc_fallback_urls": ["https://public.1rpc.io/base"], "explorer": "https://basescan.org", "poa": False},
    42161: {"network": "Arbitrum One", "asset": "ETH", "rpc_url": "https://arb1.arbitrum.io/rpc", "rpc_fallback_urls": ["https://public.1rpc.io/arb", "https://arbitrum.drpc.org", "https://arbitrum-one-rpc.publicnode.com"], "explorer": "https://arbiscan.io", "poa": False},
    10: {"network": "Optimism", "asset": "ETH", "rpc_url": "https://optimism-rpc.publicnode.com", "rpc_fallback_urls": ["https://public.1rpc.io/op"], "explorer": "https://optimistic.etherscan.io", "poa": False},
    137: {"network": "Polygon PoS", "asset": "POL", "rpc_url": "https://polygon-bor-rpc.publicnode.com", "rpc_fallback_urls": ["https://public.1rpc.io/matic", "https://polygon.drpc.org"], "explorer": "https://polygonscan.com", "poa": True},
    43114: {"network": "Avalanche C-Chain", "asset": "AVAX", "rpc_url": "https://avalanche-c-chain-rpc.publicnode.com", "rpc_fallback_urls": ["https://public.1rpc.io/avax/c", "https://api.avax.network/ext/bc/C/rpc"], "explorer": "https://snowtrace.io", "poa": False},
    42220: {"network": "Celo", "asset": "CELO", "rpc_url": "https://forno.celo.org", "rpc_fallback_urls": ["https://public.1rpc.io/celo", "https://celo.drpc.org"], "explorer": "https://celoscan.io", "poa": False},
    100: {"network": "Gnosis", "asset": "XDAI", "rpc_url": "https://rpc.gnosischain.com", "rpc_fallback_urls": ["https://public.1rpc.io/gnosis", "https://gnosis-rpc.publicnode.com"], "explorer": "https://gnosisscan.io", "poa": True},
    5000: {"network": "Mantle", "asset": "MNT", "rpc_url": "https://rpc.mantle.xyz", "rpc_fallback_urls": ["https://public.1rpc.io/mantle"], "explorer": "https://mantlescan.xyz", "poa": False},
    59144: {"network": "Linea", "asset": "ETH", "rpc_url": "https://rpc.linea.build", "rpc_fallback_urls": ["https://public.1rpc.io/linea"], "explorer": "https://lineascan.build", "poa": False},
    534352: {"network": "Scroll", "asset": "ETH", "rpc_url": "https://rpc.scroll.io", "rpc_fallback_urls": ["https://public.1rpc.io/scroll"], "explorer": "https://scrollscan.com", "poa": False},
    34443: {"network": "Mode", "asset": "ETH", "rpc_url": "https://mainnet.mode.network", "rpc_fallback_urls": ["https://public.1rpc.io/mode"], "explorer": "https://modescan.io", "poa": False},
    81457: {"network": "Blast", "asset": "ETH", "rpc_url": "https://rpc.blast.io", "rpc_fallback_urls": ["https://blast-rpc.publicnode.com", "https://blast.drpc.org"], "explorer": "https://blastscan.io", "poa": False},
    146: {"network": "Sonic", "asset": "S", "rpc_url": "https://rpc.soniclabs.com", "rpc_fallback_urls": ["https://public.1rpc.io/sonic"], "explorer": "https://sonicscan.org", "poa": False},
    324: {"network": "zkSync Era", "asset": "ETH", "rpc_url": "https://mainnet.era.zksync.io", "rpc_fallback_urls": ["https://public.1rpc.io/zksync2-era"], "explorer": "https://explorer.zksync.io", "poa": False, "wallet_key_id": "zksync:mainnet", "fee_model": "zksync", "readiness_managed": True},
    204: {"network": "opBNB", "asset": "BNB", "rpc_url": "https://opbnb-mainnet-rpc.bnbchain.org", "rpc_fallback_urls": ["https://public.1rpc.io/opbnb", "https://opbnb-rpc.publicnode.com"], "explorer": "https://opbnbscan.com", "poa": False, "wallet_key_id": "opbnb:mainnet"},
    25: {"network": "Cronos", "asset": "CRO", "rpc_url": "https://evm.cronos.org", "rpc_fallback_urls": ["https://cronos-evm-rpc.publicnode.com", "https://cronos.drpc.org"], "explorer": "https://explorer.cronos.com", "poa": False, "wallet_key_id": "cronos:mainnet"},
    80094: {"network": "Berachain", "asset": "BERA", "rpc_url": "https://rpc.berachain.com", "rpc_fallback_urls": ["https://berachain.drpc.org"], "explorer": "https://berascan.com", "poa": False, "wallet_key_id": "berachain:mainnet"},
    143: {"network": "Monad", "asset": "MON", "rpc_url": "https://rpc.monad.xyz", "rpc_fallback_urls": ["https://rpc1.monad.xyz"], "explorer": "https://monadscan.com", "poa": False, "wallet_key_id": "monad:mainnet"},
    999: {"network": "HyperEVM", "asset": "HYPE", "rpc_url": "https://rpc.hyperliquid.xyz/evm", "rpc_fallback_urls": [], "explorer": "https://hyperevmscan.io", "poa": False, "wallet_key_id": "hyperevm:mainnet"},
    1329: {"network": "Sei", "asset": "SEI", "rpc_url": "https://evm-rpc.sei-apis.com", "rpc_fallback_urls": [], "explorer": "https://seiscan.io", "poa": False, "wallet_key_id": "sei:mainnet"},
}

_EVM_TESTNET_NETWORKS: dict[int, dict[str, Any]] = {
    5611: {"network": "opBNB Testnet", "asset": "BNB", "rpc_url": "https://opbnb-testnet-rpc.bnbchain.org", "rpc_fallback_urls": ["https://opbnb-testnet.publicnode.com"], "explorer": "https://testnet.opbnbscan.com", "poa": False, "wallet_key_id": "opbnb:testnet"},
    338: {"network": "Cronos Testnet", "asset": "CRO", "rpc_url": "https://evm-t3.cronos.com", "rpc_fallback_urls": [], "explorer": "https://explorer.cronos.org/testnet", "poa": False, "wallet_key_id": "cronos:testnet"},
    80069: {"network": "Berachain Bepolia", "asset": "BERA", "rpc_url": "https://bepolia.rpc.berachain.com", "rpc_fallback_urls": ["https://berachain-bepolia.drpc.org"], "explorer": "https://testnet.berascan.com", "poa": False, "wallet_key_id": "berachain:testnet"},
    10143: {"network": "Monad Testnet", "asset": "MON", "rpc_url": "https://testnet-rpc.monad.xyz", "rpc_fallback_urls": [], "explorer": "https://testnet.monadvision.com", "poa": False, "wallet_key_id": "monad:testnet"},
    998: {"network": "HyperEVM Testnet", "asset": "HYPE", "rpc_url": "https://rpc.hyperliquid-testnet.xyz/evm", "rpc_fallback_urls": ["https://rpcs.chain.link/hyperevm/testnet"], "explorer": "https://explore-testnet.hyperpc.app", "poa": False, "wallet_key_id": "hyperevm:testnet"},
    # Official ZKsync Era testnet (docs.zksync.io/zksync-network/zksync-era/network-details):
    # chain ID 312. The legacy Sepolia ID 300 is not served by these endpoints.
    312: {"network": "zkSync Era Testnet", "asset": "ETH", "rpc_url": "https://sepolia.era.zksync.dev", "rpc_fallback_urls": ["https://rpc.zksync-era-testnet.zksync.dev"], "explorer": "https://block-explorer.zksync-era-testnet.zksync.dev", "poa": False, "wallet_key_id": "zksync:testnet", "fee_model": "zksync", "readiness_managed": True},
    1328: {"network": "Sei Testnet", "asset": "SEI", "rpc_url": "https://evm-rpc-testnet.sei-apis.com", "rpc_fallback_urls": [], "explorer": "https://testnet.seiscan.io", "poa": False, "wallet_key_id": "sei:testnet"},
}


def supported_evm_assets() -> tuple[str, ...]:
    return tuple(dict.fromkeys((*_NETWORKS.keys(), *(item["asset"] for item in _EXTRA_EVM_NETWORKS.values()))))


def _network_config(asset: str, chain_id: int | None = None) -> dict[str, Any] | None:
    symbol = str(asset or "").strip().upper()
    settings = get_settings()
    if chain_id is not None:
        selected_chain_id = int(chain_id)
        testnet_extra = _EVM_TESTNET_NETWORKS.get(selected_chain_id)
        if testnet_extra:
            if str(testnet_extra["asset"]).upper() != symbol:
                return None
            return {**testnet_extra, "chain_id": selected_chain_id}
        extra = _EXTRA_EVM_NETWORKS.get(selected_chain_id)
        if extra:
            if str(extra["asset"]).upper() != symbol:
                return None
            # The registry key is the authoritative chain ID. Include it in
            # the resolved config so RPC validation and signed transactions
            # work for every additional EVM network.
            return {**extra, "chain_id": selected_chain_id}
        base = _NETWORKS.get(symbol)
        if not base:
            return None
        testnet = {
            "ETH": {**base, "network": "Ethereum Sepolia", "chain_id": 11155111,
                    "rpc_setting": "ETHEREUM_SEPOLIA_RPC_URL", "explorer": "https://sepolia.etherscan.io"},
            "BNB": {**base, "network": "BNB Smart Chain Testnet", "chain_id": 97,
                    "rpc_setting": "BNB_TESTNET_RPC_URL", "explorer": "https://testnet.bscscan.com"},
        }.get(symbol)
        if selected_chain_id == int(base["chain_id"]):
            return dict(base)
        if testnet and selected_chain_id == int(testnet["chain_id"]):
            return dict(testnet)
        return None
    base = _NETWORKS.get(symbol)
    if not base:
        return None
    testnet = {
        "ETH": {**base, "network": "Ethereum Sepolia", "chain_id": 11155111,
                "rpc_setting": "ETHEREUM_SEPOLIA_RPC_URL", "explorer": "https://sepolia.etherscan.io"},
        "BNB": {**base, "network": "BNB Smart Chain Testnet", "chain_id": 97,
                "rpc_setting": "BNB_TESTNET_RPC_URL", "explorer": "https://testnet.bscscan.com"},
    }.get(symbol)
    if settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY:
        return dict(testnet) if testnet else None
    return dict(base)




async def _readiness_stage(asset: str, chain_id: int | None, stage: str) -> None:
    """Readiness gate for the Coming Soon networks; a no-op for every live network."""
    from . import gas_readiness

    try:
        await gas_readiness.guard_chain_stage(asset, chain_id, stage)
    except gas_readiness.ReadinessError as exc:
        raise GasNetworkError(str(exc)) from None


async def _readiness_reserve(asset: str, chain_id: int | None, balance_wei: int, amount_wei: int, fee_wei: int) -> None:
    from . import gas_readiness

    try:
        await gas_readiness.enforce_reserve(
            asset, chain_id, balance=Decimal(balance_wei) / WEI_PER_NATIVE,
            amount=Decimal(amount_wei) / WEI_PER_NATIVE, fee=Decimal(fee_wei) / WEI_PER_NATIVE,
        )
    except gas_readiness.ReadinessError as exc:
        raise GasNetworkError(str(exc)) from None


def _ensure_mainnet_broadcast_unlocked(*, is_testnet: bool, network: dict[str, Any] | None = None) -> None:
    if bool((network or {}).get("readiness_managed")):
        # zkSync is governed by the encrypted per-network readiness state.
        # The adapter-level guard immediately following this check controls
        # quote/sign/broadcast stages; do not require a second legacy toggle.
        return
    lock_setting = str((network or {}).get("mainnet_lock_setting") or "")
    if lock_setting:
        # Networks with their own Super Admin lock are independent of the
        # global flag; the per-network flag defaults to False (locked).
        if not is_testnet and not bool(getattr(get_settings(), lock_setting, False)):
            raise GasNetworkError(
                f"{network['network']} Mainnet broadcasts are locked. No real transaction was sent."
            )
        return
    if not is_testnet and not bool(get_settings().GAS_MAINNET_BROADCAST_ENABLED):
        raise GasNetworkError(
            "Mainnet broadcasts are locked during Mainnet Testing Mode. "
            "No real transaction was sent."
        )


def _ensure_multichain_mainnet_enabled(network: dict[str, Any]) -> None:
    if bool(network.get("readiness_managed")):
        # Readiness stage guards own zkSync quote and transaction access.
        # This also lets already-broadcast transactions reconcile after relock.
        return
    wallet_key_id = str(network.get("wallet_key_id") or "")
    lock_setting = str(network.get("mainnet_lock_setting") or "")
    if lock_setting:
        # Per-network lock is enforced at estimate time as well as broadcast time.
        if wallet_key_id.endswith(":mainnet") and not bool(getattr(get_settings(), lock_setting, False)):
            raise GasNetworkError(f"{network['network']} Mainnet transfers are locked pending testnet verification and explicit approval.")
        return
    if wallet_key_id.endswith(":mainnet") and not bool(get_settings().GAS_MULTICHAIN_MAINNET_ENABLED):
        raise GasNetworkError("New multichain Mainnet transfers are locked pending testnet verification and explicit approval.")


def validate_native_destination(asset: str, destination: str) -> str:
    symbol = str(asset or "").strip().upper()
    if symbol not in supported_evm_assets():
        raise GasNetworkError("Native purchases are not yet available for this asset.")
    if not Web3.is_address(str(destination or "").strip()):
        raise GasNetworkError(f"Enter a valid {symbol} destination address.")
    return Web3.to_checksum_address(str(destination).strip())


def _hot_account(network: dict[str, Any] | None = None) -> LocalAccount:
    settings = get_settings()
    key_id = str((network or {}).get("wallet_key_id") or "")
    private_key = ""
    if key_id:
        try:
            wallet_map = json.loads(str(settings.GAS_MULTICHAIN_WALLETS_JSON or "{}"))
        except (TypeError, ValueError):
            raise GasNetworkError("The encrypted multichain wallet settings are invalid.") from None
        if not isinstance(wallet_map, dict):
            raise GasNetworkError("The encrypted multichain wallet settings are invalid.")
        private_key = str(wallet_map.get(key_id) or "").strip()
    else:
        # Preserve existing Ethereum/BNB wallet compatibility during migration.
        private_key = str(settings.GAS_WALLET_PRIVATE_KEY or "").strip()
    if not private_key or private_key == "0":
        label = key_id.replace(":", " ") if key_id else "EVM"
        raise GasNetworkError(f"The {label} Gas hot wallet is not configured.")
    try:
        return Account.from_key(private_key)
    except Exception as exc:
        raise GasNetworkError("The configured EVM Gas hot wallet key is invalid.") from exc


def _fernet() -> Fernet:
    key = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
    if not key:
        raise GasNetworkError("The wallet encryption key is not configured.")
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise GasNetworkError("The wallet encryption key is invalid.") from exc


# ZKsync Era fee semantics. docs.zksync.io/zksync-protocol/api/zks-rpc marks
# zks_estimateFee as deprecated, so it is not used. The standard eth_estimateGas
# and eth_gasPrice methods are supported on Era; eth_estimateGas already includes
# the pubdata (L1 data availability) cost, and Ethereum-type (legacy) transactions
# are charged at the block's gas_per_pubdata, so no gas_per_pubdata_limit field is
# needed. Noyra signs a legacy (type 0, EIP-155) transaction with an explicit
# gasPrice ceiling, which Era accepts for EOAs.
ZKSYNC_MIN_GAS = 21_000
ZKSYNC_MAX_SANE_GAS = 20_000_000
ZKSYNC_QUOTE_BUFFER = Decimal("1.20")


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise GasNetworkError(f"zkSync fee estimate returned an invalid {field}.")
    try:
        result = int(value, 16) if isinstance(value, str) and value.lower().startswith("0x") else int(value)
    except (TypeError, ValueError):
        raise GasNetworkError(f"zkSync fee estimate returned an invalid {field}.") from None
    if result <= 0:
        raise GasNetworkError(f"zkSync fee estimate returned an invalid {field}.")
    return result


async def _zksync_fee_quote(w3: Web3, sender: str, target: str, amount_wei: int, chain_id: int) -> dict[str, int]:
    """Return raw live gas and gas price for a transfer using supported Era RPC methods."""
    call = {"from": sender, "to": target, "value": amount_wei, "chainId": int(chain_id)}
    try:
        raw_gas = await asyncio.to_thread(w3.eth.estimate_gas, call)
        raw_price = await asyncio.to_thread(lambda: w3.eth.gas_price)
    except GasNetworkError:
        raise
    except Exception as exc:
        raise GasNetworkError(f"zkSync fee estimation failed. {type(exc).__name__}: {exc}"[:300]) from exc
    gas = _positive_int(raw_gas, "gas estimate")
    price = _positive_int(raw_price, "gas price")
    if gas < ZKSYNC_MIN_GAS or gas > ZKSYNC_MAX_SANE_GAS:
        raise GasNetworkError("zkSync fee estimation returned unusable values.")
    return {"gas": gas, "gas_price": price}


def _zksync_quote_limits(fee: dict[str, int]) -> tuple[int, int]:
    gas_limit = int(Decimal(fee["gas"]) * ZKSYNC_QUOTE_BUFFER)
    max_fee = max(1, int(Decimal(fee["gas_price"]) * ZKSYNC_QUOTE_BUFFER))
    return max(ZKSYNC_MIN_GAS, gas_limit), max_fee


def _validate_zksync_receipt(receipt: Any, expected_hash: str, estimate: "NativeTransferEstimate") -> None:
    """Reject a receipt that is for another transaction or priced above the quote ceiling."""
    try:
        receipt_hash = Web3.to_hex(receipt.get("transactionHash")).lower()
        effective_price = int(receipt.get("effectiveGasPrice", 0))
        gas_used = int(receipt.get("gasUsed", 0))
    except Exception:
        raise GasNetworkError("The zkSync receipt is malformed; manual reconciliation is required.", manual_review=True) from None
    if receipt_hash != str(expected_hash).lower():
        raise GasNetworkError("The zkSync receipt is for a different transaction.", manual_review=True)
    if effective_price <= 0 or effective_price > int(estimate.max_fee_per_gas) or gas_used > int(estimate.gas_limit):
        raise GasNetworkError(
            "The zkSync receipt fee exceeds the quote-bound ceiling; manual reconciliation is required.",
            manual_review=True,
        )


class EvmNativeGasAdapter:
    """Native ETH/BNB transfer adapter with quote-bound fees and receipt checks."""

    async def _web3(
        self, asset: str, chain_id: int | None = None, *, readiness_check: bool = False
    ) -> tuple[Web3, dict[str, Any]]:
        symbol = str(asset or "").strip().upper()
        network = _network_config(symbol, chain_id)
        if not network:
            raise GasNetworkError("This EVM network is not enabled in Noyra's verified network registry.")

        if not readiness_check:
            # Read-only readiness probes (Super Admin toggle) must work while locked.
            _ensure_multichain_mainnet_enabled(network)

        configured_url = str(
            network.get("rpc_url")
            or getattr(get_settings(), network.get("rpc_setting", ""), "")
            or ""
        ).strip()
        rpc_urls = list(dict.fromkeys(
            url for url in [configured_url, *network.get("rpc_fallback_urls", [])]
            if isinstance(url, str) and url.startswith("https://")
        ))
        if not rpc_urls:
            raise GasNetworkError(f"The {network['network']} RPC endpoint is not configured securely.")

        failures: list[str] = []
        for rpc_url in rpc_urls:
            try:
                w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 20}))
                if network["poa"]:
                    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
                connected = await asyncio.to_thread(w3.is_connected)
                if not connected:
                    raise RuntimeError("endpoint is unreachable")
                actual_chain_id = int(await asyncio.to_thread(lambda: w3.eth.chain_id))
                if actual_chain_id != int(network["chain_id"]):
                    raise RuntimeError(
                        f"wrong chain ID {actual_chain_id}; expected {network['chain_id']}"
                    )
                # Probe a normal read method as well as eth_chainId. Some public
                # RPCs accept the handshake but reject transaction/receipt reads.
                await asyncio.to_thread(lambda: w3.eth.get_block("latest"))
                return w3, network
            except Exception as exc:
                failures.append(f"{rpc_url}: {type(exc).__name__}: {exc}")
                logger.warning(
                    "[GAS] %s RPC endpoint failed validation; trying the next endpoint (%s)",
                    network["network"], rpc_url,
                )

        detail = "; ".join(failures[-3:])
        raise GasNetworkError(
            f"Could not connect to a working {network['network']} RPC endpoint. {detail}"
        )

    async def estimate_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
        *,
        chain_id: int | None = None,
    ) -> NativeTransferEstimate:
        symbol = str(asset or "").strip().upper()
        target = validate_native_destination(symbol, destination)
        amount = Decimal(str(native_amount))
        market_price = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not market_price.is_finite() or market_price <= 0:
            raise GasNetworkError("The native transfer amount or market price is invalid.")
        await _readiness_stage(symbol, chain_id, "quote")
        w3, network = await self._web3(symbol, chain_id)
        account = _hot_account(network)
        amount_wei = int(amount * WEI_PER_NATIVE)
        if network.get("fee_model") == "zksync":
            fee = await _zksync_fee_quote(w3, account.address, target, amount_wei, int(network["chain_id"]))
            gas_limit, max_fee_per_gas = _zksync_quote_limits(fee)
        else:
            gas_price = int(await asyncio.to_thread(lambda: w3.eth.gas_price))
            # Reserve a 20% price buffer at quote time and use this exact ceiling
            # when signing, so the eventual network fee cannot exceed the quote.
            max_fee_per_gas = max(1, int(Decimal(gas_price) * Decimal("1.20")))
            draft = {
                "from": account.address,
                "to": target,
                "value": amount_wei,
                "chainId": int(network["chain_id"]),
                "gasPrice": max_fee_per_gas,
            }
            estimate = int(await asyncio.to_thread(w3.eth.estimate_gas, draft))
            gas_limit = max(21000, int(Decimal(estimate) * Decimal("1.20")))
        fee_wei = gas_limit * max_fee_per_gas
        fee_native = Decimal(fee_wei) / WEI_PER_NATIVE
        fee_usd = (fee_native * market_price).quantize(
            Decimal("0.00000001"), rounding=ROUND_CEILING
        )
        wallet_balance = int(await asyncio.to_thread(w3.eth.get_balance, account.address))
        if wallet_balance < amount_wei + fee_wei:
            raise GasNetworkError("The EVM Gas hot wallet does not have enough funds for this transfer and network fee.")
        await _readiness_reserve(symbol, network["chain_id"], wallet_balance, amount_wei, fee_wei)
        return NativeTransferEstimate(
            asset=symbol,
            network=str(network["network"]),
            chain_id=int(network["chain_id"]),
            explorer_url=str(network["explorer"]),
            wallet_address=account.address,
            destination_address=target,
            gas_limit=gas_limit,
            max_fee_per_gas=max_fee_per_gas,
            network_fee_native=fee_native,
            network_fee_usd=fee_usd,
        )

    async def broadcast_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate,
        *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        symbol = str(asset or "").strip().upper()
        target = validate_native_destination(symbol, destination)
        if symbol != estimate.asset or target != estimate.destination_address:
            raise GasNetworkError("The saved Gas quote does not match the requested transfer.")
        selected_network = _network_config(symbol, estimate.chain_id)
        if selected_network is not None:
            chain_id = int(selected_network["chain_id"])
            is_testnet = chain_id in {97, 11155111} or chain_id in _EVM_TESTNET_NETWORKS
            _ensure_mainnet_broadcast_unlocked(is_testnet=is_testnet, network=selected_network)
        await _readiness_stage(symbol, estimate.chain_id, "broadcast")
        w3, network = await self._web3(symbol, estimate.chain_id)
        if int(network["chain_id"]) != int(estimate.chain_id):
            raise GasNetworkError("The saved Gas quote is for a different network.")
        account = _hot_account(network)
        if account.address.lower() != str(estimate.wallet_address).lower():
            raise GasNetworkError("The EVM hot wallet changed after this quote was created.")
        amount_wei = int(Decimal(str(native_amount)) * WEI_PER_NATIVE)
        if network.get("fee_model") == "zksync":
            # Re-price before signing: the live pubdata-inclusive fee must still
            # fit inside the quote-bound ceiling, and the quote's fee must equal
            # gas_limit * max_fee_per_gas, or nothing is signed or persisted.
            live = await _zksync_fee_quote(w3, account.address, target, amount_wei, int(network["chain_id"]))
            if live["gas"] > int(estimate.gas_limit) or live["gas_price"] > int(estimate.max_fee_per_gas):
                raise GasNetworkError("The zkSync network fee rose above the saved quote. Request a new quote.")
            if int(estimate.gas_limit) * int(estimate.max_fee_per_gas) > int(estimate.network_fee_native * WEI_PER_NATIVE):
                raise GasNetworkError("The saved zkSync quote does not match its fee ceiling. Request a new quote.")
        nonce = int(await asyncio.to_thread(w3.eth.get_transaction_count, account.address, "pending"))
        tx = {
            "from": account.address,
            "to": target,
            "value": amount_wei,
            "nonce": nonce,
            "chainId": int(network["chain_id"]),
            "gas": int(estimate.gas_limit),
            "gasPrice": int(estimate.max_fee_per_gas),
        }
        required = amount_wei + int(estimate.gas_limit) * int(estimate.max_fee_per_gas)
        balance = int(await asyncio.to_thread(w3.eth.get_balance, account.address))
        if balance < required:
            raise GasNetworkError("The EVM Gas hot-wallet balance changed and no longer covers this quote.")
        # Re-check the operating reserve immediately before signing; a shortfall relocks the pair.
        await _readiness_reserve(
            symbol, network["chain_id"], balance, amount_wei, int(estimate.gas_limit) * int(estimate.max_fee_per_gas),
        )
        signed = account.sign_transaction(tx)
        raw = bytes(signed.raw_transaction)
        tx_hash = Web3.to_hex(Web3.keccak(raw))
        try:
            encrypted_raw = _fernet().encrypt(raw).decode("utf-8")
        except Exception as exc:
            raise GasNetworkError("Could not securely prepare the signed Gas transaction.") from exc

        # The quote state and deterministic transaction hash are stored before
        # broadcast. A retry can resend the exact same signed transaction.
        await persist_before_broadcast(tx_hash, encrypted_raw)
        try:
            submitted = await asyncio.to_thread(w3.eth.send_raw_transaction, raw)
            if Web3.to_hex(submitted).lower() != tx_hash.lower():
                raise GasNetworkError("The RPC returned an unexpected transaction hash.")
        except Exception as exc:
            # A timeout or 'already known' response is ambiguous; never refund
            # until the saved hash has a confirmed failed receipt.
            try:
                await asyncio.to_thread(w3.eth.get_transaction, tx_hash)
            except Exception:
                raise GasNetworkError(
                    "The transaction broadcast result is uncertain. The reservation remains held while Noyra checks the saved hash."
                ) from exc

        try:
            receipt = await asyncio.to_thread(w3.eth.wait_for_transaction_receipt, tx_hash, 180)
        except Exception as exc:
            raise GasNetworkError(
                "The transaction was broadcast but its receipt is still pending. The reservation remains held."
            ) from exc
        if network.get("fee_model") == "zksync":
            _validate_zksync_receipt(receipt, tx_hash, estimate)
        gas_used = int(receipt.get("gasUsed", 0))
        effective_price = int(receipt.get("effectiveGasPrice", estimate.max_fee_per_gas))
        actual_fee_native = Decimal(gas_used * effective_price) / WEI_PER_NATIVE
        if int(receipt.get("status", 0)) != 1:
            raise GasNetworkError(
                "The native Gas transaction failed on-chain.",
                definitive_failure=True,
                actual_network_fee_native=actual_fee_native,
            )
        transaction = await asyncio.to_thread(w3.eth.get_transaction, tx_hash)
        if (
            Web3.to_checksum_address(transaction["to"]) != target
            or int(transaction["value"]) != amount_wei
            or int(transaction["chainId"]) != int(network["chain_id"])
        ):
            raise GasNetworkError("The confirmed transaction does not match the saved Gas purchase.", manual_review=True)
        if actual_fee_native > estimate.network_fee_native:
            raise GasNetworkError(
                "The confirmed network fee exceeded the reserved quote; manual reconciliation is required.",
                manual_review=True,
            )
        return NativeTransferResult(
            tx_hash=tx_hash,
            explorer_url=str(network["explorer"]),
            gas_used=gas_used,
            effective_gas_price=effective_price,
            network_fee_native=actual_fee_native,
        )

    async def reconcile_saved_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        tx_hash: str,
        encrypted_signed_tx: str,
        estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        """Check or safely rebroadcast the exact persisted transaction after a restart."""
        symbol = str(asset or "").strip().upper()
        target = validate_native_destination(symbol, destination)
        if symbol != estimate.asset or target != estimate.destination_address:
            raise GasNetworkError("The saved Gas transaction does not match its quote.")
        w3, network = await self._web3(symbol, estimate.chain_id)
        if int(network["chain_id"]) != int(estimate.chain_id):
            raise GasNetworkError("The saved Gas transaction belongs to a different chain.")
        expected_hash = Web3.to_hex(hexstr=str(tx_hash)).lower()
        try:
            receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, expected_hash)
        except TransactionNotFound:
            try:
                await asyncio.to_thread(w3.eth.get_transaction, expected_hash)
                return None
            except Exception:
                # Rebroadcasting the identical signed bytes cannot duplicate the transfer, but
                # it is still a broadcast and so needs the pair to be unlocked.
                await _readiness_stage(symbol, estimate.chain_id, "rebroadcast")
                raw = self.decrypt_saved_transaction(encrypted_signed_tx)
                try:
                    submitted = await asyncio.to_thread(w3.eth.send_raw_transaction, raw)
                    if Web3.to_hex(submitted).lower() != expected_hash:
                        raise GasNetworkError("The RPC returned an unexpected hash for the saved transaction.")
                except Exception:
                    try:
                        await asyncio.to_thread(w3.eth.get_transaction, expected_hash)
                        return None
                    except Exception as exc:
                        raise GasNetworkError(
                            "The saved transaction is not currently visible on the network. Its reservation remains held for manual reconciliation."
                        ) from exc
                return None
        if network.get("fee_model") == "zksync":
            _validate_zksync_receipt(receipt, expected_hash, estimate)
        gas_used = int(receipt.get("gasUsed", 0))
        effective_price = int(receipt.get("effectiveGasPrice", estimate.max_fee_per_gas))
        actual_fee_native = Decimal(gas_used * effective_price) / WEI_PER_NATIVE
        if int(receipt.get("status", 0)) != 1:
            raise GasNetworkError(
                "The native Gas transaction failed on-chain.",
                definitive_failure=True,
                actual_network_fee_native=actual_fee_native,
            )
        transaction = await asyncio.to_thread(w3.eth.get_transaction, expected_hash)
        amount_wei = int(Decimal(str(native_amount)) * WEI_PER_NATIVE)
        if (
            Web3.to_checksum_address(transaction["to"]) != target
            or int(transaction["value"]) != amount_wei
            or int(transaction["chainId"]) != int(network["chain_id"])
        ):
            raise GasNetworkError("The confirmed transaction does not match the saved Gas purchase.")
        if actual_fee_native > estimate.network_fee_native:
            raise GasNetworkError("The actual network fee exceeded the reserved quote.", manual_review=True)
        return NativeTransferResult(
            tx_hash=expected_hash,
            explorer_url=str(network["explorer"]),
            gas_used=gas_used,
            effective_gas_price=effective_price,
            network_fee_native=actual_fee_native,
        )

    def decrypt_saved_transaction(self, encrypted_signed_tx: str) -> bytes:
        try:
            return _fernet().decrypt(str(encrypted_signed_tx).encode("utf-8"))
        except (InvalidToken, ValueError, TypeError) as exc:
            raise GasNetworkError("The saved signed Gas transaction could not be authenticated.") from exc


evm_native_gas_adapter = EvmNativeGasAdapter()


SOL_LAMPORTS_PER_SOL = Decimal(10) ** 9
SOLANA_SYSTEM_PROGRAM = "11111111111111111111111111111111"


class SolanaNativeGasAdapter:
    """SOL native transfer adapter using a separate encrypted Solana signer."""

    def _network(self) -> dict[str, Any]:
        settings = get_settings()
        testnet = bool(settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY)
        return {
            "network": "Solana Devnet" if testnet else "Solana",
            "chain_id": 101 if testnet else 1,
            "rpc_url": str(
                settings.SOLANA_DEVNET_RPC_URL if testnet
                else settings.SOLANA_MAINNET_RPC_URL
            ).strip(),
            "explorer": "https://explorer.solana.com",
            "cluster": "devnet" if testnet else "mainnet-beta",
        }

    def _keypair(self) -> Keypair:
        raw = str(get_settings().GAS_SOLANA_WALLET_PRIVATE_KEY or "").strip()
        if not raw or raw == "0":
            raise GasNetworkError("The separate Solana Gas hot wallet is not configured.")
        try:
            if raw.startswith("["):
                values = json.loads(raw)
                if not isinstance(values, list) or len(values) not in {32, 64}:
                    raise ValueError("Invalid secret-key array.")
                return Keypair.from_bytes(bytes(int(v) for v in values))
            return Keypair.from_base58_string(raw)
        except Exception as exc:
            raise GasNetworkError("The configured Solana hot-wallet key is invalid.") from exc

    def validate_private_key(self, value: str) -> str:
        raw = str(value or "").strip()
        try:
            if raw.startswith("["):
                values = json.loads(raw)
                if not isinstance(values, list) or len(values) not in {32, 64}:
                    raise ValueError("Invalid secret-key array.")
                keypair = Keypair.from_bytes(bytes(int(v) for v in values))
            else:
                keypair = Keypair.from_base58_string(raw)
            return str(keypair.pubkey())
        except Exception as exc:
            raise GasNetworkError(
                "Send a valid Solana base58 secret key or a 64-byte JSON secret-key array."
            ) from exc

    def validate_destination(self, destination: str) -> str:
        try:
            return str(Pubkey.from_string(str(destination or "").strip()))
        except Exception as exc:
            raise GasNetworkError("Enter a valid Solana wallet address.") from exc

    async def _rpc(self, method: str, params: list[Any]) -> Any:
        network = self._network()
        url = network["rpc_url"]
        if not url.startswith("https://"):
            raise GasNetworkError("The Solana RPC endpoint must use HTTPS.")
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                response = await client.post(
                    url,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                )
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise GasNetworkError(f"Could not reach {network['network']} RPC.") from exc
        if payload.get("error"):
            raise GasNetworkError(f"{network['network']} RPC rejected {method}: {payload['error'].get('message', 'request failed')}")
        if "result" not in payload:
            raise GasNetworkError(f"{network['network']} RPC returned an invalid {method} response.")
        return payload["result"]

    async def _latest_blockhash(self) -> tuple[Hash, int]:
        result = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        value = (result or {}).get("value") or {}
        try:
            return Hash.from_string(value["blockhash"]), int(value["lastValidBlockHeight"])
        except Exception as exc:
            raise GasNetworkError("Solana RPC did not return a valid recent blockhash.") from exc

    def _build_transaction(
        self, keypair: Keypair, destination: str, lamports: int, blockhash: Hash
    ) -> tuple[Message, Transaction]:
        target = Pubkey.from_string(self.validate_destination(destination))
        instruction = transfer(TransferParams(
            from_pubkey=keypair.pubkey(), to_pubkey=target, lamports=int(lamports)
        ))
        message = Message.new_with_blockhash([instruction], keypair.pubkey(), blockhash)
        transaction = Transaction.new_unsigned(message)
        transaction.sign([keypair], blockhash)
        return message, transaction

    async def estimate_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
    ) -> NativeTransferEstimate:
        if str(asset).upper() != "SOL":
            raise GasNetworkError("The Solana adapter only supports SOL.")
        target = self.validate_destination(destination)
        amount = Decimal(str(native_amount))
        price = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0:
            raise GasNetworkError("The SOL amount or live market price is invalid.")
        keypair = self._keypair()
        blockhash, _ = await self._latest_blockhash()
        lamports = int(amount * SOL_LAMPORTS_PER_SOL)
        if lamports <= 0:
            raise GasNetworkError("The SOL amount is below the network's smallest unit.")
        message, _ = self._build_transaction(keypair, target, lamports, blockhash)
        encoded_message = base64.b64encode(bytes(message)).decode("ascii")
        fee_result = await self._rpc(
            "getFeeForMessage", [encoded_message, {"commitment": "confirmed", "encoding": "base64"}]
        )
        fee_value = (fee_result or {}).get("value")
        if fee_value is None or int(fee_value) <= 0:
            raise GasNetworkError("Solana RPC could not provide a valid network fee estimate.")
        fee_lamports = int((Decimal(int(fee_value)) * Decimal("1.20")).to_integral_value(rounding=ROUND_CEILING))
        balance_result = await self._rpc("getBalance", [str(keypair.pubkey()), {"commitment": "confirmed"}])
        balance = int(((balance_result or {}).get("value") or 0))
        if balance < lamports + fee_lamports:
            raise GasNetworkError("The Solana Gas hot wallet does not have enough SOL for this transfer and network fee.")
        fee_native = Decimal(fee_lamports) / SOL_LAMPORTS_PER_SOL
        fee_usd = (fee_native * price).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
        network = self._network()
        return NativeTransferEstimate(
            asset="SOL", network=network["network"], chain_id=network["chain_id"],
            explorer_url=network["explorer"], wallet_address=str(keypair.pubkey()),
            destination_address=target, gas_limit=1, max_fee_per_gas=fee_lamports,
            network_fee_native=fee_native, network_fee_usd=fee_usd,
        )

    def _decrypt(self, encrypted: str) -> bytes:
        return EvmNativeGasAdapter().decrypt_saved_transaction(encrypted)

    def _validate_saved_raw(
        self, raw: bytes, tx_hash: str, estimate: NativeTransferEstimate,
        destination: str, native_amount: Decimal | int | str,
    ) -> Transaction:
        try:
            tx = Transaction.from_bytes(raw)
            if not tx.signatures or str(tx.signatures[0]) != str(tx_hash):
                raise ValueError("Signature mismatch.")
            message = tx.message
            if str(message.account_keys[0]) != str(estimate.wallet_address):
                raise ValueError("Sender mismatch.")
            if len(message.instructions) != 1:
                raise ValueError("Unexpected instruction count.")
            instruction = message.instructions[0]
            if str(message.account_keys[instruction.program_id_index]) != SOLANA_SYSTEM_PROGRAM:
                raise ValueError("Unexpected program.")
            accounts = bytes(instruction.accounts)
            data = bytes(instruction.data)
            expected_lamports = int(Decimal(str(native_amount)) * SOL_LAMPORTS_PER_SOL)
            if (
                len(accounts) != 2 or accounts[0] != 0 or accounts[1] != 1
                or str(message.account_keys[1]) != self.validate_destination(destination)
                or len(data) != 12
                or int.from_bytes(data[:4], "little") != 2
                or int.from_bytes(data[4:], "little") != expected_lamports
            ):
                raise ValueError("Transfer payload mismatch.")
            return tx
        except GasNetworkError:
            raise
        except Exception as exc:
            raise GasNetworkError("The saved Solana transaction does not match its quote.", manual_review=True) from exc

    async def _wait_for_result(
        self, tx_hash: str, estimate: NativeTransferEstimate, timeout_seconds: int = 180
    ) -> NativeTransferResult | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            status_result = await self._rpc(
                "getSignatureStatuses", [[tx_hash], {"searchTransactionHistory": True}]
            )
            statuses = (status_result or {}).get("value") or []
            status = statuses[0] if statuses else None
            if status:
                if status.get("err") is not None:
                    tx_result = await self._rpc(
                        "getTransaction", [tx_hash, {"encoding": "json", "commitment": "confirmed", "maxSupportedTransactionVersion": 0}]
                    )
                    meta = (tx_result or {}).get("meta") or {}
                    fee_native = Decimal(int(meta.get("fee") or 0)) / SOL_LAMPORTS_PER_SOL
                    raise GasNetworkError(
                        "The SOL transfer failed on-chain.",
                        definitive_failure=True, actual_network_fee_native=fee_native,
                    )
                confirmation = str(status.get("confirmationStatus") or "")
                if confirmation in {"confirmed", "finalized"}:
                    tx_result = await self._rpc(
                        "getTransaction", [tx_hash, {"encoding": "json", "commitment": "confirmed", "maxSupportedTransactionVersion": 0}]
                    )
                    tx_value = (tx_result or {}).get("meta")
                    if not tx_value:
                        raise GasNetworkError("Solana confirmed the signature but transaction details are not available yet.")
                    fee_lamports = int(tx_value.get("fee") or 0)
                    actual_fee = Decimal(fee_lamports) / SOL_LAMPORTS_PER_SOL
                    if actual_fee > estimate.network_fee_native:
                        raise GasNetworkError("The actual SOL network fee exceeded the reserved quote; manual reconciliation is required.", manual_review=True)
                    return NativeTransferResult(
                        tx_hash=tx_hash, explorer_url=estimate.explorer_url,
                        gas_used=1, effective_gas_price=fee_lamports,
                        network_fee_native=actual_fee,
                    )
            await asyncio.sleep(2)
        return None

    async def broadcast_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate, *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        if str(asset).upper() != "SOL" or estimate.asset != "SOL":
            raise GasNetworkError("The saved quote is not a SOL purchase.")
        _ensure_mainnet_broadcast_unlocked(is_testnet=self._network()["cluster"] == "devnet")
        target = self.validate_destination(destination)
        keypair = self._keypair()
        if str(keypair.pubkey()) != str(estimate.wallet_address):
            raise GasNetworkError("The Solana hot wallet changed after this quote was created.")
        lamports = int(Decimal(str(native_amount)) * SOL_LAMPORTS_PER_SOL)
        blockhash, _ = await self._latest_blockhash()
        message, tx = self._build_transaction(keypair, target, lamports, blockhash)
        encoded_message = base64.b64encode(bytes(message)).decode("ascii")
        fee_result = await self._rpc(
            "getFeeForMessage", [encoded_message, {"commitment": "confirmed", "encoding": "base64"}]
        )
        fee = (fee_result or {}).get("value")
        if fee is None or int(fee) > int(estimate.max_fee_per_gas):
            raise GasNetworkError("The SOL network fee changed beyond the confirmed quote. Request a new quote.")
        balance_result = await self._rpc("getBalance", [str(keypair.pubkey()), {"commitment": "confirmed"}])
        if int((balance_result or {}).get("value") or 0) < lamports + int(estimate.max_fee_per_gas):
            raise GasNetworkError("The Solana hot-wallet balance no longer covers this quote.")
        raw = bytes(tx)
        signature = str(tx.signatures[0])
        encrypted = _fernet().encrypt(raw).decode("utf-8")
        await persist_before_broadcast(signature, encrypted)
        try:
            submitted = await self._rpc(
                "sendTransaction", [base64.b64encode(raw).decode("ascii"), {
                    "encoding": "base64", "skipPreflight": False,
                    "preflightCommitment": "confirmed", "maxRetries": 3,
                }]
            )
            if str(submitted) != signature:
                raise GasNetworkError("Solana RPC returned an unexpected transaction signature.", manual_review=True)
        except GasNetworkError:
            # The persisted signature is authoritative; query before treating
            # a transport/RPC error as a failed send.
            status = await self._rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
            if not ((status or {}).get("value") or [None])[0]:
                raise GasNetworkError("SOL broadcast outcome is uncertain. The saved signature remains under reconciliation.")
        result = await self._wait_for_result(signature, estimate)
        if result is None:
            raise GasNetworkError("SOL transaction was broadcast but is still awaiting confirmation. The reservation remains held.")
        return result

    async def reconcile_saved_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        tx_hash: str, encrypted_signed_tx: str, estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        if str(asset).upper() != "SOL" or estimate.asset != "SOL":
            raise GasNetworkError("The saved quote is not a SOL purchase.")
        raw = self._decrypt(encrypted_signed_tx)
        self._validate_saved_raw(raw, tx_hash, estimate, destination, native_amount)
        status_result = await self._rpc(
            "getSignatureStatuses", [[tx_hash], {"searchTransactionHistory": True}]
        )
        status = ((status_result or {}).get("value") or [None])[0]
        if status is None:
            try:
                submitted = await self._rpc(
                    "sendTransaction", [base64.b64encode(raw).decode("ascii"), {
                        "encoding": "base64", "skipPreflight": False,
                        "preflightCommitment": "confirmed", "maxRetries": 3,
                    }]
                )
                if str(submitted) != str(tx_hash):
                    raise GasNetworkError("The Solana RPC returned an unexpected saved signature.", manual_review=True)
            except GasNetworkError:
                check = await self._rpc("getSignatureStatuses", [[tx_hash], {"searchTransactionHistory": True}])
                if not ((check or {}).get("value") or [None])[0]:
                    raise GasNetworkError("The saved SOL transaction is not visible yet; its reservation remains held.")
            return None
        return await self._wait_for_result(tx_hash, estimate, timeout_seconds=10)

    def decrypt_saved_transaction(self, encrypted_signed_tx: str) -> bytes:
        return self._decrypt(encrypted_signed_tx)


class NativeGasAdapter:
    """Dispatches each native asset to its own chain-specific signer and verifier."""

    def __init__(self) -> None:
        self.evm = EvmNativeGasAdapter()
        self.solana = SolanaNativeGasAdapter()
        # Import lazily to keep the TON adapter's shared result/error types acyclic.
        from .gas_ton import ton_native_gas_adapter
        self.ton = ton_native_gas_adapter
        # TRON uses its own Base58Check/HTTP transaction lifecycle and signer.
        from .gas_tron import tron_native_gas_adapter
        self.tron = tron_native_gas_adapter
        # Sui: BCS/GraphQL lifecycle; Testnet only, Mainnet broadcast is refused in the adapter.
        self._sui = None
        # Aptos: BCS/REST lifecycle; Testnet only, Mainnet is read-only (never signs or submits).
        self._aptos = None
        # NEAR uses Borsh/Ed25519 and its own protocol-fee + finality lifecycle.
        self._near = None

    @property
    def sui(self):
        # Lazy: gas_sui imports this module, so it cannot be imported while this module loads.
        if self._sui is None:
            from .gas_sui import sui_native_gas_adapter
            self._sui = sui_native_gas_adapter
        return self._sui

    @property
    def aptos(self):
        # Lazy for the same reason as Sui: gas_aptos imports this module.
        if self._aptos is None:
            from .gas_aptos import aptos_native_gas_adapter
            self._aptos = aptos_native_gas_adapter
        return self._aptos

    @property
    def near(self):
        # Lazy import avoids the gas_networks <-> gas_near type dependency cycle.
        if self._near is None:
            from .gas_near import near_native_gas_adapter
            self._near = near_native_gas_adapter
        return self._near

    def validate_native_destination(self, asset: str, destination: str) -> str:
        if str(asset).upper() == "SOL":
            return self.solana.validate_destination(destination)
        if str(asset).upper() == "TON":
            return self.ton.validate_destination(destination)
        if str(asset).upper() == "TRX":
            return self.tron.validate_destination(destination)
        if str(asset).upper() == "SUI":
            return self.sui.validate_destination(destination)
        if str(asset).upper() == "APT":
            return self.aptos.validate_destination(destination)
        if str(asset).upper() == "NEAR":
            return self.near.validate_destination(destination)
        return validate_native_destination(asset, destination)

    async def estimate_transfer(self, asset: str, *args: Any, **kwargs: Any) -> NativeTransferEstimate:
        if str(asset).upper() == "SOL":
            return await self.solana.estimate_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "TON":
            # chain_id is EVM-only; the TON adapter does not accept it.
            ton_kwargs = {key: value for key, value in kwargs.items() if key != "chain_id"}
            return await self.ton.estimate_transfer(asset, *args, **ton_kwargs)
        if str(asset).upper() == "TRX":
            trx_kwargs = {key: value for key, value in kwargs.items() if key != "chain_id"}
            return await self.tron.estimate_transfer(asset, *args, **trx_kwargs)
        if str(asset).upper() == "SUI":
            sui_kwargs = {key: value for key, value in kwargs.items() if key != "chain_id"}
            return await self.sui.estimate_transfer(asset, *args, **sui_kwargs)
        if str(asset).upper() == "APT":
            apt_kwargs = {key: value for key, value in kwargs.items() if key != "chain_id"}
            return await self.aptos.estimate_transfer(asset, *args, **apt_kwargs)
        if str(asset).upper() == "NEAR":
            return await self.near.estimate_transfer(asset, *args, **kwargs)
        return await self.evm.estimate_transfer(asset, *args, **kwargs)

    async def broadcast_transfer(self, asset: str, *args: Any, **kwargs: Any) -> NativeTransferResult:
        if str(asset).upper() == "SOL":
            return await self.solana.broadcast_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "TON":
            return await self.ton.broadcast_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "TRX":
            return await self.tron.broadcast_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "SUI":
            return await self.sui.broadcast_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "APT":
            return await self.aptos.broadcast_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "NEAR":
            return await self.near.broadcast_transfer(asset, *args, **kwargs)
        return await self.evm.broadcast_transfer(asset, *args, **kwargs)

    async def reconcile_saved_transfer(self, asset: str, *args: Any, **kwargs: Any) -> NativeTransferResult | None:
        if str(asset).upper() == "SOL":
            return await self.solana.reconcile_saved_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "TON":
            return await self.ton.reconcile_saved_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "TRX":
            return await self.tron.reconcile_saved_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "SUI":
            return await self.sui.reconcile_saved_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "APT":
            return await self.aptos.reconcile_saved_transfer(asset, *args, **kwargs)
        if str(asset).upper() == "NEAR":
            return await self.near.reconcile_saved_transfer(asset, *args, **kwargs)
        return await self.evm.reconcile_saved_transfer(asset, *args, **kwargs)


def supported_native_assets() -> tuple[str, ...]:
    return (*supported_evm_assets(), "SOL", "TON", "TRX", "SUI", "APT", "NEAR")


native_gas_adapter = NativeGasAdapter()



ZKSYNC_MAINNET_CHAIN_ID = 324
ZKSYNC_TESTNET_CHAIN_ID = 312
_ZKSYNC_BURN_ESTIMATE_TARGET = "0x000000000000000000000000000000000000dEaD"


def _decimal_setting(name: str, *, allow_zero: bool = False) -> Decimal:
    raw = str(getattr(get_settings(), name, "") or "").strip()
    try:
        value = Decimal(raw)
    except Exception:
        raise GasNetworkError(f"{name} is not configured.") from None
    if not value.is_finite() or value < 0 or (value == 0 and not allow_zero):
        raise GasNetworkError(f"{name} is not configured.")
    return value


async def verify_zksync_mainnet_readiness(adapter: "EvmNativeGasAdapter | None" = None) -> dict[str, Any]:
    """Read-only fail-closed gate for the Super Admin zkSync Mainnet toggle.

    Signs and broadcasts nothing. Raises GasNetworkError with an operator-safe
    reason (never key material) unless every check passes.
    """
    adapter = adapter or evm_native_gas_adapter
    settings = get_settings()
    network = _network_config("ETH", ZKSYNC_MAINNET_CHAIN_ID)
    if not network or network.get("fee_model") != "zksync":
        raise GasNetworkError("The zkSync Era Mainnet registry entry is missing.")
    if bool(settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY):
        raise GasNetworkError("Switch Gas to Mainnet mode first.")

    # 1. Encryption config usable, wallet decryptable and equal to the expected address.
    try:
        probe = _fernet().encrypt(b"zksync-readiness")
        if _fernet().decrypt(probe) != b"zksync-readiness":
            raise ValueError
    except GasNetworkError:
        raise
    except Exception:
        raise GasNetworkError("The wallet encryption configuration is not usable.") from None
    account = _hot_account(network)
    expected = str(getattr(settings, "GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS", "") or "").strip()
    if not Web3.is_address(expected):
        raise GasNetworkError("GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS is not configured.")
    if Web3.to_checksum_address(expected) != account.address:
        raise GasNetworkError("The configured zkSync Mainnet wallet does not match the expected address.")

    reserve_wei = int(_decimal_setting("GAS_ZKSYNC_MIN_RESERVE_ETH") * WEI_PER_NATIVE)
    transfer_wei = int(_decimal_setting("GAS_ZKSYNC_REPRESENTATIVE_TRANSFER_ETH") * WEI_PER_NATIVE)

    # 2. Durable successful testnet validation (a confirmed status-1 chain 312 transaction).
    validation_tx = str(getattr(settings, "GAS_ZKSYNC_TESTNET_VALIDATION_TX", "") or "").strip()
    if not (len(validation_tx) == 66 and validation_tx.startswith("0x")):
        raise GasNetworkError("No successful zkSync testnet validation transaction is recorded.")
    try:
        int(validation_tx, 16)
    except ValueError:
        raise GasNetworkError("No successful zkSync testnet validation transaction is recorded.") from None
    test_w3, test_network = await adapter._web3("ETH", ZKSYNC_TESTNET_CHAIN_ID, readiness_check=True)
    # The recorded transaction must be Noyra's own: sent from the zksync:testnet
    # Gas wallet, and the receipt must be for exactly the recorded hash. A
    # successful transaction by an unrelated account proves nothing.
    test_account = _hot_account(test_network)
    try:
        test_receipt = await asyncio.to_thread(test_w3.eth.get_transaction_receipt, validation_tx)
        receipt_hash = Web3.to_hex(test_receipt.get("transactionHash")).lower()
        receipt_from = Web3.to_checksum_address(test_receipt.get("from"))
        test_ok = (
            int(test_receipt.get("status", 0)) == 1
            and receipt_hash == validation_tx.lower()
            and receipt_from == test_account.address
        )
    except Exception:
        test_ok = False
    if not test_ok:
        raise GasNetworkError("The recorded zkSync testnet validation transaction is not a confirmed success.")

    # 3. Live Mainnet RPC with chain ID exactly 324 (enforced by _web3).
    w3, _ = await adapter._web3("ETH", ZKSYNC_MAINNET_CHAIN_ID, readiness_check=True)

    # 4. Fresh representative fee and treasury balance for reserve + transfer + fee.
    fee = await _zksync_fee_quote(w3, account.address, _ZKSYNC_BURN_ESTIMATE_TARGET, transfer_wei, ZKSYNC_MAINNET_CHAIN_ID)
    gas_limit, max_fee = _zksync_quote_limits(fee)
    fee_wei = gas_limit * max_fee
    try:
        balance = int(await asyncio.to_thread(w3.eth.get_balance, account.address))
    except Exception as exc:
        raise GasNetworkError(f"Could not read the zkSync treasury balance. {type(exc).__name__}") from exc
    required = reserve_wei + transfer_wei + fee_wei
    if balance < required:
        raise GasNetworkError(
            "The zkSync treasury balance is below the minimum reserve plus a representative transfer and network fee."
        )
    return {
        "address": account.address,
        "chain_id": ZKSYNC_MAINNET_CHAIN_ID,
        "balance_wei": balance,
        "required_wei": required,
        "fee_wei": fee_wei,
    }
