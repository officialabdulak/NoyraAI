from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .db import pool
from .volboo import VolbooError, volboo_service
from .paystack import PaystackError, paystack_service
from .gas_receipts import get_receipt
from .repository import get_bot_setting

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/health")
async def health():
    return {
        "ok": True,
        "service": "noyra-ai",
    }


@router.get("/gas/receipts/branding")
async def gas_receipt_branding():
    logo_data_url = await get_bot_setting("gas_receipt_logo_data_url", "")
    return {"ok": True, "logo_data_url": logo_data_url or None}


@router.get("/gas/receipts/{token}")
async def gas_receipt(token: str):
    """Return the limited public fields for a completed purchase using its unguessable receipt token."""
    if len(token) < 32 or len(token) > 128:
        return JSONResponse({"ok": False, "message": "Receipt not found."}, status_code=404)
    try:
        receipt = await get_receipt(token)
    except Exception:
        logger.exception("Gas receipt lookup failed")
        return JSONResponse({"ok": False, "message": "Receipt is temporarily unavailable."}, status_code=503)
    if not receipt:
        return JSONResponse({"ok": False, "message": "Receipt not found."}, status_code=404)
    return {"ok": True, "receipt": receipt}


async def _process_volboo_event(transaction_reference: str) -> None:
    try:
        await volboo_service.process_event(transaction_reference)
    except Exception as exc:
        logger.exception("Volboo payment processing failed for transaction %s", transaction_reference)
        try:
            await pool().execute(
                """UPDATE volboo_payment_events
                   SET status='failed',attempts=attempts+1,error_message=$2,updated_at=NOW()
                   WHERE transaction_reference=$1 AND status<>'processed'""",
                transaction_reference,
                str(exc)[:500],
            )
        except Exception:
            logger.exception("Could not persist Volboo event failure for transaction %s", transaction_reference)


@router.post("/webhooks/volboo")
async def volboo_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_webhook_signature: str = Header(default="", alias="X-Webhook-Signature"),
):
    raw_body = await request.body()
    try:
        result = await volboo_service.receive_webhook(raw_body, x_webhook_signature)
    except VolbooError as exc:
        message = str(exc)
        status = 401 if "signature" in message.lower() else 400
        return JSONResponse({"ok": False, "message": message}, status_code=status)
    except Exception:
        logger.exception("Volboo webhook could not be accepted")
        return JSONResponse({"ok": False}, status_code=500)

    transaction_reference = str(result.get("transaction_reference") or "").strip()
    if transaction_reference:
        background_tasks.add_task(_process_volboo_event, transaction_reference)
    return {"ok": True, **result}


@router.post("/webhooks/paystack")
async def paystack_webhook(request: Request):
    raw_body = await request.body()
    signature = (
        request.headers.get("Paystack-Signature", "")
        or request.headers.get("x-paystack-signature", "")
    )
    if not paystack_service.verify_webhook_signature(raw_body, signature):
        return JSONResponse({"ok": False, "message": "Invalid webhook signature."}, status_code=401)
    try:
        event = __import__("json").loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse({"ok": False, "message": "Invalid webhook payload."}, status_code=400)
    if str(event.get("event") or "") != "charge.success":
        return {"ok": True, "ignored": True}
    reference = str((event.get("data") or {}).get("reference") or "").strip()
    if not reference:
        return JSONResponse({"ok": False, "message": "Missing transaction reference."}, status_code=400)
    active_bot = getattr(request.app.state, "bot", None)
    try:
        result = await paystack_service.process_reference(reference, bot=active_bot)
        if active_bot is not None and not result.get("notification_sent"):
            logger.warning("Paystack payment is verified but Telegram confirmation is pending for %s", reference)
            return JSONResponse({"ok": False, "message": "Payment verified; Telegram confirmation will be retried."}, status_code=500)
    except PaystackError as exc:
        if "not linked to a Noyra checkout" in str(exc):
            logger.warning("Ignoring signed Paystack event for unknown reference %s", reference)
            return {"ok": True, "ignored": True}
        logger.warning("Paystack webhook processing will be retried for %s: %s", reference, exc)
        return JSONResponse({"ok": False, "message": "Payment verification is pending."}, status_code=500)
    except Exception:
        logger.exception("Paystack webhook processing failed for reference %s", reference)
        return JSONResponse({"ok": False}, status_code=500)
    return {"ok": True, **result}


@router.get("/payments/paystack/callback")
async def paystack_callback(reference: str = ""):
    try:
        result = await paystack_service.process_reference(reference)
        if result.get("processed"):
            return HTMLResponse(
                "<!doctype html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
                "<body style='font-family:system-ui;padding:32px;text-align:center'>"
                "<h2>Payment verified</h2><p>Your Noyra account has been updated. You can return to Telegram.</p>"
                "</body></html>"
            )
    except PaystackError as exc:
        logger.info("Paystack browser callback is awaiting webhook verification: %s", exc)
    except Exception:
        logger.exception("Paystack browser callback failed")
    return HTMLResponse(
        "<!doctype html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
        "<body style='font-family:system-ui;padding:32px;text-align:center'>"
        "<h2>Payment received for verification</h2><p>Keep Noyra open. Your account will update automatically after Paystack confirms the payment.</p>"
        "</body></html>",
        status_code=200,
    )
