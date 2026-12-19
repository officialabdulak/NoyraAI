from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any

import httpx

from .config import get_settings


COINGECKO_SIMPLE_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"
SERVICE_FEE_RATE = Decimal("0.02")
QUOTE_TTL_SECONDS = 60
PRICE_CACHE_TTL_SECONDS = 60
RATE_LIMIT_BACKOFF_INITIAL_SECONDS = 30
RATE_LIMIT_BACKOFF_MAX_SECONDS = 300

# CoinGecko IDs are explicit; never derive an ID from user input.
ASSETS: dict[str, dict[str, Any]] = {
    "ETH": {"coingecko_id": "ethereum", "decimals": 18, "network": "Ethereum"},
    "BNB": {"coingecko_id": "binancecoin", "decimals": 18, "network": "BNB Smart Chain"},
    "SOL": {"coingecko_id": "solana", "decimals": 9, "network": "Solana"},
    "TON": {"coingecko_id": "the-open-network", "decimals": 9, "network": "TON"},
    "TRX": {"coingecko_id": "tron", "decimals": 6, "network": "TRON"},
    "SUI": {"coingecko_id": "sui", "decimals": 9, "network": "Sui"},
    "APT": {"coingecko_id": "aptos", "decimals": 8, "network": "Aptos"},
    "XDAI": {"coingecko_id": "xdai", "decimals": 18, "network": "Gnosis"},
    "POL": {"coingecko_id": "polygon-ecosystem-token", "decimals": 18, "network": "Polygon PoS"},
    "AVAX": {"coingecko_id": "avalanche-2", "decimals": 18, "network": "Avalanche C-Chain"},
    "CELO": {"coingecko_id": "celo", "decimals": 18, "network": "Celo"},
    "MNT": {"coingecko_id": "mantle", "decimals": 18, "network": "Mantle"},
    "S": {"coingecko_id": "sonic-3", "decimals": 18, "network": "Sonic"},
}


class GasPricingError(ValueError):
    """Raised when a safe, current native-asset quote cannot be produced."""


@dataclass(frozen=True)
class GasQuote:
    asset: str
    network: str
    requested_usd: Decimal
    service_fee_usd: Decimal
    total_debit_usd: Decimal
    market_price_usd: Decimal
    native_amount: Decimal
    quoted_at: datetime
    expires_at: datetime
    network_fee_usd: Decimal = Decimal("0.00000000")
    network_fee_native: Decimal = Decimal("0")
    price_source: str = "CoinGecko"

    @property
    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at


def _positive_decimal(value: Any, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasPricingError(f"Invalid {label}.") from exc
    if not result.is_finite() or result <= 0:
        raise GasPricingError(f"Invalid {label}.")
    return result


def calculate_gas_quote(
    asset: str,
    requested_usd: Decimal | int | str,
    market_price_usd: Decimal | int | str,
    *,
    network_fee_usd: Decimal | int | str = "0",
    network_fee_native: Decimal | int | str = "0",
    network: str | None = None,
    now: datetime | None = None,
) -> GasQuote:
    symbol = str(asset or "").strip().upper()
    config = ASSETS.get(symbol)
    if not config:
        raise GasPricingError("The selected native asset does not have a verified live price feed.")

    usd_amount = _positive_decimal(requested_usd, "USD amount")
    market_price = _positive_decimal(market_price_usd, "live market price")
    service_fee = (usd_amount * SERVICE_FEE_RATE).quantize(
        Decimal("0.00000001"), rounding=ROUND_DOWN
    )
    try:
        network_fee_usd_value = Decimal(str(network_fee_usd))
        network_fee_native_value = Decimal(str(network_fee_native))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasPricingError("Invalid network fee estimate.") from exc
    if (
        not network_fee_usd_value.is_finite()
        or not network_fee_native_value.is_finite()
        or network_fee_usd_value < 0
        or network_fee_native_value < 0
    ):
        raise GasPricingError("Invalid network fee estimate.")
    network_fee_usd_value = network_fee_usd_value.quantize(
        Decimal("0.00000001"), rounding=ROUND_DOWN
    )
    native_quantum = Decimal(1).scaleb(-int(config["decimals"]))
    native_amount = (usd_amount / market_price).quantize(
        native_quantum, rounding=ROUND_DOWN
    )
    if native_amount <= 0:
        raise GasPricingError("The requested amount is too small for this asset.")

    quoted_at = now or datetime.now(timezone.utc)
    if quoted_at.tzinfo is None:
        quoted_at = quoted_at.replace(tzinfo=timezone.utc)
    quoted_at = quoted_at.astimezone(timezone.utc)

    return GasQuote(
        asset=symbol,
        network=str(network or config["network"]),
        requested_usd=usd_amount.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN),
        service_fee_usd=service_fee,
        total_debit_usd=(usd_amount + service_fee + network_fee_usd_value).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN
        ),
        market_price_usd=market_price,
        native_amount=native_amount,
        quoted_at=quoted_at,
        expires_at=quoted_at + timedelta(seconds=QUOTE_TTL_SECONDS),
        network_fee_usd=network_fee_usd_value,
        network_fee_native=network_fee_native_value,
    )


class GasPriceService:
    """Fetch live USD prices and create short-lived, auditable Gas quotes."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, Decimal]] = {}
        self._lock = asyncio.Lock()
        self._rate_limited_until = 0.0
        self._rate_limit_backoff_seconds = RATE_LIMIT_BACKOFF_INITIAL_SECONDS

    async def get_market_price_usd(self, asset: str) -> Decimal:
        symbol = str(asset or "").strip().upper()
        config = ASSETS.get(symbol)
        if not config:
            raise GasPricingError("Choose a supported native Gas asset.")

        loop = asyncio.get_running_loop()
        cached = self._cache.get(symbol)
        if cached and loop.time() - cached[0] < PRICE_CACHE_TTL_SECONDS:
            return cached[1]

        async with self._lock:
            cached = self._cache.get(symbol)
            if cached and loop.time() - cached[0] < PRICE_CACHE_TTL_SECONDS:
                return cached[1]
            if loop.time() < self._rate_limited_until:
                raise GasPricingError(
                    "Live Gas pricing is temporarily rate-limited. Please try again shortly."
                )

            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                    headers = {"accept": "application/json"}
                    api_key = str(get_settings().COINGECKO_API_KEY or "").strip()
                    if api_key:
                        headers["x-cg-demo-api-key"] = api_key
                    response = await client.get(
                        COINGECKO_SIMPLE_PRICE_URL,
                        params={
                            "ids": str(config["coingecko_id"]),
                            "vs_currencies": "usd",
                        },
                        headers=headers,
                    )
                    if response.status_code == 429:
                        retry_after = response.headers.get("Retry-After")
                        try:
                            provider_delay = float(retry_after) if retry_after else 0.0
                        except (TypeError, ValueError):
                            provider_delay = 0.0
                        delay = min(
                            RATE_LIMIT_BACKOFF_MAX_SECONDS,
                            max(self._rate_limit_backoff_seconds, provider_delay),
                        )
                        self._rate_limited_until = loop.time() + delay
                        self._rate_limit_backoff_seconds = min(
                            RATE_LIMIT_BACKOFF_MAX_SECONDS,
                            max(RATE_LIMIT_BACKOFF_INITIAL_SECONDS, delay * 2),
                        )
                        raise GasPricingError(
                            "Live Gas pricing is temporarily rate-limited. Please try again shortly."
                        )
                    response.raise_for_status()
                    payload = response.json()
                raw_price = payload[str(config["coingecko_id"])]["usd"]
                price = _positive_decimal(raw_price, "live market price")
            except GasPricingError:
                raise
            except Exception as exc:
                raise GasPricingError(
                    "Live Gas pricing is temporarily unavailable. Please try again shortly."
                ) from exc

            self._cache[symbol] = (loop.time(), price)
            self._rate_limited_until = 0.0
            self._rate_limit_backoff_seconds = RATE_LIMIT_BACKOFF_INITIAL_SECONDS
            return price

    async def create_quote(
        self, asset: str, requested_usd: Decimal | int | str
    ) -> GasQuote:
        market_price = await self.get_market_price_usd(asset)
        return calculate_gas_quote(asset, requested_usd, market_price)


gas_price_service = GasPriceService()
