from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from ..config import get_settings
from .engagement import ensure_schema
from .handlers import register_handlers

logger = logging.getLogger(__name__)


class OaakethRuntime:
    """Owns only OaakethBot's Bot session, dispatcher and polling task."""

    def __init__(self) -> None:
        self._bot: Bot | None = None
        self._dispatcher: Dispatcher | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._username: str | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def username(self) -> str | None:
        return self._username

    async def start_if_configured(self) -> bool:
        settings = get_settings()
        if not settings.OAAKETH_BOT_ENABLED or not settings.OAAKETH_BOT_TOKEN.strip():
            return False
        await self.reload()
        return self.running

    async def reload(self) -> bool:
        """Validate the token and initialize isolated Oaaketh tables before polling."""
        async with self._lock:
            settings = get_settings()
            token = str(settings.OAAKETH_BOT_TOKEN or "").strip()
            if not settings.OAAKETH_BOT_ENABLED or not token:
                await self._stop_unlocked()
                return False

            candidate = Bot(token=token)
            try:
                identity = await candidate.get_me(request_timeout=10)
                # Database pool is initialized by Noyra before this runtime starts.
                # These tables are Oaaketh-only; no Noyra tables are altered.
                await ensure_schema()
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.warning("Could not close rejected OaakethBot validation session")
                raise RuntimeError(
                    "OaakethBot could not validate its token or initialize its isolated database tables."
                ) from None

            await self._stop_unlocked()
            try:
                await candidate.set_my_commands([
                    BotCommand(command="start", description="OaakethBot help"),
                    BotCommand(command="oaaketh_status", description="Check group bot status"),
                    BotCommand(command="oaaketh_register", description="Register this group (admins)"),
                    BotCommand(command="oaaketh_start", description="Start an engagement session (admins)"),
                    BotCommand(command="oaaketh_end", description="End and verify a session (admins)"),
                    BotCommand(command="setx", description="Set your X username"),
                ])
            except Exception:
                logger.warning("OaakethBot command menu registration failed; commands remain usable")
            dispatcher = Dispatcher()
            register_handlers(dispatcher)
            self._bot = candidate
            self._dispatcher = dispatcher
            self._username = identity.username
            self._task = asyncio.create_task(
                self._poll(candidate, dispatcher),
                name="oaaketh-telegram-polling",
            )
            logger.info("OaakethBot polling task started for @%s", identity.username or "bot")
            return True

    async def _poll(self, bot: Bot, dispatcher: Dispatcher) -> None:
        try:
            await dispatcher.start_polling(bot, handle_signals=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failure in this isolated task must never propagate into Noyra's lifespan.
            logger.exception("OaakethBot polling stopped unexpectedly; Noyra AI remains independent")

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        task, bot = self._task, self._bot
        self._task = None
        self._bot = None
        self._dispatcher = None
        self._username = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("OaakethBot polling task shutdown failed")
        if bot is not None:
            try:
                await bot.session.close()
            except Exception:
                logger.exception("OaakethBot Telegram session could not be closed cleanly")


oaaketh_runtime = OaakethRuntime()
