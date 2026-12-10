from __future__ import annotations

import json
import logging

from aiogram import Dispatcher, F
from aiogram.enums import ChatType
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from ..config import get_settings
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


def _is_group(message: Message) -> bool:
    return message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}


def _action_keyboard(kind: str, action_id: int, url: str) -> InlineKeyboardMarkup:
    label = "Like" if kind == "like" else "Repost"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, url=url),
        InlineKeyboardButton(text="Done", callback_data=f"oaaketh:done:{action_id}"),
    ]])


async def cmd_start(message: Message) -> None:
    await message.answer(
        "𝗢𝗮𝗮𝗸.𝗲𝘁𝗵 is ready.\n\n"
        "Daily Engage, Likes, Reposts and Follow are managed automatically. "
        "Use the configured group topics to participate."
    )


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
            return
        saved = 0
        for link in links:
            try:
                inserted, _ = await engagement.add_submission(
                    message.chat.id, user.id, link, user.username, display_name
                )
                saved += int(inserted)
            except ValueError as exc:
                await message.reply(str(exc))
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
        links = extract_tweet_links(text)
        if not links:
            return
        if len(links) > 1:
            await message.reply("Please send one X post link per message in this topic.")
            return
        try:
            action_id, _ = await engagement.add_link_action(
                message.chat.id, thread_id, kind, user.id, user.username, links[0], display_name
            )
        except ValueError as exc:
            await message.reply(str(exc))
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
                f"@{parsed.username} shared a {kind} task:\n{parsed.url}",
                message_thread_id=thread_id,
                reply_markup=_action_keyboard(kind, action_id, parsed.url),
                disable_web_page_preview=False,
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
            return
        try:
            await engagement.add_follow_profile(
                message.chat.id, thread_id, user.id, user.username,
                display_name, text.strip(),
            )
        except ValueError as exc:
            await message.reply(str(exc))
            return
        await message.reply(
            f"@{profile} shared their X profile: https://x.com/{profile}\n"
            "Following is voluntary. No follow checks or completion counts are used."
        )


async def action_done(call: CallbackQuery) -> None:
    if not call.data or not call.from_user:
        return
    try:
        action_id = int(call.data.rsplit(":", 1)[1])
        inserted, count = await engagement.mark_action_done(action_id, call.from_user.id, call.message.chat.id)
    except (ValueError, TypeError) as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("[OAAKETH] Could not record action completion")
        await call.answer("Couldn't save your completion. Please try again.", show_alert=True)
        return
    if not inserted:
        await call.answer("Already counted. Your progress has not increased again.")
        return
    await call.answer(f"Done recorded. Your completed links: {count}.")


def register_handlers(dispatcher: Dispatcher) -> None:
    dispatcher.message.register(cmd_start, F.text == "/start")
    dispatcher.message.register(collect_links, F.text | F.caption)
    dispatcher.callback_query.register(action_done, F.data.startswith("oaaketh:done:"))
