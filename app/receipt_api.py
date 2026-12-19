from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .config import get_settings
from .db import close, connect
from .gas_receipts import get_receipt
from .repository import get_bot_setting


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    await connect(settings.DATABASE_URL, initialize_schema=False)
    try:
        yield
    finally:
        await close()


app = FastAPI(
    title="Noyra Gas Receipt API",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {"ok": True, "service": "noyra-gas-receipts-api"}


@app.get("/gas/receipts/branding")
async def gas_receipt_branding():
    """Return the current shared receipt logo for both new and existing receipts."""
    logo_data_url = await get_bot_setting("gas_receipt_logo_data_url", "")
    return JSONResponse(
        {"ok": True, "logo_data_url": logo_data_url or None},
        headers={
            "Cache-Control": "private, no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/gas/receipts/{token}")
async def gas_receipt(token: str):
    """Return limited public fields for a completed purchase using its unguessable token."""
    if len(token) < 32 or len(token) > 128:
        return JSONResponse({"ok": False, "message": "Receipt not found."}, status_code=404)
    try:
        receipt = await get_receipt(token)
    except Exception:
        return JSONResponse(
            {"ok": False, "message": "Receipt is temporarily unavailable."},
            status_code=503,
        )
    if not receipt:
        return JSONResponse({"ok": False, "message": "Receipt not found."}, status_code=404)
    return {"ok": True, "receipt": receipt}
