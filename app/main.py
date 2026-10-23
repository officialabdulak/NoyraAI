from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from aiogram import Bot
from fastapi import FastAPI

from .api import router as api_router
from .bot import build_dispatcher
from .config import get_settings
from .db import close, connect


settings = get_settings()

logging.basicConfig(
    level=getattr(
        logging,
        settings.LOG_LEVEL.upper(),
        logging.INFO,
    ),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

logger = logging.getLogger(__name__)

bot = Bot(token=settings.BOT_TOKEN)
dp = build_dispatcher()

polling_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global polling_task

    logger.info("Starting Korvex Reply Bot...")

    await connect(settings.DATABASE_URL)

    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            handle_signals=False,
        ),
        name="korvex-reply-telegram-polling",
    )

    logger.info("Korvex Reply Bot polling started")

    try:
        yield

    finally:
        logger.info("Stopping Korvex Reply Bot...")

        if polling_task and not polling_task.done():
            polling_task.cancel()

            try:
                await polling_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "Telegram polling task stopped with an error"
                )

        polling_task = None

        try:
            await bot.session.close()
        except Exception:
            logger.exception(
                "Failed to close Telegram bot session cleanly"
            )

        try:
            await close()
        except Exception:
            logger.exception(
                "Failed to close database pool cleanly"
            )

        logger.info("Korvex Reply Bot stopped")


app = FastAPI(
    title="Korvex Reply Bot",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(api_router)


@app.middleware("http")
async def pause_internal_mutations(request, call_next):
    """Do not run integration jobs while admin maintenance/STOP is active."""
    from fastapi.responses import JSONResponse
    if request.url.path.startswith("/internal/") and request.method != "GET":
        from .operations import mode
        if await mode() != "active":
            return JSONResponse(status_code=503, content={"detail": "Korvex Reply is temporarily unavailable."})
    return await call_next(request)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "service": "korvex-reply-bot",
    }


def run() -> None:
    port = int(
        os.getenv(
            "PORT",
            "8000",
        )
    )

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        log_level=settings.LOG_LEVEL.lower(),
    )


if __name__ == "__main__":
    run()
