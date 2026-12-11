from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from aiogram import Dispatcher, F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandStart
from aiogram.enums import ChatType
from aiogram.types import (
    CallbackQuery, ChatJoinRequest, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from ..config import get_settings
from ..db import pool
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


async def _apply_daily_submission_timeout(message: Message) -> None:
    """Temporarily restrict a submitter for five minutes after their accepted link."""
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    try:
        await message.bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            permissions=ChatPermissions(
                can_send_messages=False,
                can_send_audios=False,
                can_send_documents=False,
                can_send_photos=False,
                can_send_videos=False,
                can_send_video_notes=False,
                can_send_voice_notes=False,
                can_send_polls=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False,
            ),
            until_date=until,
        )
        logger.info(
            "[OAAKETH] Applied five-minute Daily Engage submission timeout for user %s in group %s",
            message.from_user.id, message.chat.id,
        )
    except Exception:
        # The database still enforces one link per session if Telegram cannot
        # apply the temporary restriction (for example, for a group admin).
        logger.exception(
            "[OAAKETH] Could not apply five-minute submission timeout for user %s in group %s",
            message.from_user.id, message.chat.id,
        )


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
        or not await _has_panel_access(message.from_user.id)
    ):
        return
    await _show_admin_panel(message)



async def approve_join_request(request: ChatJoinRequest) -> None:
    """Immediately approve join requests for configured Oaak.eth groups."""
    chat_id = int(request.chat.id)
    config = _group_config(chat_id)
    if not config:
        return
    try:
        await request.bot.approve_chat_join_request(
            chat_id=chat_id,
            user_id=int(request.from_user.id),
        )
    except Exception:
        logger.exception(
            "[OAAKETH] Could not approve join request from %s in group %s",
            request.from_user.id, chat_id,
        )
        return




async def welcome_new_members(message: Message) -> None:
    """Welcome every newly joined member, then remove Telegram's join service message."""
    if not _is_group(message) or not message.new_chat_members:
        return
    chat_id = int(message.chat.id)
    config = _group_config(chat_id)
    if not config:
        return

    topics = config.get("topics") or {}
    try:
        welcome_target = int(topics.get("welcome") or 0)
    except (TypeError, ValueError):
        welcome_target = 0

    welcome_thread_id = None
    if welcome_target:
        if welcome_target == chat_id:
            # The group ID means send the welcome in the main chat.
            welcome_thread_id = None
        elif welcome_target > 0:
            # A positive ID means send the welcome inside that forum topic.
            welcome_thread_id = welcome_target
        else:
            logger.warning(
                "[OAAKETH] Invalid Welcome destination %s for group %s",
                welcome_target, chat_id,
            )

        if welcome_target == chat_id or welcome_target > 0:
            for member in message.new_chat_members:
                if member.is_bot:
                    continue
                name = html.escape(_display_name(member))
                member_id = int(member.id)
                try:
                    welcome_caption = (
                        f'Welcome, <a href="tg://user?id={member_id}">{name}</a>!\n\n'
                        "Please read the group rules and follow the guidelines. Glad to have you here!"
                    )
                    welcome_photo = str(config.get("welcome_photo_file_id") or "").strip()
                    if welcome_photo:
                        await message.bot.send_photo(
                            chat_id,
                            photo=welcome_photo,
                            caption=welcome_caption,
                            message_thread_id=welcome_thread_id,
                            parse_mode="HTML",
                        )
                    else:
                        await message.bot.send_message(
                            chat_id,
                            welcome_caption,
                            message_thread_id=welcome_thread_id,
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                        )
                    logger.info(
                        "[OAAKETH] Welcomed new member %s in group %s (destination=%s)",
                        member_id, chat_id, welcome_target,
                    )
                except Exception:
                    logger.exception(
                        "[OAAKETH] Could not welcome new member %s in group %s (destination=%s)",
                        member_id, chat_id, welcome_target,
                    )
    else:
        logger.warning("[OAAKETH] Welcome destination is not configured for group %s", chat_id)

    try:
        await message.delete()
    except Exception:
        logger.warning(
            "[OAAKETH] Could not delete Telegram join service message %s in group %s",
            message.message_id, chat_id, exc_info=True,
        )


async def delete_group_service_message(message: Message) -> None:
    """Remove non-welcome Telegram service notices from configured Oaak.eth groups."""
    if not _is_group(message) or not _group_config(message.chat.id):
        return
    try:
        await message.delete()
        logger.info(
            "[OAAKETH] Deleted Telegram group service message %s in group %s",
            message.message_id, message.chat.id,
        )
    except Exception:
        logger.warning(
            "[OAAKETH] Could not delete Telegram group service message %s in group %s",
            message.message_id, message.chat.id, exc_info=True,
        )


async def auto_pin_announcement(message: Message) -> None:
    """Automatically pin messages posted by group admins in the configured Announcement topic."""
    if not _is_group(message) or not message.from_user:
        raise SkipHandler

    config = _group_config(message.chat.id)
    if not config:
        raise SkipHandler

    announcement_topic = _topic(config, "announcement")
    thread_id = int(message.message_thread_id or 0)
    if not announcement_topic:
        logger.warning(
            "[OAAKETH] Auto-pin skipped: Announcement topic is not configured for group %s",
            message.chat.id,
        )
        raise SkipHandler
    if thread_id != announcement_topic:
        raise SkipHandler

    try:
        member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        logger.exception(
            "[OAAKETH] Could not check sender %s permissions for Announcement message %s in group %s",
            message.from_user.id, message.message_id, message.chat.id,
        )
        return

    status = getattr(member.status, "value", member.status)
    if status not in {"administrator", "creator"}:
        raise SkipHandler

    try:
        await message.bot.pin_chat_message(
            chat_id=message.chat.id,
            message_id=message.message_id,
            disable_notification=True,
        )
        logger.info(
            "[OAAKETH] Auto-pinned Announcement message %s in group %s from admin %s",
            message.message_id, message.chat.id, message.from_user.id,
        )
    except Exception as exc:
        logger.exception(
            "[OAAKETH] Auto-pin failed for Announcement message %s in group %s "
            "(sender=%s, status=%s, thread_id=%s, configured_announcement_id=%s): %s. "
            "Check the bot's Pin Messages permission.",
            message.message_id, message.chat.id, message.from_user.id,
            status, thread_id, announcement_topic, exc,
        )


async def _manual_moderation(message: Message, *, mute: bool) -> None:
    if not message.from_user or not _is_group(message):
        return
    config = _group_config(message.chat.id)
    warning_topic = _topic(config, "warning_ban") if config else None
    if not warning_topic or int(message.message_thread_id or 0) != warning_topic:
        return
    try:
        actor = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        logger.exception("[OAAKETH] Could not verify manual moderation permissions")
        return
    actor_status = getattr(actor.status, "value", actor.status)
    if actor_status not in {"administrator", "creator"}:
        return
    parts = (message.text or "").split()
    command = "mute" if mute else "unmute"
    if len(parts) != 2:
        await message.reply(f"Usage: /{command} @username")
        return
    username = parts[1].strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        await message.reply("Send a valid Telegram or linked X username.")
        return
    member = await pool().fetchrow(
        """SELECT telegram_id,telegram_username,x_username
           FROM oaaketh_members
           WHERE chat_id=$1 AND (
             lower(COALESCE(telegram_username,''))=lower($2)
             OR lower(x_username)=lower($2)
           )
           LIMIT 1""",
        int(message.chat.id), username,
    )
    if not member:
        await message.reply("I couldn't find that member's Telegram or linked X username.")
        return
    telegram_id = int(member["telegram_id"])
    try:
        permissions = ChatPermissions(
            can_send_messages=not mute, can_send_audios=not mute,
            can_send_documents=not mute, can_send_photos=not mute,
            can_send_videos=not mute, can_send_video_notes=not mute,
            can_send_voice_notes=not mute, can_send_polls=not mute,
            can_send_other_messages=not mute, can_add_web_page_previews=not mute,
        )
        await message.bot.restrict_chat_member(
            chat_id=message.chat.id, user_id=telegram_id, permissions=permissions,
        )
        await pool().execute(
            "UPDATE oaaketh_members SET muted_until=NULL,updated_at=NOW() WHERE chat_id=$1 AND telegram_id=$2",
            int(message.chat.id), telegram_id,
        )
        await message.reply(f"@{username} has been {'muted' if mute else 'unmuted'}.")
    except Exception:
        logger.exception("[OAAKETH] Manual %s failed for member %s", command, telegram_id)
        await message.reply("Telegram couldn't apply that moderation action. Check the bot's permissions.")


async def manual_mute(message: Message) -> None:
    await _manual_moderation(message, mute=True)


async def manual_unmute(message: Message) -> None:
    await _manual_moderation(message, mute=False)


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
    # VIP members never enter the regular member submission or sanction flow.
    if user.is_bot or await engagement.is_oaaketh_vip(user.id):
        return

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
        if len(links) != 1:
            await _reject_link(message, "Please submit exactly one X post link per Daily Engage session.")
            return
        try:
            telegram_admin = await _is_group_admin(message.bot, message.chat.id, user.id)
            inserted, _ = await engagement.add_submission(
                message.chat.id, user.id, links[0], user.username, display_name,
                is_exempt=telegram_admin,
            )
        except ValueError as exc:
            await _reject_link(message, str(exc))
            return
        if inserted and not telegram_admin:
            # Telegram applies the visible temporary restriction countdown.
            # The database independently blocks any second link for this session.
            await _apply_daily_submission_timeout(message)
        # Keep the member's accepted original submission visible.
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
                message.chat.id, thread_id, kind, user.id, user.username, links[0], display_name,
                privileged=await _has_panel_access(user.id),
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
                    f'<a href="{html.escape(parsed.url, quote=True)}">'                    f'@{html.escape(parsed.username)}</a> tweet :'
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
                privileged=await _has_panel_access(user.id),
            )
        except ValueError as exc:
            await _reject_link(message, str(exc))
            return
        await message.reply(
            f"@{profile} shared their X profile: https://x.com/{profile}\n"
            "Following is voluntary. No follow checks or completion counts are used.",
            disable_web_page_preview=True,
        )


async def session_done(call: CallbackQuery) -> None:
    if not call.data or not call.from_user or not call.message:
        return
    try:
        session_id = int(call.data.rsplit(":", 1)[1])
        inserted, count = await engagement.record_session_done(
            session_id, call.message.chat.id, call.from_user.id
        )
    except ValueError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("[OAAKETH] Could not record Daily Engage confirmation")
        await call.answer("Couldn't save your confirmation. Please try again.", show_alert=True)
        return
    try:
        await call.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=f"DONE {count}",
                    callback_data=f"oaaketh:sessiondone:{session_id}",
                    style="success",
                )
            ]])
        )
    except Exception:
        logger.exception("[OAAKETH] Could not refresh session DONE counter for %s", session_id)
    await call.answer(f"DONE {count}" if inserted else f"Already counted · DONE {count}")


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



_ADMIN_PENDING: dict[int, dict] = {}
# Panel state is isolated by (admin user, chat, message), never just by user.
_ADMIN_UI: dict[tuple[int, int, int], dict] = {}


def _panel_key(user_id: int, message) -> tuple[int, int, int] | None:
    if message is None:
        return None
    return (int(user_id), int(message.chat.id), int(message.message_id))


def _restore_admin_panel_state(user_id: int, message) -> tuple[int, int, int] | None:
    """Restore only the exact panel that produced this callback."""
    key = _panel_key(user_id, message)
    if key is not None:
        _ADMIN_UI.setdefault(key, {"chat_id": key[1], "message_id": key[2]})
    return key

_TOPIC_LABELS = {
    "daily": "Daily Engage",
    "likes": "Likes",
    "reposts": "Reposts",
    "follow": "Follow",
    "warning_ban": "Warning/Ban",
    "approved_done": "Approved Done",
    "welcome": "Welcome",
    "announcement": "Announcement",
    "rules": "RULES",
}
_TOPIC_ORDER = ("daily", "likes", "reposts", "follow", "warning_ban", "approved_done", "welcome", "announcement", "rules")


def _is_super_admin(user_id: int) -> bool:
    return int(user_id) in get_settings().super_admin_ids


async def _has_panel_access(user_id: int) -> bool:
    return await engagement.get_oaaketh_admin_role(int(user_id)) in {"owner", "admin"}


async def _is_group_admin(bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=int(chat_id), user_id=int(user_id))
        return str(member.status) in {"creator", "administrator"}
    except Exception:
        logger.warning("[OAAKETH] Could not confirm Telegram admin status for %s in %s", user_id, chat_id, exc_info=True)
        # Fail closed: if Telegram cannot confirm the role, do not risk flagging an admin.
        return True


def _groups_keyboard(action: str = "group") -> InlineKeyboardMarkup:
    rows = []
    groups = _groups()
    for index in range(0, len(groups), 2):
        row = []
        for item in groups[index:index + 2]:
            try:
                chat_id = int(item.get("chat_id"))
            except (TypeError, ValueError):
                continue
            title = str(item.get("title") or chat_id)[:22]
            row.append(InlineKeyboardButton(
                text=title,
                callback_data=f"oaaketh:admin:{action}:{chat_id}",
                style="success",
            ))
        if row:
            rows.append(row)
    rows.append([
        InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:home", style="success"),
        InlineKeyboardButton(text="Cancel", callback_data="oaaketh:admin:cancel", style="success"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _admin_keyboard(active: str | None = None) -> InlineKeyboardMarkup:
    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=label,
            callback_data=f"oaaketh:admin:{action}",
            style="primary" if active == action else "success",
        )

    return InlineKeyboardMarkup(inline_keyboard=[
        [button("Manage Groups", "groups"), button("Add Admins", "admins")],
        [button("Settings", "settings")],
    ])


def _home_text(user) -> str:
    return "<b>Welcome back, 𝗢𝗮𝗮𝗸.𝗲𝘁𝗵</b>\n\nSuper Admin Control Panel."


async def _settings_text(bot) -> str:
    settings = get_settings()
    groups = _groups()
    token_value = str(settings.OAAKETH_BOT_TOKEN or "").strip()
    token_configured = bool(token_value and token_value != "0")
    vip_count = await engagement.count_oaaketh_vips()
    vip_status = "Configured · separate service" if settings.OAAKETH_VIP_BOT_TOKEN.strip() and settings.OAAKETH_VIP_BOT_TOKEN.strip() != "0" else "Not configured"
    try:
        identity = await bot.get_me()
        username = identity.username or "Unavailable"
    except Exception:
        username = "Unavailable"
    return (
        "<b>Settings</b>\n\n"
        f"Bot: @{html.escape(username)}\n"
        f"Groups: <b>{len(groups)}</b>\n"
        f"Token: {'Saved' if token_configured else 'Missing'}\n"
        f"Mode: {'ENABLED' if settings.OAAKETH_BOT_ENABLED else 'DISABLED'}\n"
        f"VIP Bot: {html.escape(vip_status)}\n"
        f"VIP members: <b>{vip_count}/15</b>\n"
        "Daily: 08:00–11:30 · 12:30–18:00 · 19:00–05:00 UTC\n"
        "Daily submissions: first 5 minutes\n"
        "Likes, Reposts and Follow: Always open"
    )


def _settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="DeepSeek API", callback_data="oaaketh:admin:api:deepseek", style="success"),
            InlineKeyboardButton(text="TwitterAPI.io API", callback_data="oaaketh:admin:api:twitterapi", style="success"),
        ],
        [
            InlineKeyboardButton(text="VIP Bot Token", callback_data="oaaketh:admin:vip:token", style="success"),
            InlineKeyboardButton(text="Test VIP Bot", callback_data="oaaketh:admin:vip:test", style="success"),
        ],
        [InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:home", style="success")],
    ])


def _vips_keyboard(vips: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="Add VIP", callback_data="oaaketh:admin:vip:add", style="success")]]
    for item in vips:
        label = str(item.get("telegram_username") or item.get("display_name") or item["telegram_id"])
        rows.append([InlineKeyboardButton(
            text=f"Remove {label}"[:60],
            callback_data=f"oaaketh:admin:vip:remove:{int(item['telegram_id'])}",
            style="danger",
        )])
    rows.append([InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:settings", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _vips_text(vips: list[dict]) -> str:
    lines = ["<b>VIP Members</b>", "", f"Active: <b>{len(vips)}/15</b>"]
    for item in vips:
        label = str(item.get("telegram_username") or item.get("display_name") or "VIP")
        lines.append(f"· {html.escape(label)} — <code>{int(item['telegram_id'])}</code>")
    if not vips:
        lines.append("No VIP members activated yet.")
    return "\n".join(lines)


def _group_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    rows = []
    for index in range(0, len(_TOPIC_ORDER), 2):
        row = []
        for key in _TOPIC_ORDER[index:index + 2]:
            row.append(InlineKeyboardButton(
                text=_TOPIC_LABELS[key],
                callback_data=f"oaaketh:admin:topic:{chat_id}:{key}",
                style="success",
            ))
        rows.append(row)
    rows.extend([
        [InlineKeyboardButton(
            text="Welcome Image",
            callback_data=f"oaaketh:admin:welcomeimage:{chat_id}",
            style="primary",
        )],
        [
            InlineKeyboardButton(text="Edit Group", callback_data=f"oaaketh:admin:editgroup:{chat_id}"),
            InlineKeyboardButton(text="Remove Group", callback_data=f"oaaketh:admin:confirmremove:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:groups", style="success"),
            InlineKeyboardButton(text="Cancel", callback_data="oaaketh:admin:cancel", style="success"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _back_cancel_keyboard(back_data: str = "oaaketh:admin:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Back", callback_data=back_data, style="success"),
        InlineKeyboardButton(text="Cancel", callback_data="oaaketh:admin:cancel", style="success"),
    ]])


def _panel_group_text(group: dict) -> str:
    topics = group.get("topics") or {}
    lines = [
        "<b>Group Settings</b>",
        f"<b>{html.escape(str(group.get('title') or 'Group'))}</b>",
        f"ID: <code>{int(group.get('chat_id'))}</code>",
        "",
    ]
    for key in _TOPIC_ORDER:
        value = topics.get(key, 0)
        lines.append(f"{_TOPIC_LABELS[key]}: <code>{html.escape(str(value or 'Off'))}</code>")
    lines.extend(["", "Choose a topic to change its ID. Send 0 to remove it."])
    return "\n".join(lines)


async def _edit_panel(bot, panel_key: tuple[int, int, int], text: str, keyboard: InlineKeyboardMarkup) -> bool:
    state = _ADMIN_UI.get(panel_key)
    if not state:
        return False
    try:
        await bot.edit_message_text(
            text,
            chat_id=state["chat_id"],
            message_id=state["message_id"],
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return True
    except Exception as exc:
        # Telegram returns this when the panel already shows the requested content.
        if "message is not modified" in str(exc).lower():
            return True
        # The stored panel may have been deleted or become uneditable. Let /start
        # recover by sending a fresh panel instead of silently doing nothing.
        logger.warning("[OAAKETH] Stored control-panel message is unavailable; a new panel will be sent")
        return False


async def _show_admin_panel(target) -> None:
    user_id = int(target.from_user.id)
    # Every /start creates a fresh, independent welcome panel.
    _ADMIN_PENDING.pop(user_id, None)
    await engagement.delete_oaaketh_admin_pending(user_id)
    sent = await target.answer(_home_text(target.from_user), parse_mode="HTML", reply_markup=_admin_keyboard())
    key = _panel_key(user_id, sent)
    if key is not None:
        _ADMIN_UI[key] = {"chat_id": sent.chat.id, "message_id": sent.message_id}


def _find_group(groups: list[dict], chat_id: int) -> dict | None:
    for item in groups:
        try:
            if int(item.get("chat_id")) == int(chat_id):
                return item
        except (TypeError, ValueError):
            continue
    return None


async def _save_groups(groups: list[dict]) -> None:
    await set_encrypted_setting("OAAKETH_GROUPS_JSON", json.dumps(groups, separators=(",", ":")))
    await engagement.record_oaaketh_event(
        "groups.config_updated", "group_config", "all",
        payload={"groups": groups},
    )


async def _prompt_input(call: CallbackQuery, panel_key: tuple[int, int, int], action: str, text: str, keyboard: InlineKeyboardMarkup, **context) -> None:
    user_id = int(call.from_user.id)
    pending = {"action": action, "panel_key": panel_key, **context}
    _ADMIN_PENDING[user_id] = pending
    await engagement.save_oaaketh_admin_pending(user_id, pending)
    await engagement.record_oaaketh_event(
        "admin.input_prompted", "admin_workflow", user_id,
        actor_telegram_id=user_id, payload={"action": action, **context},
    )
    await _edit_panel(call.bot, panel_key, text, keyboard)


async def admin_callbacks(call: CallbackQuery) -> None:
    if not call.from_user or not await _has_panel_access(call.from_user.id):
        await call.answer("Oaak.eth admin access is required.", show_alert=True)
        return
    user_id = int(call.from_user.id)
    # Panel coordinates used to live only in process memory. After a Railway
    # deployment, restore them from the callback's own message so old buttons
    # remain fully usable without requiring the user to send /start.
    panel_key = _restore_admin_panel_state(user_id, call.message)
    if panel_key is None:
        await call.answer("This panel is unavailable. Send /start to open a new Dashboard.", show_alert=True)
        return
    data = call.data or ""
    if data == "oaaketh:admin:home":
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        await _edit_panel(call.bot, panel_key, _home_text(call.from_user), _admin_keyboard())
    elif data == "oaaketh:admin:settings":
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        await _edit_panel(call.bot, panel_key, await _settings_text(call.bot), _settings_keyboard())
    elif data == "oaaketh:admin:api:deepseek":
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can configure API keys.", show_alert=True)
            return
        await _prompt_input(
            call, panel_key, "deepseek_api_key",
            "<b>DeepSeek API Key</b>\n\nSend the new API key. It will be encrypted and saved in the shared database. Your input message will be deleted.",
            _back_cancel_keyboard("oaaketh:admin:settings"),
        )
    elif data == "oaaketh:admin:api:twitterapi":
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can configure API keys.", show_alert=True)
            return
        await _prompt_input(
            call, panel_key, "twitterapi_api_key",
            "<b>TwitterAPI.io API Key</b>\n\nSend the new API key. It will be encrypted and saved in the shared database. Your input message will be deleted.",
            _back_cancel_keyboard("oaaketh:admin:settings"),
        )
    elif data == "oaaketh:admin:vip:token":
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can configure the VIP Bot.", show_alert=True)
            return
        await _prompt_input(
            call, panel_key, "vip_bot_token",
            "<b>VIP Bot Token</b>\n\nSend the token from BotFather. It will be validated and saved encrypted before the VIP Bot starts.",
            _back_cancel_keyboard("oaaketh:admin:settings"),
        )
    elif data == "oaaketh:admin:vip:test":
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can test the VIP Bot.", show_alert=True)
            return
        from .vip_runtime import oaaketh_vip_runtime
        try:
            username = await oaaketh_vip_runtime.test_connection()
        except Exception as exc:
            await call.answer(str(exc)[:180], show_alert=True)
        else:
            await call.answer(f"VIP Bot connected: @{username}", show_alert=True)
        await _edit_panel(call.bot, panel_key, await _settings_text(call.bot), _settings_keyboard())
        return
    elif data == "oaaketh:admin:vips":
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can manage VIP members.", show_alert=True)
            return
        vips = await engagement.list_oaaketh_vips()
        await _edit_panel(call.bot, panel_key, _vips_text(vips), _vips_keyboard(vips))
    elif data == "oaaketh:admin:vip:add":
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can activate VIP members.", show_alert=True)
            return
        await _prompt_input(
            call, panel_key, "add_vip",
            "<b>Activate VIP</b>\n\nSend the person's Telegram numeric user ID. VIP access is activated manually and limited to 15 accounts.",
            _back_cancel_keyboard("oaaketh:admin:vips"),
        )
    elif data.startswith("oaaketh:admin:vip:remove:"):
        if not _is_super_admin(user_id):
            await call.answer("Only the Super Admin can remove VIP members.", show_alert=True)
            return
        target_id = int(data.rsplit(":", 1)[1])
        removed = await engagement.remove_oaaketh_vip(target_id, user_id)
        vips = await engagement.list_oaaketh_vips()
        await _edit_panel(
            call.bot, panel_key,
            ("VIP access removed.\n\n" if removed else "That account is not an active VIP.\n\n") + _vips_text(vips),
            _vips_keyboard(vips),
        )
    elif data == "oaaketh:admin:cancel":
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        await _edit_panel(
            call.bot, panel_key, _home_text(call.from_user), _admin_keyboard(),
        )
    elif data == "oaaketh:admin:close":
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        await _edit_panel(call.bot, panel_key, "<b>Control panel closed.</b>\nSend /start to open it again.", InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Open Panel", callback_data="oaaketh:admin:home", style="success")
        ]]))
    elif data == "oaaketh:admin:add":
        await _prompt_input(
            call, panel_key, "add",
            "<b>Add Group</b>\n\nSend one line:\n<code>GROUP_ID | TITLE | DAILY,LIKES,REPOSTS,FOLLOW,WARNING,APPROVED,WELCOME,ANNOUNCEMENT,RULES</code>\n\nExample:\n<code>-1001234567890 | Oaak | 12,15,18,21,24,27,30</code>\n\nUse 0 for any topic you want disabled.",
            _back_cancel_keyboard(),
        )
    elif data == "oaaketh:admin:admins":
        if not _is_super_admin(user_id):
            await call.answer("Only the Owner can manage bot admins.", show_alert=True)
            return
        admins = await engagement.list_oaaketh_admins()
        rows = [[InlineKeyboardButton(text="Add Admin", callback_data="oaaketh:admin:addadmin", style="primary")]]
        for item in admins:
            if str(item["role"]) == "admin":
                rows.append([InlineKeyboardButton(
                    text=f"Remove {item['telegram_id']}",
                    callback_data=f"oaaketh:admin:removeadmin:{item['telegram_id']}",
                    style="danger",
                )])
        rows.append([InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:home", style="success")])
        body = "<b>Oaak.eth Admins</b>\n\n" + "\n".join(
            f"{'Owner' if str(item['role']) == 'owner' else 'Admin'} · <code>{item['telegram_id']}</code>"
            for item in admins
        )
        await _edit_panel(call.bot, panel_key, body, InlineKeyboardMarkup(inline_keyboard=rows))
    elif data == "oaaketh:admin:addadmin":
        if not _is_super_admin(user_id):
            await call.answer("Only the Owner can add admins.", show_alert=True)
            return
        await _prompt_input(
            call, panel_key, "add_admin",
            "<b>Add Oaak.eth Admin</b>\n\nSend the person's Telegram numeric user ID. Being a group admin alone does not grant bot access.",
            _back_cancel_keyboard("oaaketh:admin:admins"),
        )
    elif data.startswith("oaaketh:admin:removeadmin:"):
        if not _is_super_admin(user_id):
            await call.answer("Only the Owner can remove admins.", show_alert=True)
            return
        target_id = int(data.rsplit(":", 1)[1])
        removed = await engagement.remove_oaaketh_admin(target_id, user_id)
        await call.answer("Admin removed." if removed else "Owner cannot be removed.", show_alert=True)
        admins = await engagement.list_oaaketh_admins()
        rows = [[InlineKeyboardButton(text="Add Admin", callback_data="oaaketh:admin:addadmin", style="primary")]]
        for item in admins:
            if str(item["role"]) == "admin":
                rows.append([InlineKeyboardButton(text=f"Remove {item['telegram_id']}", callback_data=f"oaaketh:admin:removeadmin:{item['telegram_id']}", style="danger")])
        rows.append([InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:home", style="success")])
        body = "<b>Oaak.eth Admins</b>\n\n" + "\n".join(
            f"{'Owner' if str(item['role']) == 'owner' else 'Admin'} · <code>{item['telegram_id']}</code>" for item in admins
        )
        await _edit_panel(call.bot, panel_key, body, InlineKeyboardMarkup(inline_keyboard=rows))
        return
    elif data == "oaaketh:admin:groups":
        groups = _groups()
        rows = []
        # Show configured group buttons first (e.g. Noyra Engagement).
        for index in range(0, len(groups), 2):
            row = []
            for item in groups[index:index + 2]:
                try:
                    chat_id = int(item.get("chat_id"))
                except (TypeError, ValueError):
                    continue
                title = str(item.get("title") or chat_id)[:22]
                row.append(InlineKeyboardButton(
                    text=title,
                    callback_data=f"oaaketh:admin:group:{chat_id}",
                    style="success",
                ))
            if row:
                rows.append(row)
        # Add/Remove actions share one row beneath the group selectors.
        rows.append([
            InlineKeyboardButton(text="Add Groups", callback_data="oaaketh:admin:add", style="success"),
            InlineKeyboardButton(text="Remove Groups", callback_data="oaaketh:admin:remove", style="success"),
        ])
        rows.append([InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:home", style="success")])
        body = "<b>Manage Groups</b>\n\nAdd or remove a group, or select one to edit its settings."
        if not groups:
            body = "<b>Manage Groups</b>\n\nNo groups added yet. Add your first group."
        await _edit_panel(call.bot, panel_key, body, InlineKeyboardMarkup(inline_keyboard=rows))
    elif data == "oaaketh:admin:remove":
        groups = _groups()
        if not groups:
            await _edit_panel(call.bot, panel_key, "No groups to remove.", _back_cancel_keyboard())
        else:
            await _edit_panel(call.bot, panel_key, "<b>Remove Group</b>\nChoose the group to remove.", _groups_keyboard("removegroup"))
    elif data.startswith("oaaketh:admin:group:"):
        chat_id = int(data.rsplit(":", 1)[1])
        group = _find_group(_groups(), chat_id)
        if not group:
            await _edit_panel(call.bot, panel_key, "Group not found.", _back_cancel_keyboard("oaaketh:admin:groups"))
        else:
            _ADMIN_UI[panel_key]["group_id"] = chat_id
            await _edit_panel(call.bot, panel_key, _panel_group_text(group), _group_keyboard(chat_id))
    elif data.startswith("oaaketh:admin:topic:"):
        parts = data.split(":")
        chat_id, key = int(parts[-2]), parts[-1]
        group = _find_group(_groups(), chat_id)
        if not group or key not in _TOPIC_LABELS:
            await _edit_panel(call.bot, panel_key, "Group or topic not found.", _back_cancel_keyboard("oaaketh:admin:groups"))
        else:
            current = (group.get("topics") or {}).get(key, 0)
            await _prompt_input(
                call, panel_key, "topic",
                f"<b>{_TOPIC_LABELS[key]}</b>\nGroup: {html.escape(str(group.get('title') or 'Group'))}\nCurrent ID: <code>{current or 'Off'}</code>\n\nSend the new topic ID. Send <code>0</code> to remove it. For Welcome, send the group ID to post in the main chat, or a topic ID to post in that forum topic.",
                _back_cancel_keyboard(f"oaaketh:admin:group:{chat_id}"),
                chat_id=chat_id, topic_key=key,            )
    elif data.startswith("oaaketh:admin:welcomeimage:"):
        chat_id = int(data.rsplit(":", 1)[1])
        group = _find_group(_groups(), chat_id)
        if not group:
            await _edit_panel(call.bot, panel_key, "Group not found.", _back_cancel_keyboard("oaaketh:admin:groups"))
        else:
            current = bool(str(group.get("welcome_photo_file_id") or "").strip())
            await _prompt_input(
                call, panel_key, "welcome_photo",
                "<b>Welcome Image</b>\n\n"
                f"Group: {html.escape(str(group.get('title') or 'Group'))}\n"
                f"Current image: {'Set' if current else 'Not set'}\n\n"
                "Send the group logo as a photo. It will appear above every new-member welcome message.",
                _back_cancel_keyboard(f"oaaketh:admin:group:{chat_id}"),
                chat_id=chat_id,
            )
    elif data.startswith("oaaketh:admin:editgroup:"):
        chat_id = int(data.rsplit(":", 1)[1])
        group = _find_group(_groups(), chat_id)
        if not group:
            await _edit_panel(call.bot, panel_key, "Group not found.", _back_cancel_keyboard("oaaketh:admin:groups"))
        else:
            topics = group.get("topics") or {}
            compact = ",".join(str(topics.get(key, 0) or 0) for key in _TOPIC_ORDER)
            await _prompt_input(
                call, panel_key, "edit_group",
                "<b>Edit Group</b>\n\nSend:\n<code>GROUP_ID | TITLE | DAILY,LIKES,REPOSTS,FOLLOW,WARNING,APPROVED,WELCOME,ANNOUNCEMENT,RULES</code>\n\nCurrent:\n"
                f"<code>{chat_id} | {html.escape(str(group.get('title') or 'Group'))} | {compact}</code>\n\nUse 0 to disable a topic.",
                _back_cancel_keyboard(f"oaaketh:admin:group:{chat_id}"),
                chat_id=chat_id,
            )
    elif data.startswith("oaaketh:admin:confirmremove:"):
        chat_id = int(data.rsplit(":", 1)[1])
        group = _find_group(_groups(), chat_id)
        if not group:
            await _edit_panel(call.bot, panel_key, "Group not found.", _back_cancel_keyboard("oaaketh:admin:groups"))
        else:
            await _edit_panel(
                call.bot, panel_key,
                f"Remove <b>{html.escape(str(group.get('title') or 'Group'))}</b>?\n<code>{chat_id}</code>",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Yes, Remove", callback_data=f"oaaketh:admin:delete:{chat_id}", style="danger")],
                    [InlineKeyboardButton(text="Back", callback_data=f"oaaketh:admin:group:{chat_id}", style="success"), InlineKeyboardButton(text="Cancel", callback_data="oaaketh:admin:cancel", style="success")],
                ]),
            )
    elif data.startswith("oaaketh:admin:removegroup:"):
        chat_id = int(data.rsplit(":", 1)[1])
        group = _find_group(_groups(), chat_id)
        if not group:
            await _edit_panel(call.bot, panel_key, "Group not found.", _back_cancel_keyboard("oaaketh:admin:remove"))
        else:
            await _edit_panel(
                call.bot, panel_key,
                f"Remove <b>{html.escape(str(group.get('title') or 'Group'))}</b>?\n<code>{chat_id}</code>",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Yes, Remove", callback_data=f"oaaketh:admin:delete:{chat_id}", style="danger")],
                    [InlineKeyboardButton(text="Back", callback_data="oaaketh:admin:remove", style="success"), InlineKeyboardButton(text="Cancel", callback_data="oaaketh:admin:cancel", style="success")],
                ]),
            )
    elif data.startswith("oaaketh:admin:delete:"):
        chat_id = int(data.rsplit(":", 1)[1])
        groups = _groups()
        if not _find_group(groups, chat_id):
            await _edit_panel(call.bot, panel_key, "Group not found.", _back_cancel_keyboard("oaaketh:admin:groups"))
        else:
            await _save_groups([item for item in groups if int(item.get("chat_id", 0)) != chat_id])
            await _edit_panel(call.bot, panel_key, "Group removed.", _admin_keyboard())
    else:
        await call.answer("This control is no longer available.", show_alert=True)
        return
    await call.answer()


async def admin_input(message: Message) -> None:
    if not message.from_user or message.chat.type != ChatType.PRIVATE:
        return
    user_id = int(message.from_user.id)
    pending = _ADMIN_PENDING.get(user_id)
    if not pending:
        pending = await engagement.load_oaaketh_admin_pending(user_id)
        if pending:
            _ADMIN_PENDING[user_id] = pending
            panel_key = pending.get("panel_key")
            if panel_key:
                panel_key = tuple(panel_key)
                pending["panel_key"] = panel_key
                _ADMIN_UI[panel_key] = {"chat_id": int(panel_key[1]), "message_id": int(panel_key[2])}
    if not pending:
        return
    if not await _has_panel_access(user_id):
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        return
    panel_key = pending.get("panel_key")
    if not panel_key:
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        return
    panel_key = tuple(panel_key)
    _ADMIN_UI.setdefault(panel_key, {"chat_id": int(panel_key[1]), "message_id": int(panel_key[2])})
    raw = (message.text or "").strip()
    action = pending["action"]
    try:
        await message.delete()
    except Exception:
        logger.debug("[OAAKETH] Could not remove admin input message", exc_info=True)
    groups = _groups()
    try:
        if action == "welcome_photo":
            photos = message.photo or []
            if not photos:
                raise ValueError("Please send the logo as a photo, not as a file or text.")
            chat_id = int(pending["chat_id"])
            group = _find_group(groups, chat_id)
            if not group:
                raise ValueError("That group no longer exists.")
            group["welcome_photo_file_id"] = photos[-1].file_id
            await _save_groups(groups)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            await engagement.record_oaaketh_event(
                "admin.welcome_image_saved", "group", chat_id,
                actor_telegram_id=user_id, payload={"title": group.get("title")},
            )
            await _edit_panel(
                message.bot, panel_key,
                "<b>Welcome Image saved.</b>\nNew members will now receive the group logo with their welcome message.",
                _group_keyboard(chat_id),
            )
        elif action in {"deepseek_api_key", "twitterapi_api_key"}:
            if not _is_super_admin(user_id):
                raise ValueError("Only the Super Admin can configure API keys.")
            if not raw or raw == "0":
                raise ValueError("Send a valid API key.")
            setting_key = "DEEPSEEK_API_KEY" if action == "deepseek_api_key" else "TWITTERAPI_IO_API_KEY"
            await set_encrypted_setting(setting_key, raw)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            label = "DeepSeek" if action == "deepseek_api_key" else "TwitterAPI.io"
            await engagement.record_oaaketh_event(
                "admin.api_key_saved", "api_setting", setting_key,
                actor_telegram_id=user_id, payload={"provider": label},
            )
            await _edit_panel(
                message.bot, panel_key,
                f"<b>{label} API key saved encrypted.</b>\\n\\nThe new key is stored securely in the shared database.",
                _settings_keyboard(),
            )
        elif action == "vip_bot_token":
            if not _is_super_admin(user_id):
                raise ValueError("Only the Super Admin can configure the VIP Bot.")
            from .vip_runtime import oaaketh_vip_runtime
            username = await oaaketh_vip_runtime.replace_token(raw)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            await _edit_panel(
                message.bot, panel_key,
                f"<b>VIP Bot connected.</b>\n@{html.escape(username)}\n\nThe token was saved encrypted.",
                _settings_keyboard(),
            )
        elif action == "add_vip":
            if not _is_super_admin(user_id):
                raise ValueError("Only the Super Admin can activate VIP members.")
            target_id = int(raw)
            await engagement.add_oaaketh_vip(target_id, user_id)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            vips = await engagement.list_oaaketh_vips()
            await _edit_panel(
                message.bot, panel_key,
                f"VIP activated.\n<code>{target_id}</code>\n\n" + _vips_text(vips),
                _vips_keyboard(vips),
            )
        elif action == "add_admin":
            if not _is_super_admin(user_id):
                raise ValueError("Only the Owner can add bot admins.")
            target_id = int(raw)
            if target_id <= 0 or target_id == user_id:
                raise ValueError("Send a valid Telegram user ID.")
            await engagement.add_oaaketh_admin(target_id, user_id)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            await _edit_panel(message.bot, panel_key, f"Admin added.\n<code>{target_id}</code>", _admin_keyboard())
        elif action in {"add", "edit_group"}:
            parts = [part.strip() for part in raw.split("|")]
            if len(parts) != 3:
                raise ValueError("Use: GROUP_ID | TITLE | topic IDs separated by commas.")
            chat_id = int(parts[0])
            title = parts[1][:255]
            topic_parts = [value.strip() for value in parts[2].split(",")]
            if chat_id >= 0:
                raise ValueError("Group ID must be negative (usually starts with -100).")
            if not title:
                raise ValueError("Add a short group title.")
            if len(topic_parts) not in {6, 7, 8, 9}:
                raise ValueError("Enter six to nine topic IDs. Positions 7–9 are Welcome, Announcement, and RULES.")
            topic_values = [int(value or "0") for value in topic_parts]
            topic_values.extend([0] * (9 - len(topic_values)))
            if any(value < 0 for value in topic_values):
                raise ValueError("Topic IDs must be 0 or positive.")
            if action == "edit_group":
                old_id = int(pending["chat_id"])
                if old_id != chat_id and _find_group(groups, chat_id):
                    raise ValueError("That group ID is already configured.")
                groups = [item for item in groups if int(item.get("chat_id", 0)) != old_id]
            else:
                groups = [item for item in groups if int(item.get("chat_id", 0)) != chat_id]
            config = {
                "chat_id": chat_id, "title": title, "enabled": True,
                "topics": dict(zip(_TOPIC_ORDER, topic_values)),
            }
            groups.append(config)
            await _save_groups(groups)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            await engagement.record_oaaketh_event(
                "admin.group_saved", "group", chat_id,
                actor_telegram_id=user_id, payload={"action": action, "title": title, "topics": config["topics"]},
            )
            _ADMIN_UI[panel_key]["group_id"] = chat_id
            await _edit_panel(message.bot, panel_key, _panel_group_text(config), _group_keyboard(chat_id))
        elif action == "topic":
            chat_id = int(pending["chat_id"])
            key = str(pending["topic_key"])
            value = int(raw)
            group = _find_group(groups, chat_id)
            if not group:
                raise ValueError("That group no longer exists.")
            if value < 0 and not (key == "welcome" and value == chat_id):
                raise ValueError("Use a positive topic ID, 0 to disable, or the group ID for Welcome in the main chat.")
            group.setdefault("topics", {})[key] = value
            await _save_groups(groups)
            _ADMIN_PENDING.pop(user_id, None)
            await engagement.delete_oaaketh_admin_pending(user_id)
            await engagement.record_oaaketh_event(
                "admin.topic_saved", "group_topic", f"{chat_id}:{key}",
                actor_telegram_id=user_id, payload={"chat_id": chat_id, "topic_key": key, "topic_id": value},
            )
            await _edit_panel(message.bot, panel_key, _panel_group_text(group), _group_keyboard(chat_id))
        else:
            raise ValueError("This edit has expired. Go back and try again.")
    except (TypeError, ValueError) as exc:
        ui = _ADMIN_UI.get(panel_key)
        if ui:
            if action == "topic":
                chat_id, key = int(pending["chat_id"]), str(pending["topic_key"])
                text = f"<b>{_TOPIC_LABELS.get(key, 'Topic')}</b>\n\n{html.escape(str(exc))}\nSend a positive topic ID, 0 to remove it, or the group ID for Welcome in the main chat."
                keyboard = _back_cancel_keyboard(f"oaaketh:admin:group:{chat_id}")
            elif action == "welcome_photo":
                chat_id = int(pending["chat_id"])
                text = f"<b>Welcome Image</b>\n\n{html.escape(str(exc))}\nSend the group logo as a photo."
                keyboard = _back_cancel_keyboard(f"oaaketh:admin:group:{chat_id}")
            elif action == "vip_bot_token":
                text = f"<b>VIP Bot Token</b>\n\n{html.escape(str(exc))}\nSend a valid BotFather token."
                keyboard = _back_cancel_keyboard("oaaketh:admin:settings")
            elif action == "add_vip":
                text = f"<b>Activate VIP</b>\n\n{html.escape(str(exc))}\nSend a valid Telegram numeric user ID."
                keyboard = _back_cancel_keyboard("oaaketh:admin:vips")
            else:
                text = f"<b>{'Add Group' if action == 'add' else 'Edit Group'}</b>\n\n{html.escape(str(exc))}\n\nSend:\n<code>GROUP_ID | TITLE | DAILY,LIKES,REPOSTS,FOLLOW,WARNING,APPROVED,WELCOME</code>"
                keyboard = _back_cancel_keyboard()
            await _edit_panel(message.bot, panel_key, text, keyboard)
        return
    except Exception:
        logger.exception("[OAAKETH] Could not save encrypted group configuration")
        _ADMIN_PENDING.pop(user_id, None)
        await engagement.delete_oaaketh_admin_pending(user_id)
        await _edit_panel(message.bot, panel_key, "Could not save settings. Please try again.", _admin_keyboard())




def register_handlers(dispatcher: Dispatcher) -> None:
    dispatcher.chat_join_request.register(approve_join_request)
    dispatcher.message.register(welcome_new_members, F.new_chat_members)
    dispatcher.message.register(
        delete_group_service_message,
        F.left_chat_member
        | F.new_chat_title
        | F.new_chat_photo
        | F.delete_chat_photo
        | F.pinned_message,
    )
    dispatcher.message.register(auto_pin_announcement)
    dispatcher.message.register(cmd_start, CommandStart())
    dispatcher.message.register(manual_mute, Command("mute"))
    dispatcher.message.register(manual_unmute, Command("unmute"))
    dispatcher.message.register(admin_input, F.chat.type == ChatType.PRIVATE, F.text | F.photo)
    dispatcher.message.register(collect_links, F.text | F.caption)
    dispatcher.callback_query.register(admin_callbacks, F.data.startswith("oaaketh:admin:"))
    dispatcher.callback_query.register(action_done, F.data.startswith("oaaketh:done:"))
    dispatcher.callback_query.register(session_done, F.data.startswith("oaaketh:sessiondone:"))