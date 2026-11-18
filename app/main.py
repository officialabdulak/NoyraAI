from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager

import uvicorn
from aiogram import Bot
from aiogram.types import BotCommand
from fastapi import FastAPI

from .api import router as api_router
from .bot import build_dispatcher
from .config import get_settings
from .db import close, connect
from .payments import payment_service
from .notifications import notification_worker
from .referral_campaigns import ensure_schema as ensure_referral_campaign_schema
from .community_campaign import ensure_schema as ensure_community_campaign_schema, verification_worker
from .blocked_users import cleanup_historical_blocked_users
from . import subscriptions


settings = get_settings()


class _BelowErrorFilter(logging.Filter):
    """Keep routine and warning logs on stdout."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < logging.ERROR


class _ErrorAndAboveFilter(logging.Filter):
    """Send genuine errors and critical failures to stderr."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.ERROR


def _configure_logging() -> None:
    level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    normal_handler = logging.StreamHandler(sys.stdout)
    normal_handler.setLevel(level)
    normal_handler.setFormatter(formatter)
    normal_handler.addFilter(_BelowErrorFilter())

    error_handler = logging.StreamHandler(sys.stderr)
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(formatter)
    error_handler.addFilter(_ErrorAndAboveFilter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(normal_handler)
    root_logger.addHandler(error_handler)
    root_logger.setLevel(level)

    # Uvicorn normally installs its own stderr handlers. Let its messages
    # use the same severity-based stdout/stderr routing as the rest of Noyra.
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(logger_name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(level)


_configure_logging()

logger = logging.getLogger(__name__)

bot = Bot(token=settings.BOT_TOKEN)
dp = build_dispatcher()

polling_task: asyncio.Task | None = None
notification_task: asyncio.Task | None = None
campaign_verification_task: asyncio.Task | None = None
command_registration_task: asyncio.Task | None = None


async def _register_bot_commands_until_success() -> None:
    """Register Telegram commands without making bot startup depend on Telegram availability."""
    commands = [
        BotCommand(command="start", description="Open your Noyra dashboard"),
        BotCommand(command="credits", description="View your credits and daily free allowance"),
        BotCommand(command="purchase", description="Buy Noyra credits"),
        BotCommand(command="referral", description="Get your referral link and rewards"),
        BotCommand(command="gift", description="Gift transferable credits to a friend"),
        BotCommand(command="support", description="Contact Noyra Support"),
    ]
    retry_delay = 15
    while True:
        try:
            await bot.set_my_commands(commands, request_timeout=10)
            logger.info("Telegram bot commands registered successfully")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Telegram command registration failed; bot startup will continue "
                "and registration will retry in %s seconds: %s",
                retry_delay,
                exc,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 300)



@asynccontextmanager
async def lifespan(app: FastAPI):
    global polling_task, notification_task, command_registration_task, campaign_verification_task

    logger.info("Starting Noyra AI...")

    await connect(settings.DATABASE_URL)
    await subscriptions.ensure_schema()
    await ensure_referral_campaign_schema()
    await ensure_community_campaign_schema()
    await cleanup_historical_blocked_users(bot)
    await payment_service.seed_default_methods()
    command_registration_task = asyncio.create_task(
        _register_bot_commands_until_success(),
        name="noyra-telegram-command-registration",
    )

    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            handle_signals=False,
        ),
        name="noyra-telegram-polling",
    )

    logger.info("Noyra AI polling started")
    notification_task = asyncio.create_task(
        notification_worker(bot),
        name="noyra-random-notifications",
    )
    campaign_verification_task = asyncio.create_task(
        verification_worker(bot),
        name="noyra-campaign-verification",
    )

    try:
        yield

    finally:
        logger.info("Stopping Noyra AI...")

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

        if command_registration_task and not command_registration_task.done():
            command_registration_task.cancel()
            try:
                await command_registration_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Telegram command registration task stopped with an error")
        command_registration_task = None

        if notification_task and not notification_task.done():
            notification_task.cancel()
            try:
                await notification_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Notification worker stopped with an error")
        notification_task = None

        if campaign_verification_task and not campaign_verification_task.done():
            campaign_verification_task.cancel()
            try:
                await campaign_verification_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Campaign verification worker stopped with an error")
        campaign_verification_task = None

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

        logger.info("Noyra AI stopped")


app = FastAPI(
    title="Noyra AI",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(api_router)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "service": "noyra-ai",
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
        # We configure all log handlers above so INFO/WARNING go to stdout
        # and ERROR/CRITICAL go to stderr for correct Railway severity.
        log_config=None,
    )


if __name__ == "__main__":
    run()
