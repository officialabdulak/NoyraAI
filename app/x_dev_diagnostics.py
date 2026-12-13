from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .config import get_settings
from .secure_config import set_encrypted_setting

logger = logging.getLogger(__name__)

admin_router = Router()
_pending_token_admins: set[int] = set()


def _is_super_admin(user_id: int) -> bool:
    return int(user_id) in get_settings().super_admin_ids


def _main_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Cancel", callback_data="xdev_admin:cancel"),
    ]])


@admin_router.message(Command("xdevtoken"))
async def begin_xdev_token_setup(message: Message) -> None:
    if not message.from_user or not _is_super_admin(message.from_user.id):
        return
    if message.chat.type != "private":
        await message.answer("Use this command in your private Noyra chat.")
        return
    _pending_token_admins.add(int(message.from_user.id))
    await message.answer(
        "<b>Developer Diagnostics Bot Token</b>\n\n"
        "Send the new Telegram bot token. It will be validated with Telegram "
        "and encrypted in the existing Neon runtime configuration.\n\n"
        "The token will not be logged. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )


@admin_router.message(F.text)
async def receive_xdev_token(message: Message) -> None:
    if not message.from_user:
        return
    user_id = int(message.from_user.id)
    if user_id not in _pending_token_admins:
        return
    if not _is_super_admin(user_id) or message.chat.type != "private":
        _pending_token_admins.discard(user_id)
        return

    raw = (message.text or "").strip()
    if raw.lower() == "/cancel":
        _pending_token_admins.discard(user_id)
        await message.answer("Developer diagnostics bot setup cancelled.")
        return
    if len(raw) < 30 or len(raw) > 256 or ":" not in raw:
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer("That token format looks invalid. Send it again or /cancel.")
        return

    try:
        await x_dev_diagnostics_runtime.replace_token(raw)
    except Exception:
        logger.exception("[XDEV] Token validation or secure save failed; token value was not logged.")
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(
            "Telegram could not validate or securely save that token. "
            "The previous diagnostics bot configuration was left unchanged."
        )
        return

    _pending_token_admins.discard(user_id)
    try:
        await message.delete()
    except Exception:
        pass
    await message.answer(
        "<b>Developer diagnostics bot token saved.</b>\n\n"
        "Telegram validated the token and it was encrypted in Neon. "
        "No Railway variable or new database is required.",
        parse_mode=ParseMode.HTML,
    )


@admin_router.callback_query(F.data == "xdev_admin:cancel")
async def cancel_xdev_token_setup(call: CallbackQuery) -> None:
    if call.from_user and _is_super_admin(call.from_user.id):
        _pending_token_admins.discard(int(call.from_user.id))
    await call.answer("Cancelled.", show_alert=False)


class XDeveloperDiagnosticsRuntime:
    """Owns a separate Super Admin-only Telegram bot and polling task."""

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
        token = str(get_settings().X_DEV_DIAGNOSTICS_BOT_TOKEN or "").strip()
        if not token:
            return False
        await self.reload()
        return self.running

    async def replace_token(self, token: str) -> bool:
        normalized = str(token or "").strip()
        if not normalized or normalized == "0" or len(normalized) > 256:
            raise ValueError("A valid Telegram bot token is required.")
        async with self._lock:
            candidate = Bot(token=normalized)
            try:
                identity = await candidate.get_me(request_timeout=10)
            except Exception:
                await candidate.session.close()
                raise RuntimeError("Telegram could not validate the replacement bot token.") from None

            try:
                await set_encrypted_setting("X_DEV_DIAGNOSTICS_BOT_TOKEN", normalized)
            except Exception:
                await candidate.session.close()
                raise RuntimeError("The bot token was validated but could not be saved securely.") from None

            return await self._activate_unlocked(candidate, identity)

    async def reload(self) -> bool:
        async with self._lock:
            token = str(get_settings().X_DEV_DIAGNOSTICS_BOT_TOKEN or "").strip()
            if not token:
                await self._stop_unlocked()
                return False
            candidate = Bot(token=token)
            try:
                identity = await candidate.get_me(request_timeout=10)
            except Exception:
                await candidate.session.close()
                logger.exception("[XDEV] Saved diagnostics bot token could not be validated.")
                return False
            return await self._activate_unlocked(candidate, identity)

    async def _activate_unlocked(self, candidate: Bot, identity: Any) -> bool:
        await self._stop_unlocked()
        dispatcher = Dispatcher()
        router = Router()
        self._register_handlers(router)
        dispatcher.include_router(router)
        try:
            await candidate.delete_webhook(drop_pending_updates=False)
            await candidate.set_my_commands([])
        except Exception:
            logger.exception("[XDEV] Diagnostics bot setup was incomplete; polling will still start.")
        self._bot = candidate
        self._dispatcher = dispatcher
        self._username = identity.username
        self._task = asyncio.create_task(
            self._poll(candidate, dispatcher),
            name="noyra-x-developer-diagnostics-polling",
        )
        logger.info("[XDEV] Developer diagnostics bot started as @%s", identity.username or "unknown")
        return True

    def _register_handlers(self, router: Router) -> None:
        @router.message(CommandStart())
        async def start(message: Message) -> None:
            if not message.from_user or not _is_super_admin(message.from_user.id):
                await message.answer("This developer testing bot is restricted.")
                return
            if message.chat.type != "private":
                await message.answer("Open this bot in a private chat.")
                return
            await message.answer(
                "<b>Noyra Developer Diagnostics</b>\n\n"
                "Super Admin access only. This isolated bot currently provides "
                "configuration and service diagnostics. No account credentials "
                "or X sessions are collected here.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="System Status", callback_data="xdev:status")],
                    [InlineKeyboardButton(text="API Configuration", callback_data="xdev:api")],
                ]),
            )

        @router.callback_query(F.data.in_({"xdev:status", "xdev:api"}))
        async def status(call: CallbackQuery) -> None:
            if not call.from_user or not _is_super_admin(call.from_user.id):
                await call.answer("Super Admin access required.", show_alert=True)
                return
            if call.data == "xdev:api":
                settings = get_settings()
                configured = bool(str(settings.TWITTERAPI_IO_API_KEY or "").strip())
                body = (
                    "<b>TwitterAPI.io Configuration</b>\n\n"
                    f"API key: <b>{'Configured' if configured else 'Missing'}</b>\n"
                    f"Base URL: <code>{settings.TWITTERAPI_IO_BASE_URL}</code>\n"
                    "Write endpoints: <b>Disabled</b>\n"
                    "Account credentials and session storage: <b>Not enabled</b>\n\n"
                    "A read-only API endpoint check will be added after its exact "
                    "provider documentation and permitted test scope are confirmed."
                )
            else:
                body = (
                    "<b>Developer Diagnostics Status</b>\n\n"
                    f"Bot: <b>RUNNING · @{self._username or 'unknown'}</b>\n"
                    "Access: <b>Super Admin only</b>\n"
                    "Database: <b>Existing Neon connection</b>\n"
                    "Credential collection: <b>Disabled</b>\n"
                    "Engagement actions: <b>Disabled</b>"
                )
            await call.message.edit_text(
                body,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Back", callback_data="xdev:home")],
                ]),
            )
            await call.answer()

        @router.callback_query(F.data == "xdev:home")
        async def home(call: CallbackQuery) -> None:
            if not call.from_user or not _is_super_admin(call.from_user.id):
                await call.answer("Super Admin access required.", show_alert=True)
                return
            await call.message.edit_text(
                "<b>Noyra Developer Diagnostics</b>\n\n"
                "Super Admin access only. Select a diagnostics section.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="System Status", callback_data="xdev:status")],
                    [InlineKeyboardButton(text="API Configuration", callback_data="xdev:api")],
                ]),
            )
            await call.answer()

    async def _poll(self, bot: Bot, dispatcher: Dispatcher) -> None:
        delay = 2
        while True:
            try:
                await dispatcher.start_polling(
                    bot,
                    handle_signals=False,
                    close_bot_session=False,
                    allowed_updates=dispatcher.resolve_used_update_types(),
                )
                logger.warning("[XDEV] Polling stopped unexpectedly; retrying in %s seconds.", delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[XDEV] Polling failed; retrying in %s seconds.", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        task, bot = self._task, self._bot
        self._task = None
        self._bot = None
        self._dispatcher = None
        self._username = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("[XDEV] Diagnostics polling task stopped with an error.")
        if bot:
            try:
                await bot.session.close()
            except Exception:
                logger.exception("[XDEV] Could not close diagnostics bot session.")


x_dev_diagnostics_runtime = XDeveloperDiagnosticsRuntime()
