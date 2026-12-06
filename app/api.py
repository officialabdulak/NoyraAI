from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Header, Request
from fastapi.responses import JSONResponse

from .db import pool
from .volboo import VolbooError, volboo_service

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/health")
async def health():
    return {
        "ok": True,
        "service": "noyra-ai",
    }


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
