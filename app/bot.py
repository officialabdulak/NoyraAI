from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass

from aiogram import Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from .config import get_settings
from . import repository
from .resolver import (
    ResolvedTweet,
    resolve_input,
    resolve_tweet_links,
)
from .generator import (
    GeneratedReply,
    generate_reply,
    generate_replies_batch,
)
from .twitter import extract_tweet_links


logger = logging.getLogger(__name__)
router = Router()

# Keep well below Telegram's 4096-character message ceiling so HTML
# entity markup never pushes a result chunk over the limit.
RESULT_CHUNK_LIMIT = 3600

# Update the same progress message roughly once per second.
PROGRESS_INTERVAL_SECONDS = 1.0

# Aggressive enough for fast batches without firing hundreds of model
# requests at the provider simultaneously.
GENERATION_CONCURRENCY = 24


@dataclass
class BatchItem:
    resolved: ResolvedTweet | None
    error: str | None = None


async def role_for(telegram_id: int) -> str | None:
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
        "Send a quest code like <b>10</b> or <b>#10</b>, "
        "or paste one or multiple X tweet links.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("help"))
async def help_cmd(message: Message):
    await start(message)


async def _delete_user_message(
    message: Message,
) -> None:
    """
    Best-effort deletion.

    Telegram permissions differ by chat type. If Telegram does not allow
    the bot to delete the incoming user message, processing continues.
    """
    try:
        await message.delete()
    except Exception:
        logger.debug(
            "[BATCH] Could not delete incoming message chat=%s message=%s",
            message.chat.id,
            message.message_id,
            exc_info=True,
        )


def _tweet_url(
    resolved: ResolvedTweet,
) -> str:
    url = (
        resolved.tweet_url
        or ""
    ).strip()

    if url:
        return url

    username = (
        resolved.client_username
        or ""
    ).strip().lstrip("@")

    if username:
        return (
            f"https://x.com/"
            f"{username}/status/{resolved.tweet_id}"
        )

    return (
        f"https://x.com/i/status/"
        f"{resolved.tweet_id}"
    )


def _result_block(
    resolved: ResolvedTweet,
    generated: GeneratedReply,
    number: int | None = None,
) -> str:
    safe_url = html.escape(
        _tweet_url(resolved),
        quote=True,
    )

    safe_reply = html.escape(
        generated.text.strip()
    )

    # One result block:
    #
    # Reply on 𝕏   <- clickable original tweet link
    # reply text   <- Telegram code area for easy tap/long-press copying
    prefix = (
        f"{number}. "
        if number is not None
        else ""
    )

    return (
        f'{prefix}<a href="{safe_url}"><b>Reply on 𝕏</b></a>\n\n'
        f"<code>{safe_reply}</code>"
    )


def _split_result_blocks(
    blocks: list[str],
) -> list[str]:
    """
    Split only between complete tweet/reply blocks.
    A reply block is never cut in half.
    """
    if not blocks:
        return []

    chunks: list[str] = []
    current = ""

    for block in blocks:
        candidate = (
            block
            if not current
            else f"{current}\n\n{block}"
        )

        if (
            current
            and len(candidate) > RESULT_CHUNK_LIMIT
        ):
            chunks.append(current)
            current = block
        else:
            current = candidate

    if current:
        chunks.append(current)

    return chunks


async def _progress_loop(
    status: Message,
    total: int,
    state: dict,
    done: asyncio.Event,
) -> None:
    last_value = -1

    while not done.is_set():
        completed = int(
            state.get(
                "completed",
                0,
            )
        )

        if completed != last_value:
            try:
                await status.edit_text(
                    f"Processing {total} tweets... "
                    f"{completed}/{total}"
                )
                last_value = completed
            except Exception:
                logger.debug(
                    "[BATCH] Progress edit failed",
                    exc_info=True,
                )

        try:
            await asyncio.wait_for(
                done.wait(),
                timeout=PROGRESS_INTERVAL_SECONDS,
            )
        except asyncio.TimeoutError:
            pass


async def _handle_single_non_link(
    *,
    message: Message,
    status: Message,
    text: str,
    role: str,
    telegram_id: int,
) -> None:
    """
    Preserve single quest-code support.
    """
    resolved = await resolve_input(
        text,
        role=role,
    )

    generated = await generate_reply(
        telegram_id=telegram_id,
        tweet=resolved.as_dict(),
        role=role,
    )

    await status.edit_text(
        _result_block(
            resolved,
            generated,
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def _handle_link_batch(
    *,
    message: Message,
    role: str,
    telegram_id: int,
    links: list[str],
) -> None:
    total = len(links)

    status = await message.answer(
        f"Processing {total} tweets... 0/{total}"
    )

    # The user specifically asked for the pasted link message to disappear
    # once the bot has entered the processing flow.
    await _delete_user_message(
        message
    )

    state = {
        "completed": 0,
    }

    done = asyncio.Event()

    progress_task = asyncio.create_task(
        _progress_loop(
            status,
            total,
            state,
            done,
        )
    )

    try:
        resolved_results = await resolve_tweet_links(
            links,
            role=role,
        )

        valid: list[
            tuple[int, ResolvedTweet]
        ] = []

        errors: dict[int, str] = {}

        for index, item in enumerate(
            resolved_results
        ):
            if isinstance(
                item,
                ResolvedTweet,
            ):
                valid.append(
                    (
                        index,
                        item,
                    )
                )
            else:
                errors[index] = str(
                    item
                    or "Could not resolve tweet."
                )

        # Resolution failures are already finished jobs.
        state["completed"] = len(
            errors
        )

        # For a single rejected link, do not show the generic batch-completed
        # summary. Give the creator the actual reason immediately.
        if total == 1 and 0 in errors:
            raw_error = (
                errors[0]
                or "Could not resolve this tweet."
            ).strip()

            if raw_error.startswith(
                "PERMISSION:"
            ):
                detail = raw_error.split(
                    ":",
                    1,
                )[1].strip()

                clear_message = (
                    detail
                    or
                    "This tweet is not from an active Korvex client. "
                    "Creators can only generate replies for active Korvex client tweets."
                )
            else:
                clear_message = raw_error

            state["completed"] = total
            done.set()

            try:
                await progress_task
            except asyncio.CancelledError:
                pass

            try:
                await status.edit_text(
                    clear_message
                )
            except Exception:
                logger.debug(
                    "[BATCH] Single-link error message edit failed",
                    exc_info=True,
                )

            return

        async def on_generation_done(
            _index: int,
            _reply: GeneratedReply | None,
            _error: Exception | None,
        ) -> None:
            state["completed"] = min(
                total,
                int(
                    state.get(
                        "completed",
                        0,
                    )
                ) + 1,
            )

        generated = await generate_replies_batch(
            telegram_id=telegram_id,
            items=[
                resolved.as_dict()
                for _, resolved in valid
            ],
            role=role,
            concurrency=GENERATION_CONCURRENCY,
            on_done=on_generation_done,
        )

        completed: list[
            tuple[int, ResolvedTweet, GeneratedReply]
        ] = []

        for (
            (original_index, resolved),
            result,
        ) in zip(
            valid,
            generated,
        ):
            if isinstance(
                result,
                GeneratedReply,
            ):
                completed.append(
                    (
                        original_index,
                        resolved,
                        result,
                    )
                )
            else:
                errors[
                    original_index
                ] = str(
                    result
                    or
                    "Could not generate reply."
                )

        # Preserve the user's original link order even though generation
        # completes concurrently.
        completed.sort(
            key=lambda item: item[0]
        )

        blocks = [
            _result_block(
                resolved,
                generated_reply,
                number=display_number,
            )
            for display_number, (
                _,
                resolved,
                generated_reply,
            ) in enumerate(
                completed,
                start=1,
            )
        ]

        state["completed"] = total

        done.set()

        try:
            await progress_task
        except asyncio.CancelledError:
            pass

        success_count = len(
            completed
        )

        failed_count = total - success_count

        final_status = (
            f"Completed {total}/{total}"
            if failed_count == 0
            else (
                f"Completed {total}/{total}\n"
                f"{success_count} replies ready, "
                f"{failed_count} failed."
            )
        )

        try:
            await status.edit_text(
                final_status
            )
        except Exception:
            logger.debug(
                "[BATCH] Final progress edit failed",
                exc_info=True,
            )

        for chunk in _split_result_blocks(
            blocks
        ):
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        if not blocks:
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=(
                    "No replies could be generated "
                    "for this batch."
                ),
            )

    finally:
        done.set()

        if not progress_task.done():
            progress_task.cancel()

            try:
                await progress_task
            except asyncio.CancelledError:
                pass


@router.message(F.text)
async def generate_from_text(
    message: Message,
):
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

    links = extract_tweet_links(
        text
    )

    # Batch mode: one or more X links anywhere in the same Telegram text.
    # They do not need blank lines or separators.
    if links:
        try:
            await _handle_link_batch(
                message=message,
                role=role,
                telegram_id=telegram_id,
                links=links,
            )
        except Exception:
            logger.exception(
                "[KORVEX REPLY] Batch generation failed "
                "for Telegram ID %s",
                telegram_id,
            )

            await message.bot.send_message(
                chat_id=message.chat.id,
                text=(
                    "Could not complete this reply batch "
                    "right now. Please try again."
                ),
            )

        return

    # No X links were found. Keep the existing quest-code flow.
    status = await message.answer(
        "Creating a reply…"
    )

    try:
        await _handle_single_non_link(
            message=message,
            status=status,
            text=text,
            role=role,
            telegram_id=telegram_id,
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
