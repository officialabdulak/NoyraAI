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

        # Open the actual source tweet, not an X composer/intent URL.
        tweet_url = (
            getattr(resolved, "tweet_url", None)
            or getattr(resolved, "url", None)
            or ""
        ).strip()

        if not tweet_url:
            username = (
                getattr(resolved, "author_username", None)
                or getattr(resolved, "username", None)
                or ""
            ).strip().lstrip("@")

            tweet_url = (
                f"https://x.com/{username}/status/{resolved.tweet_id}"
                if username
                else f"https://x.com/i/status/{resolved.tweet_id}"
            )

        safe_tweet_url = html.escape(
            tweet_url,
            quote=True,
        )

        # Keep the link in its own message so the generated reply is a
        # separate normal Telegram text message. This makes long-press
        # copying the reply clean and does not require any Copy button.
        await status.edit_text(
            f'<a href="{safe_tweet_url}"><b>Reply on X</b></a>',
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

        # Plain text only: easy to long-press and copy.
        await message.answer(
            generated.text,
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
