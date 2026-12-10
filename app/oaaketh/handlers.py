from __future__ import annotations

import asyncio
import html
import json
import logging
import re

from aiogram import Dispatcher, F
from aiogram.enums import ChatType
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from ..config import get_settings
from ..secure_config import set_encrypted_setting
from ..twitter import extract_tweet_links
from . import engagement

logger = logging.getLogger(__name__)


def _groups() -> list[dict]:
    raw = str(get_settings().OAAKETH_GROUPS_JSON or "[]")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        logger.error("[OAAKETH] Encrypted group configuration is invalid JSON.")
        return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _group_config(chat_id: int) -> dict | None:
    for item in _groups():
        try:
            if int(item.get("chat_id")) == int(chat_id) and item.get("enabled", True):
                return item
        except (TypeError, ValueError):
            continue
    return None


def _topic(config: dict, key: str) -> int | None:
    topics = config.get("topics") or {}
    try:
        value = int(topics.get(key))
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _display_name(user) -> str:
    return " ".join(part for part in [user.first_name, user.last_name] if part).strip() or user.username or "Member"


def _looks_like_link_submission(text: str) -> bool:
    return bool(re.search(r"(?:https?://|www\.|\b(?:x\.com|twitter\.com)\b)", text or "", re.IGNORECASE))


async def _delete_feedback_later(bot, chat_id: int, message_id: int) -> None:
    await asyncio.sleep(30)
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        logger.debug("[OAAKETH] Temporary rejection notice %s could not be deleted", message_id, exc_info=True)


async def _reject_link(message: Message, reason: str) -> None:
    try:
        await message.delete()
    except Exception:
        logger.warning("[OAAKETH] Could not delete rejected link message %s", message.message_id, exc_info=True)
    try:
        notice = await message.bot.send_message(
            message.chat.id,
            f"Link not accepted: {reason}",
            message_thread_id=int(message.message_thread_id or 0) or None,
        )
        asyncio.create_task(_delete_feedback_later(message.bot, message.chat.id, notice.message_id))
    except Exception:
        logger.exception("[OAAKETH] Could not send temporary link rejection notice")


def _is_group(message: Message) -> bool:
    return message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}


def _action_keyboard(
    kind: str, action_id: int, url: str, done_count: int = 0,
    *, done_clicked: bool = False,
) -> InlineKeyboardMarkup:
    label = "Like" if kind == "like" else "Repost"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, url=url, style="success"),
        InlineKeyboardButton(
            text=f"Done {int(done_count)}",
            callback_data=f"oaaketh:done:{action_id}",
            style="primary" if done_clicked else "success",
        ),
    ]])


async def cmd_start(message: Message) -> None:
    # Oaak.eth's private /start is the control-panel entry point.
    # Keep group invocations and non-admin DMs silent.
    if (
        message.chat.type != ChatType.PRIVATE
        or not message.from_user
        or not _is_super_admin(message.from_user.id)
    ):
        return
    await _show_admin_panel(message)


async def collect_links(message: Message) -> None:
    text = message.text or message.caption or ""
    if not _is_group(message) or not message.from_user or not text:
        return
    config = _group_config(message.chat.id)
    if not config:
        return
    await engagement.sync_configured_group(message.chat.id, str(config.get("title") or message.chat.title or ""))
    thread_id = int(message.message_thread_id or 0)
    user = message.from_user
    display_name = _display_name(user)

    daily_topic = _topic(config, "daily")
    likes_topic = _topic(config, "likes")
    reposts_topic = _topic(config, "reposts")
    follow_topic = _topic(config, "follow")

    if daily_topic and thread_id == daily_topic:
        links = extract_tweet_links(text)
        if not links:
            if _looks_like_link_submission(text):
                await _reject_link(message, "Send a valid X post link in the format x.com/username/status/ID.")
            return
        saved = 0
        for link in links:
            try:
                inserted, _ = await engagement.add_submission(
                    message.chat.id, user.id, link, user.username, display_name
                )
                saved += int(inserted)
            except ValueError as exc:
                await _reject_link(message, str(exc))
                return
        if saved:
            await message.reply(f"Saved {saved} Daily Engage post(s). Submissions close five minutes after session opening.")
        return

    kind = None
    if likes_topic and thread_id == likes_topic:
        kind = "like"
    elif reposts_topic and thread_id == reposts_topic:
        kind = "repost"

    if kind:
        links = extract_tweet_links(text, include_duplicates=True)
        if not links:
            if _looks_like_link_submission(text):
                await _reject_link(message, "That doesn't look like a valid X post link. Use x.com/username/status/ID.")
            return
        if len(links) > 1:
            await _reject_link(message, "Please send one X post link per message in this topic.")
            return
        try:
            action_id, _ = await engagement.add_link_action(
                message.chat.id, thread_id, kind, user.id, user.username, links[0], display_name
            )
        except ValueError as exc:
            await _reject_link(message, str(exc))
            return
        try:
            await message.delete()
        except Exception:
            await engagement.remove_action_link(action_id)
            await message.bot.send_message(
                message.chat.id,
                "I couldn't remove your original message, so the link was not published. Please check my Delete Messages permission and try again.",
                message_thread_id=thread_id,
            )
            return
        parsed = engagement.parse_tweet_url(links[0])
        try:
            await message.bot.send_message(
                message.chat.id,
                (
                    f'{"Repost" if kind == "repost" else "Like"} '
                    f'<a href="{html.escape(parsed.url, quote=True)}">'
                    f'@{html.escape(parsed.username)}</a> tweet :'
                ),
                message_thread_id=thread_id,
                reply_markup=_action_keyboard(kind, action_id, parsed.url),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            await engagement.remove_action_link(action_id)
            logger.exception("[OAAKETH] Could not publish action link %s", action_id)
            await message.bot.send_message(
                message.chat.id,
                "I could not publish that task. Please send the link again in a moment.",
                message_thread_id=thread_id,
            )
        return

    if follow_topic and thread_id == follow_topic:
        profile = engagement.parse_profile_url(text.strip())
        if not profile:
            if _looks_like_link_submission(text):
                await _reject_link(message, "Send a valid X profile link, for example x.com/username.")
            return
        try:
            await engagement.add_follow_profile(
                message.chat.id, thread_id, user.id, user.username,
                display_name, text.strip(),
            )
        except ValueError as exc:
            await _reject_link(message, str(exc))
            return
        await message.reply(
            f"@{profile} shared their X profile: https://x.com/{profile}\n"
            "Following is voluntary. No follow checks or completion counts are used."
        )


async def session_done(call: CallbackQuery) -> None:
    if not call.data or not call.from_user or not call.message:
        return
    try:
        session_id = int(call.data.rsplit(":", 1)[1])
        inserted = await engagement.record_session_done(
            session_id, call.message.chat.id, call.from_user.id
        )
    except ValueError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("[OAAKETH] Could not record Daily Engage confirmation")
        await call.answer("Couldn't save your confirmation. Please try again.", show_alert=True)
        return
    await call.answer("DONE confirmation recorded." if inserted else "Your DONE confirmation was already recorded.")


async def action_done(call: CallbackQuery) -> None:
    if not call.data or not call.from_user:
        return
    try:
        action_id = int(call.data.rsplit(":", 1)[1])
        inserted, count, kind, url = await engagement.mark_action_done(
            action_id, call.from_user.id, call.message.chat.id
        )
    except (ValueError, TypeError) as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("[OAAKETH] Could not record action completion")
        await call.answer("Couldn't save your completion. Please try again.", show_alert=True)
        return
    try:
        await call.message.edit_reply_markup(
            reply_markup=_action_keyboard(kind, action_id, url, count, done_clicked=True)
        )
    except Exception:
        logger.exception("[OAAKETH] Could not refresh Done counter for action %s", action_id)
    if not inserted:
        await call.answer(f"Already counted. This tweet has {count} Done.")
        return
    await call.answer(f"Done recorded. This tweet has {count} Done.")



_ADMIN_PENDING: dict[int, str] = {}


def _is_super_admin(user_id: int) -> bool:
    return int(user_id) in get_settings().super_admin_ids


def _admin_keyboard(active: str | None = None) -> InlineKeyboardMarkup:
    actions = [
        ("add", "Add / Update Group"),
        ("list", "View Configured Groups"),
        ("remove", "Remove Group"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=label,
            callback_data=f"oaaketh:admin:{action}",
            style="primary" if active == action else "success",
        )]
        for action, label in actions
    ])


async def _show_admin_panel(target) -> None:
    settings = get_settings()
    groups = _groups()
    token_configured = bool(str(settings.OAAKETH_BOT_TOKEN or "").strip())
    enabled = bool(settings.OAAKETH_BOT_ENABLED)
    try:
        identity = await target.bot.get_me()
        username = identity.username or "Unavailable"
    except Exception:
        username = "Unavailable"
    body = (
        "<b>𝗢𝗮𝗮𝗸.𝗲𝘁𝗵 Control Panel</b>\n\n"
        f"<b>Bot:</b> @{html.escape(username)}\n"
        f"<b>Configured groups:</b> {len(groups)}\n"
        f"<b>Bot token:</b> {'Saved securely' if token_configured else 'Not configured'}\n"
        "<b>Storage:</b> Neon runtime config · AES-256-GCM encrypted\n"
        f"<b>Configured mode:</b> {'ENABLED' if enabled else 'DISABLED'}\n"
        "<b>Runtime:</b> RUNNING\n"
        "<b>Daily UTC:</b> 08:00–11:30 · 12:30–18:00 · 19:00–05:00\n"
        "<b>Daily submission window:</b> First 5 minutes\n"
        "<b>Likes / Reposts / Follow:</b> Always open\n\n"
        "Manage Oaak.eth groups and forum topics here. Settings are encrypted."
    )
    await target.answer(body, parse_mode="HTML", reply_markup=_admin_keyboard())


async def admin_callbacks(call: CallbackQuery) -> None:
    if not call.from_user or not _is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    data = call.data or ""
    if data == "oaaketh:admin:home":
        await _show_admin_panel(call.message)
    elif data == "oaaketh:admin:add":
        await call.message.edit_reply_markup(reply_markup=_admin_keyboard("add"))
        _ADMIN_PENDING[call.from_user.id] = "add"
        await call.message.answer(
            "<b>Add / Update Oaak.eth Group</b>\n\n"
            "Send one line in this exact format:\n"
            "<code>GROUP_ID | GROUP_TITLE | DAILY_TOPIC_ID | LIKES_TOPIC_ID | REPOSTS_TOPIC_ID | FOLLOW_TOPIC_ID | WARNING_BAN_TOPIC_ID | APPROVED_DONE_TOPIC_ID</code>\n\n"
            "Example (fictional IDs):\n"
            "<code>-1001234567890 | Oaak Community | 12 | 15 | 18 | 21 | 24 | 27</code>\n\n"
            "All six topic IDs are required and must be positive.\n"
            "Make sure Oaak.eth is an admin with Manage Topics, Delete Messages, Restrict Members and Ban Members permissions.\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML",
        )
    elif data == "oaaketh:admin:remove":
        await call.message.edit_reply_markup(reply_markup=_admin_keyboard("remove"))
        _ADMIN_PENDING[call.from_user.id] = "remove"
        await call.message.answer("Send the numeric group ID to remove, or /cancel.")
    elif data == "oaaketh:admin:list":
        await call.message.edit_reply_markup(reply_markup=_admin_keyboard("list"))
        groups = _groups()
        if not groups:
            await call.message.answer("No groups configured yet.", reply_markup=_admin_keyboard("list"))
        else:
            lines = ["<b>Configured Oaak.eth groups</b>"]
            for item in groups:
                topics = item.get("topics") or {}
                lines.append(
                    f"\n<b>{html.escape(str(item.get('title') or 'Group'))}</b> "
                    f"<code>{html.escape(str(item.get('chat_id', '')))}</code>\n"
                    f"Daily: <code>{topics.get('daily', 0)}</code> · "
                    f"Likes: <code>{topics.get('likes', 0)}</code> · "
                    f"Reposts: <code>{topics.get('reposts', 0)}</code> · "
                    f"Follow: <code>{topics.get('follow', 0)}</code> · "
                    f"Warning/Ban: <code>{topics.get('warning_ban', 0)}</code> · "
                    f"Approved Done: <code>{topics.get('approved_done', 0)}</code>"
                )
            await call.message.answer("\n".join(lines), parse_mode="HTML", reply_markup=_admin_keyboard())
    await call.answer()


async def admin_input(message: Message) -> None:
    if not message.from_user or message.chat.type != ChatType.PRIVATE:
        return
    user_id = message.from_user.id
    action = _ADMIN_PENDING.get(user_id)
    if not action:
        return
    if not _is_super_admin(user_id):
        _ADMIN_PENDING.pop(user_id, None)
        return
    raw = (message.text or "").strip()
    if raw.lower() == "/cancel":
        _ADMIN_PENDING.pop(user_id, None)
        await message.answer("Cancelled.", reply_markup=_admin_keyboard())
        return
    try:
        current = _groups()
        if action == "add":
            parts = [part.strip() for part in raw.split("|")]
            if len(parts) != 8:
                raise ValueError("Send exactly eight fields separated by |.")
            chat_id = int(parts[0])
            title = parts[1][:255]
            daily, likes, reposts, follow, warning_ban, approved_done = [int(value or "0") for value in parts[2:]]
            if chat_id >= 0:
                raise ValueError("The group ID must be negative (usually starts with -100).")
            if min(daily, likes, reposts, follow, warning_ban, approved_done) <= 0:
                raise ValueError("All six topic IDs are required and must be positive.")
            if not title:
                raise ValueError("Please include a group title.")
            config = {
                "chat_id": chat_id, "title": title, "enabled": True,
                "topics": {
                    "daily": daily, "likes": likes, "reposts": reposts, "follow": follow,
                    "warning_ban": warning_ban, "approved_done": approved_done,
                },
            }
            current = [item for item in current if int(item.get("chat_id", 0)) != chat_id]
            current.append(config)
            notice = f"Group <code>{chat_id}</code> saved with all six topic settings."
        else:
            chat_id = int(raw)
            before = len(current)
            current = [item for item in current if int(item.get("chat_id", 0)) != chat_id]
            if len(current) == before:
                raise ValueError("That group ID is not configured.")
            notice = f"Group <code>{chat_id}</code> removed."
        await set_encrypted_setting("OAAKETH_GROUPS_JSON", json.dumps(current, separators=(",", ":")))
    except (TypeError, ValueError) as exc:
        await message.answer(f"Could not save group settings: {html.escape(str(exc))}. Try again or /cancel.")
        return
    except Exception:
        logger.exception("[OAAKETH] Could not save encrypted group configuration")
        _ADMIN_PENDING.pop(user_id, None)
        await message.answer("Could not save the encrypted settings. Please try again later.")
        return
    _ADMIN_PENDING.pop(user_id, None)
    await message.answer(notice, parse_mode="HTML", reply_markup=_admin_keyboard())


def register_handlers(dispatcher: Dispatcher) -> None:
    dispatcher.message.register(cmd_start, F.text.regexp(r"^/start(?:@\w+)?(?:\s|$)"))
    dispatcher.message.register(admin_input, F.chat.type == ChatType.PRIVATE, F.text)
    dispatcher.message.register(collect_links, F.text | F.caption)
    dispatcher.callback_query.register(admin_callbacks, F.data.startswith("oaaketh:admin:"))
    dispatcher.callback_query.register(action_done, F.data.startswith("oaaketh:done:"))
    dispatcher.callback_query.register(session_done, F.data.startswith("oaaketh:sessiondone:"))
