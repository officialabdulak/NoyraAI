from __future__ import annotations

import hmac

from fastapi import Header, HTTPException

from .config import get_settings


async def verify_bridge_secret(
    x_korvex_bridge_secret: str = Header(default=""),
) -> None:
    """
    Protect internal Korvex Production -> Korvex Reply bridge endpoints.

    The same shared secret must be configured on:
    - Korvex Production: KORVEX_REPLY_BRIDGE_SECRET
    - Korvex Reply: INTERNAL_BRIDGE_SECRET
    """
    settings = get_settings()

    expected = (
        settings.INTERNAL_BRIDGE_SECRET
        or ""
    ).strip()

    provided = (
        x_korvex_bridge_secret
        or ""
    ).strip()

    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Bridge secret is not configured.",
        )

    if (
        not provided
        or not hmac.compare_digest(
            provided,
            expected,
        )
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid bridge secret",
        )
