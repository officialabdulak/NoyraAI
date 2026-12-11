from __future__ import annotations

import asyncio
import html
import json
import logging

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import CommandStart
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..config import get_settings
from ..twitter import extract_tweet_links
from . import engagement

logger = logging.getLogger(__name__)


def _configured_groups() -> list[dict]:
    try:
        value = json.loads(str(get_settings().OAAKETH_GROUPS_JSON or "[]"))
    except (TypeError, ValueError):
        logger.error("[OAAKETH VIP] Group configuration is invalid JSON.")
        return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


async def _set_vip_tag(telegram_id: int, tag: str) -> tuple[int, list[str]]:
    """Apply or clear the Telegram member tag through Oaak.eth in every enabled group."""
    settings = get_settings()
    token = str(settings.OAAKETH_BOT_TOKEN or "").strip()
    if not settings.OAAKETH_BOT_ENABLED or not token:
        return 0, ["Oaak.eth bot is not enabled or its token is missing."]

    groups = []
    for item in _configured_groups():
        if not item.get("enabled", True):
            continue
        try:
            chat_id = int(item.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if chat_id:
            groups.append((chat_id, str(item.get("title") or chat_id)))

    if not groups:
        return 0, ["No enabled Oaak.eth groups are configured."]

    applied = 0
    errors: list[str] = []
    endpoint = f"https://api.telegram.org/bot{token}/setChatMemberTag"
    async with httpx.AsyncClient(timeout=15) as client:
        for chat_id, title in groups:
            try:
                response = await client.post(
                    endpoint,
                    json={"chat_id": chat_id, "user_id": int(telegram_id), "tag": tag},
                )
                payload = response.json()
                if response.is_success and payload.get("ok") is True:
                    applied += 1
                else:
                    errors.append(f"{title}: {str(payload.get('description') or 'Telegram rejected the member tag.')[:180]}")
            except Exception as exc:
                logger.warning(
                    "[OAAKETH VIP] Could not %s tag for user %s in group %s: %s",
                    "apply" if tag else "clear", telegram_id, chat_id, exc,
                )
                errors.append(f"{title}: Telegram request failed.")
    if errors:
        logger.warning(
            "[OAAKETH VIP] Member tag %r for user %s succeeded in %s/%s group(s): %s",
            tag, telegram_id, applied, len(groups), "; ".join(errors),
        )
    else:
        logger.info(
            "[OAAKETH VIP] Member tag %r applied for user %s in %s group(s)",
            tag, telegram_id, applied,
        )
    return applied, errors


_VIP_PENDING: set[int] = set()


def _vip_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Manage VIPs", callback_data="oaakethvip:manage"),
    ]])


def _vip_members_keyboard(vips: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(style="success", text="Add VIP", callback_data="oaakethvip:add")]]
    for item in vips:
        label = str(item.get("telegram_username") or item.get("display_name") or item["telegram_id"])
        rows.append([InlineKeyboardButton(
            text=f"Remove {label}"[:60],
            callback_data=f"oaakethvip:remove:{int(item['telegram_id'])}",
        )])
    rows.append([InlineKeyboardButton(style="success", text="Back", callback_data="oaakethvip:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _vip_members_text(vips: list[dict]) -> str:
    lines = ["<b>VIP Members</b>", "", f"Active: <b>{len(vips)}/15</b>"]
    for item in vips:
        label = str(item.get("telegram_username") or item.get("display_name") or "VIP")
        lines.append(f"· {html.escape(label)} — <code>{int(item['telegram_id'])}</code>")
    if not vips:
        lines.append("No VIP members activated yet.")
    return "\n".join(lines)


async def _vip_start(message: Message) -> None:
    if (
        message.chat.type != ChatType.PRIVATE
        or not message.from_user
        or int(message.from_user.id) not in get_settings().super_admin_ids
    ):
        return
    _VIP_PENDING.discard(int(message.from_user.id))
    count = await engagement.count_oaaketh_vips()
    await message.answer(
        f"<b>VIP Bot Control Panel</b>\n\nActive VIPs: <b>{count}/15</b>",
        parse_mode="HTML",
        reply_markup=_vip_home_keyboard(),
    )


async def _vip_admin_callbacks(call: CallbackQuery) -> None:
    if not call.from_user or int(call.from_user.id) not in get_settings().super_admin_ids:
        await call.answer()
        return
    data = call.data or ""
    if data in {"oaakethvip:home", "oaakethvip:manage"}:
        _VIP_PENDING.discard(int(call.from_user.id))
        vips = await engagement.list_oaaketh_vips()
        if data.endswith(":home"):
            await call.message.edit_text(
                f"<b>VIP Bot Control Panel</b>\n\nActive VIPs: <b>{len(vips)}/15</b>",
                parse_mode="HTML", reply_markup=_vip_home_keyboard(),
            )
        else:
            await call.message.edit_text(
                _vip_members_text(vips), parse_mode="HTML",
                reply_markup=_vip_members_keyboard(vips),
            )
    elif data == "oaakethvip:add":
        _VIP_PENDING.add(int(call.from_user.id))
        await call.message.edit_text(
            "<b>Activate VIP</b>\n\nSend the person's Telegram numeric user ID. Only you can activate accounts, up to 15 VIPs.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="Back", callback_data="oaakethvip:manage"),
            ]]),
        )
    elif data.startswith("oaakethvip:remove:"):
        target_id = int(data.rsplit(":", 1)[1])
        removed = await engagement.remove_oaaketh_vip(target_id, int(call.from_user.id))
        tag_note = ""
        if removed:
            cleared, errors = await _set_vip_tag(target_id, "")
            tag_note = (
                f"\nTelegram tag cleared in {cleared} group(s)."
                if not errors else
                "\nVIP access was removed, but the Telegram tag could not be cleared everywhere. Check Oaak.eth Manage Tags permission."
            )
        vips = await engagement.list_oaaketh_vips()
        await call.message.edit_text(
            ("VIP access removed." + tag_note + "\n\n" if removed else "That account is not an active VIP.\n\n") + _vip_members_text(vips),
            parse_mode="HTML", reply_markup=_vip_members_keyboard(vips),
        )
    await call.answer()


async def _vip_admin_input(message: Message) -> None:
    if (
        not message.from_user
        or message.chat.type != ChatType.PRIVATE
        or int(message.from_user.id) not in get_settings().super_admin_ids
        or int(message.from_user.id) not in _VIP_PENDING
    ):
        return
    try:
        target_id = int((message.text or "").strip())
        if target_id <= 0:
            raise ValueError("Send a valid Telegram user ID.")
        await engagement.add_oaaketh_vip(
            target_id, int(message.from_user.id),
        )
    except (TypeError, ValueError) as exc:
        await message.answer(str(exc))
        return
    except Exception:
        logger.exception("[OAAKETH VIP] Super Admin could not activate VIP %s", (message.text or "").strip())
        await message.answer("VIP activation failed. Please try again.")
        return
    _VIP_PENDING.discard(int(message.from_user.id))
    applied, tag_errors = await _set_vip_tag(target_id, "VIP")
    try:
        await message.delete()
    except Exception:
        logger.debug("[OAAKETH VIP] Could not delete Super Admin VIP ID message", exc_info=True)
    vips = await engagement.list_oaaketh_vips()
    tag_note = (
        f"\nVIP tag applied in {applied} group(s)."
        if not tag_errors else
        "\nVIP activated, but the group tag could not be applied everywhere. Make sure Oaak.eth is an admin with Manage Tags permission and the user is in the group."
    )
    await message.answer(
        f"VIP activated.{tag_note}\n\n{_vip_members_text(vips)}",
        parse_mode="HTML",
        reply_markup=_vip_members_keyboard(vips),
    )


async def _capture_vip_link(message: Message) -> None:
    if (
        message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}
        or not message.from_user
        or message.from_user.is_bot
    ):
        return
    user = message.from_user
    if not await engagement.is_oaaketh_vip(int(user.id)):
        return

    group = next(
        (
            item for item in _configured_groups()
            if item.get("enabled", True) and int(item.get("chat_id", 0) or 0) == int(message.chat.id)
        ),
        None,
    )
    if not group:
        return
    try:
        daily_topic_id = int((group.get("topics") or {}).get("daily") or 0)
    except (TypeError, ValueError):
        daily_topic_id = 0
    if daily_topic_id <= 0:
        return

    text = message.text or message.caption or ""
    links = extract_tweet_links(text)
    if not links:
        return
    if len(links) != 1:
        await message.reply("Please send one X post link at a time.")
        return

    try:
        submission_id = await engagement.add_oaaketh_vip_submission(
            int(message.chat.id), int(user.id), links[0],
        )
    except ValueError as exc:
        await message.reply(str(exc))
        return
    except Exception:
        logger.exception("[OAAKETH VIP] Could not record VIP link from %s", user.id)
        await message.reply("The VIP link could not be saved. Please try again.")
        return

    try:
        await message.delete()
    except Exception:
        await engagement.remove_oaaketh_vip_submission(submission_id)
        logger.exception(
            "[OAAKETH VIP] Could not delete original VIP link message %s in %s",
            message.message_id, message.chat.id,
        )
        await message.bot.send_message(
            message.chat.id,
            "I couldn't remove the original link, so it was not added to checking. Please check my Delete Messages permission.",
            message_thread_id=message.message_thread_id,
        )
        return

    display_name = " ".join(
        part for part in (user.first_name, user.last_name) if part
    ).strip() or (f"@{user.username}" if user.username else str(user.id))
    safe_name = html.escape(display_name)
    safe_url = html.escape(links[0], quote=True)
    try:
        await message.bot.send_message(
            int(message.chat.id),
            f'<b>VIP</b> · <a href="tg://user?id={int(user.id)}">{safe_name}</a>\n{safe_url}',
            message_thread_id=daily_topic_id,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception(
            "[OAAKETH VIP] Link %s was recorded but its VIP-tagged notice could not be published",
            submission_id,
        )


def register_vip_handlers(dispatcher: Dispatcher) -> None:
    dispatcher.message.register(_vip_start, CommandStart())
    dispatcher.message.register(_vip_admin_input, F.chat.type == ChatType.PRIVATE, F.text)
    dispatcher.callback_query.register(_vip_admin_callbacks, F.data.startswith("oaakethvip:"))
    dispatcher.message.register(
        _capture_vip_link,
        F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
        F.text | F.caption,
    )


class OaakethVipRuntime:
    """Owns the independent VIP Bot session and polling task."""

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
        token = str(get_settings().OAAKETH_VIP_BOT_TOKEN or "").strip()
        if not token:
            return False
        await self.reload()
        return self.running

    async def _activate_unlocked(self, candidate: Bot, identity) -> bool:
        await self._stop_unlocked()
        try:
            await candidate.set_my_commands([
                BotCommand(command="start", description="Open VIP Bot"),
            ])
            await candidate.delete_webhook(drop_pending_updates=False)
        except Exception:
            logger.exception("[OAAKETH VIP] Command or webhook setup was incomplete")
        dispatcher = Dispatcher()
        register_vip_handlers(dispatcher)
        self._bot = candidate
        self._dispatcher = dispatcher
        self._username = identity.username
        self._task = asyncio.create_task(
            self._poll(candidate, dispatcher), name="oaaketh-vip-telegram-polling",
        )
        logger.info("[OAAKETH VIP] Polling started for @%s", identity.username or "VIP Bot")
        return True

    async def reload(self) -> bool:
        async with self._lock:
            token = str(get_settings().OAAKETH_VIP_BOT_TOKEN or "").strip()
            if not token:
                await self._stop_unlocked()
                return False
            candidate = Bot(token=token)
            try:
                identity = await candidate.get_me(request_timeout=10)
                await engagement.ensure_schema()
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.debug("[OAAKETH VIP] Could not close invalid bot session", exc_info=True)
                raise RuntimeError("VIP Bot token could not be validated or its database tables could not be initialized.") from None
            return await self._activate_unlocked(candidate, identity)

    async def replace_token(self, token: str) -> str:
        normalized = str(token or "").strip()
        if not normalized or normalized == "0" or len(normalized) > 256:
            raise ValueError("Send a valid Telegram bot token.")
        settings = get_settings()
        if normalized in {settings.BOT_TOKEN.strip(), settings.OAAKETH_BOT_TOKEN.strip()}:
            raise ValueError("VIP Bot must use its own separate Telegram bot token.")
        async with self._lock:
            candidate = Bot(token=normalized)
            try:
                identity = await candidate.get_me(request_timeout=10)
                await engagement.ensure_schema()
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.debug("[OAAKETH VIP] Could not close rejected token session", exc_info=True)
                raise ValueError("Telegram could not validate this VIP Bot token. The saved token was left unchanged.") from None
            try:
                from ..secure_config import set_encrypted_setting
                await set_encrypted_setting("OAAKETH_VIP_BOT_TOKEN", normalized)
            except Exception:
                await candidate.session.close()
                raise RuntimeError("VIP Bot token was valid but could not be saved encrypted. The previous configuration was left unchanged.") from None
            await self._activate_unlocked(candidate, identity)
            return str(identity.username or "VIP Bot")

    async def test_connection(self) -> str:
        async with self._lock:
            if self._bot is not None and self.running:
                identity = await self._bot.get_me(request_timeout=10)
                self._username = identity.username
                return str(identity.username or "VIP Bot")
            token = str(get_settings().OAAKETH_VIP_BOT_TOKEN or "").strip()
            if not token:
                raise RuntimeError("VIP Bot token is not configured yet.")
            candidate = Bot(token=token)
            try:
                identity = await candidate.get_me(request_timeout=10)
                await engagement.ensure_schema()
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.debug("[OAAKETH VIP] Could not close failed test session", exc_info=True)
                raise RuntimeError("VIP Bot connection test failed. Check the saved token and Telegram connection.") from None
            await self._activate_unlocked(candidate, identity)
            return str(identity.username or "VIP Bot")

    async def _poll(self, bot: Bot, dispatcher: Dispatcher) -> None:
        retry_delay = 2
        while True:
            try:
                await dispatcher.start_polling(
                    bot, handle_signals=False, close_bot_session=False,
                    allowed_updates=dispatcher.resolve_used_update_types(),
                )
                logger.warning("[OAAKETH VIP] Polling returned; retrying in %s seconds", retry_delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[OAAKETH VIP] Polling failed; retrying in %s seconds", retry_delay)
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)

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
                logger.exception("[OAAKETH VIP] Polling task shutdown failed")
        if bot is not None:
            try:
                await bot.session.close()
            except Exception:
                logger.exception("[OAAKETH VIP] Telegram session could not be closed cleanly")


oaaketh_vip_runtime = OaakethVipRuntime()
