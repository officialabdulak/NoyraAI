from __future__ import annotations

import os


def _clean(value: str | None) -> str:
    return (value or "").strip()


KORVEX_REPLY_BRIDGE_URL = _clean(
    os.getenv("KORVEX_REPLY_BRIDGE_URL")
).rstrip("/")

KORVEX_REPLY_BRIDGE_SECRET = _clean(
    os.getenv("KORVEX_REPLY_BRIDGE_SECRET")
)

KORVEX_REPLY_BRIDGE_ENABLED = (
    _clean(
        os.getenv(
            "KORVEX_REPLY_BRIDGE_ENABLED",
            "true",
        )
    ).lower()
    in {"1", "true", "yes", "on"}
)

KORVEX_REPLY_BRIDGE_TIMEOUT = float(
    _clean(
        os.getenv(
            "KORVEX_REPLY_BRIDGE_TIMEOUT",
            "4",
        )
    )
    or "4"
)


def bridge_is_configured() -> bool:
    return bool(
        KORVEX_REPLY_BRIDGE_ENABLED
        and KORVEX_REPLY_BRIDGE_URL
        and KORVEX_REPLY_BRIDGE_SECRET
    )
