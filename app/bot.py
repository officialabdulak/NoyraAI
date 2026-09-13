from __future__ import annotations

import html
import logging

from aiogram import Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from .config import get_settings
from . import repository
from .resolver import resolve_input
from .generator import generate_reply
from .twitter import reply_intent_url


logger = logging.getLogger(__name__)
router = Router()


async def role_for(telegram_id: int) -> str | None:
    """
    Resolve Reply Bot access.

    Super Admins come from Korvex Reply environment settings.
    Creators/admins come from the synchronized access_users table.
    """
    settings = get_settings()

    if telegram_id in settings.super_admin_ids:
        return "super_admin"

    row = await repository.get_access(
        telegram_id
    )

    if not row:
        return None

    if not bool(row["active"]):
        return None

    role = str(
        row["role"]
    ).strip().lower()

    if role not in {
        "creator",
        "admin",
        "super_admin",
    }:
        logger.warning(
            "[ACCESS] Invalid stored role for Telegram ID %s: %s",
            telegram_id,
            role,
        )
        return None

    return role


@router.message(CommandStart())
async def start(message: Message):
    telegram_id = message.from_user.id

    role = await role_for(
        telegram_id
    )

    if role is None:
        await message.answer(
            "Access is not active for this Korvex Reply Bot account."
        )
        return

    await message.answer(
        "Korvex Reply Bot is ready.\n\n"
        "Send a quest code like <b>#52</b> or <b>52</b>, "
        "or paste an X tweet link.\n\n"
        "Korvex Reply only suggests a reply. "
        "You choose whether to copy and post it.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("help"))
async def help_cmd(message: Message):
    await start(message)


@router.message(F.text)
async def generate_from_text(message: Message):
    telegram_id = message.from_user.id

    role = await role_for(
        telegram_id
    )

    if role is None:
        await message.answer(
            "Your Korvex Reply Bot access is not active."
        )
        return

    text = (
        message.text
        or ""
    ).strip()

    if not text:
        return

    if text.startswith("/"):
        return

    status = await message.answer(
        "Creating a reply…"
    )

    try:
        resolved = await resolve_input(
            text,
            role=role,
        )

        generated = await generate_reply(
            telegram_id=telegram_id,
            tweet=resolved.as_dict(),
            role=role,
        )

        intent = reply_intent_url(
            resolved.tweet_id
        )

        safe_intent = html.escape(
            intent,
            quote=True,
        )

        safe_reply = html.escape(
            generated.text
        )

        await status.edit_text(
            f'<a href="{safe_intent}"><b>Reply on X</b></a>\n\n'
            f"{safe_reply}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    except PermissionError as exc:
        await status.edit_text(
            str(exc)
        )

    except ValueError as exc:
        await status.edit_text(
            str(exc)
        )

    except Exception:
        logger.exception(
            "[KORVEX REPLY] Reply generation failed "
            "for Telegram ID %s",
            telegram_id,
        )

        await status.edit_text(
            "Could not generate a safe reply right now. "
            "Please try again."
        )


def build_dispatcher() -> Dispatcher:
    dispatcher = Dispatcher()

    dispatcher.include_router(
        router
    )

    return dispatcher
