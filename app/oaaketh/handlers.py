from __future__ import annotations

import logging

import asyncpg

from aiogram import Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from ..config import get_settings
from ..twitter import extract_tweet_links
from . import engagement

logger = logging.getLogger(__name__)


def _display_name(user) -> str:
    return " ".join(part for part in [user.first_name, user.last_name] if part).strip() or user.username or "Member"


async def _is_group_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    if message.from_user.id in get_settings().super_admin_ids:
        return True
    try:
        member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
        status = getattr(member.status, "value", str(member.status))
        return status in {"creator", "administrator"}
    except Exception:
        logger.exception("[OAAKETH] Could not verify group admin status")
        return False


def _is_group(message: Message) -> bool:
    return message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}


async def cmd_start(message: Message) -> None:
    await message.answer(
        "OaakethBot is ready for engagement groups.\n\n"
        "Group admins: /oaaketh_register, /oaaketh_start, /oaaketh_end\n"
        "Members: /setx @username, then submit X post links during an open session."
    )


async def cmd_status(message: Message) -> None:
    if not _is_group(message):
        await message.answer("OaakethBot is online. Add me to your engagement group to configure a session.")
        return
    enabled = await engagement.group_is_enabled(message.chat.id)
    await message.answer("This group is registered and active." if enabled else "This group is not registered yet. An admin can run /oaaketh_register.")


async def cmd_register(message: Message) -> None:
    if not _is_group(message):
        await message.answer("Run this command inside the group you want to register.")
        return
    if not await _is_group_admin(message):
        await message.answer("Only this group's admins can register it.")
        return
    try:
        bot_identity = await message.bot.get_me()
        bot_member = await message.bot.get_chat_member(message.chat.id, bot_identity.id)
    except Exception:
        await message.answer("I could not verify my group permissions. Please make me an admin and try again.")
        return
    bot_status = getattr(bot_member.status, "value", str(bot_member.status))
    if bot_status not in {"creator", "administrator"} or not bool(getattr(bot_member, "can_restrict_members", False)):
        await message.answer("Please make OaakethBot a group admin with the Restrict Members permission, then run /oaaketh_register again.")
        return
    await engagement.register_group(message.chat.id, message.chat.title or "", message.from_user.id)
    await message.answer(
        "This group is now registered with OaakethBot.\n\n"
        "Bot permissions verified. Members should set their X usernames with /setx @username before submitting links."
    )


async def cmd_setx(message: Message, command: CommandObject) -> None:
    if not _is_group(message):
        await message.answer("For now, set your X username inside the registered group using /setx @username.")
        return
    if not await engagement.group_is_enabled(message.chat.id):
        await message.answer("This group is not registered yet. Ask an admin to run /oaaketh_register.")
        return
    value = (command.args or "").strip().split()[0] if (command.args or "").strip() else ""
    try:
        clean_username = await engagement.set_member_x(
            message.chat.id,
            message.from_user.id,
            value,
            message.from_user.username,
            _display_name(message.from_user),
        )
    except ValueError as exc:
        await message.answer(str(exc))
        return
    except asyncpg.UniqueViolationError:
        await message.answer("That X username is already linked to another member in this group.")
        return
    await message.answer(f"Your X username is saved as @{clean_username} for this group.")


async def cmd_start_session(message: Message) -> None:
    if not _is_group(message):
        await message.answer("Run this command inside your registered group.")
        return
    if not await _is_group_admin(message):
        await message.answer("Only group admins can start a session.")
        return
    try:
        session_id = await engagement.start_session(message.chat.id, message.from_user.id)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await message.answer(
        f"Engagement session #{session_id} is now open.\n\n"
        "Set your X username with /setx @username, then post your X links here. "
        "When the session ends, five submitted tweets will be selected randomly for verification."
    )


async def cmd_end_session(message: Message) -> None:
    if not _is_group(message):
        await message.answer("Run this command inside your registered group.")
        return
    if not await _is_group_admin(message):
        await message.answer("Only group admins can end a session.")
        return
    progress = await message.answer("Closing the session and checking its random sample. Nobody is penalized if API verification fails.")
    try:
        report = await engagement.finish_session(message.chat.id, message.from_user.id, message.bot)
    except ValueError as exc:
        await progress.edit_text(str(exc))
        return
    except RuntimeError as exc:
        await progress.edit_text(str(exc))
        return
    sampled_text = "\n".join(
        f"{i}. https://x.com/i/status/{item['tweet_id']}" for i, item in enumerate(report["sampled"], 1)
    )
    failed_text = "\n".join(
        f"• @{item['username']} — missing {len(item['missing'])}/{len(report['sampled'])}"
        for item in report["participants"] if not item["passed"]
    ) or "None"
    await progress.edit_text(
        f"Session #{report['session_id']} verification complete.\n\n"
        f"Tweets sampled: {len(report['sampled'])}\n"
        f"Passed: {report['passed']}\n"
        f"Failed: {report['failed']}\n\n"
        f"Random sample:\n{sampled_text}\n\n"
        f"Defaulters:\n{failed_text}"
    )


async def collect_links(message: Message) -> None:
    source_text = message.text or message.caption or ""
    if not _is_group(message) or not message.from_user or not source_text:
        return
    if not await engagement.group_is_enabled(message.chat.id):
        return
    links = extract_tweet_links(source_text)
    if not links:
        return
    saved = 0
    total = 0
    for link in links:
        try:
            inserted, total = await engagement.add_submission(
                message.chat.id, message.from_user.id, link
            )
            if inserted:
                saved += 1
        except ValueError as exc:
            await message.reply(str(exc))
            return
    if saved:
        await message.reply(f"Saved {saved} post(s) for this session. Total submitted tweets: {total}.")


def register_handlers(dispatcher: Dispatcher) -> None:
    dispatcher.message.register(cmd_start, Command("start"))
    dispatcher.message.register(cmd_status, Command("oaaketh_status"))
    dispatcher.message.register(cmd_register, Command("oaaketh_register"))
    dispatcher.message.register(cmd_setx, Command("setx"))
    dispatcher.message.register(cmd_start_session, Command("oaaketh_start"))
    dispatcher.message.register(cmd_end_session, Command("oaaketh_end"))
    dispatcher.message.register(collect_links, F.text | F.caption)
