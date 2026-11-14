from __future__ import annotations



import asyncio
import html

from aiogram import Bot

import inspect

import logging

import secrets

import uuid

from dataclasses import dataclass

from typing import Awaitable, Callable



from .config import get_settings

from .providers.factory import build_provider
from .providers.base import ProviderAPIError, sanitize_error_body

from .prompts.generate_reply import build_generation_prompt, build_custom_generation_prompt

from .prompts.judge_reply import build_judge_prompt

from .quality import (

    deterministic_check,

    judge_pass,

    normalized_hash,

    parse_judge_json,

    source_overlap_reason,

    lexical_reuse_reason,

    words,

)

from .angles import choose_angle

from .style import creator_style

from . import repository





logger = logging.getLogger(__name__)





async def _provider_generation_paused() -> bool:
    return (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true"


async def _pause_after_provider_error(exc: ProviderAPIError, request_id: str) -> None:
    status = f"HTTP {exc.status_code}" if exc.status_code is not None else "transport error"
    body = sanitize_error_body(exc.response_body)
    incident = f"Provider: {exc.provider}\nStatus: {status}\nError: {str(exc)}"
    if body:
        incident += f"\nResponse: {body}"
    first = await repository.pause_generation(incident)
    if not first:
        return
    settings = get_settings()
    if not settings.super_admin_ids:
        logger.error("[PROVIDER INCIDENT] No Super Admin IDs configured: %s", incident)
        return
    notice = (
        "<b>Noyra AI provider incident</b>\n\n"
        f"Request: <code>{html.escape(request_id)}</code>\n"
        f"Provider: <b>{html.escape(exc.provider)}</b>\n"
        f"Model: <code>{html.escape(str(exc.model or 'unknown'))}</code>\n"
        f"Status: <b>{html.escape(status)}</b>\n"
        f"Error: <code>{html.escape(str(exc))}</code>"
    )
    if body:
        notice += f"\n\n<b>Sanitized provider response</b>\n<code>{html.escape(body[:2500])}</code>"
    bot = Bot(token=settings.BOT_TOKEN)
    try:
        for admin_id in settings.super_admin_ids:
            try:
                await bot.send_message(admin_id, notice, parse_mode="HTML")
            except Exception:
                logger.exception("[PROVIDER INCIDENT] Could not notify Super Admin %s", admin_id)
    finally:
        await bot.session.close()


MIN_REPLY_WORDS = 4

CLIENT_MAX_REPLY_WORDS = 10

REPLY_STYLE_RANGES = {
    "balanced": (4, 7),
    "standard": (7, 11),
    "detailed": (11, 15),
}





@dataclass

class GeneratedReply:

    text: str

    request_id: str

    provider: str

    model: str

    angle: str








def _random_target_words(
    min_words: int,
    max_words: int,
) -> int:
    clean_min = max(1, int(min_words))
    clean_max = max(clean_min, int(max_words))
    return clean_min + secrets.randbelow(
        clean_max - clean_min + 1
    )


def _reply_bounds(
    *,
    is_client_tweet: bool,
    reply_style: str,
    configured_client_max: int,
) -> tuple[int, int]:
    if is_client_tweet:
        return (
            MIN_REPLY_WORDS,
            min(
                CLIENT_MAX_REPLY_WORDS,
                max(
                    MIN_REPLY_WORDS,
                    int(configured_client_max),
                ),
            ),
        )

    return REPLY_STYLE_RANGES.get(
        (reply_style or "balanced").strip().lower(),
        REPLY_STYLE_RANGES["balanced"],
    )





async def generate_reply(
    *,
    telegram_id: int,
    tweet: dict,
    role: str,
) -> GeneratedReply:
    """
    Generate one Noyra reply.

    Replies for legacy campaign tweets remain within campaign rules and never exceed
    10 words. External tweets use the user's saved Reply Style:
    Balanced 4-7, Standard 7-11, Detailed 11-15.
    """
    settings = get_settings()
    mode = await repository.get_creator_reply_mode(telegram_id, role)
    request_id = str(uuid.uuid4())

    if await _provider_generation_paused():
        raise RuntimeError("Noyra AI reply generation is temporarily paused. Please try again later.")

    try:
        generator = build_provider(settings.REPLY_GENERATOR_PROVIDER)
    except Exception as exc:
        error = ProviderAPIError(settings.REPLY_GENERATOR_PROVIDER, f"provider configuration error: {exc}")
        await _pause_after_provider_error(error, request_id)
        raise error from exc

    try:
        judge = (
            build_provider(settings.REPLY_JUDGE_PROVIDER)
            if mode in {"plus", "ultra"} and settings.QUALITY_JUDGE_ENABLED
            else None
        )
    except Exception as exc:
        error = ProviderAPIError(settings.REPLY_JUDGE_PROVIDER, f"judge configuration error: {exc}")
        await _pause_after_provider_error(error, request_id)
        raise error from exc

    tweet_id = str(
        tweet["tweet_id"]
    )

    tweet_text = str(
        tweet["tweet_text"]
    ).strip()

    username = str(
        tweet["client_username"]
    ).strip().lstrip("@")

    client_id = tweet.get(
        "client_id"
    )

    # Public beta generation is not restricted by legacy client policies.
    is_client_tweet = False

    if not tweet_id:
        raise ValueError(
            "Tweet ID is missing."
        )

    if not tweet_text:
        raise ValueError(
            "Tweet text is missing."
        )

    if not username:
        raise ValueError(
            "Tweet author is missing."
        )

    clean_role = (
        role
        or ""
    ).strip().lower()

    if clean_role not in {
        "user",
        "creator",
        "admin",
        "super_admin",
    }:
        raise PermissionError(
            "Invalid Noyra account role."
        )

    (
        previous,
        used_angles,
        own_recent,
        policy,
        reply_style,
        custom_prompt,
    ) = await asyncio.gather(
        repository.get_previous_replies(
            tweet_id
        ),
        repository.get_used_angles(
            tweet_id
        ),
        repository.get_recent_creator_replies(
            telegram_id
        ),
        repository.get_client_policy(
            client_id if is_client_tweet else None
        ),
        repository.get_creator_reply_style(
            telegram_id
        ),
        repository.get_creator_custom_prompt(
            telegram_id
        ),
    )

    reply_style = (
        reply_style
        or "balanced"
    ).strip().lower()

    style = creator_style(
        telegram_id
    )

    if isinstance(
        style,
        dict,
    ):
        style = {
            **style,
            "reply_style": reply_style,
            "custom_instructions": custom_prompt if mode == "custom" else "",
        }
    else:
        style = {
            "reply_style": reply_style,
        }

    min_reply_words, max_reply_words = _reply_bounds(
        is_client_tweet=is_client_tweet,
        reply_style=reply_style,
        configured_client_max=int(
            settings.MAX_REPLY_WORDS
        ),
    )

    failure_note: str | None = None

    if mode == "custom":
        if not custom_prompt or not str(custom_prompt).strip():
            raise RuntimeError(
                "Custom mode is enabled, but no custom reply prompt is saved. "
                "Add your prompt in My Persona before generating replies."
            )
        # Custom instructions control style and length; the only length ceiling
        # here is the X character limit enforced below.
        min_reply_words, max_reply_words = 1, 60

    max_attempts = {
        "basic": 5,
        "custom": 5,
        "plus": 3,
        "ultra": max(4, int(settings.MAX_GENERATION_ATTEMPTS)),
    }[mode]

    last_provider_error: Exception | None = None
    last_reject_reason: str | None = None

    for attempt in range(
        max_attempts
    ):
        angle = choose_angle(
            tweet_id,
            telegram_id,
            used_angles,
            attempt,
        )

        target_words = _random_target_words(
            min_reply_words,
            max_reply_words,
        )

        if mode == "custom":
            system_prompt, user_prompt = build_custom_generation_prompt(
                tweet_text=tweet_text,
                author_username=username,
                custom_prompt=str(custom_prompt),
                previous_replies=previous,
                failure_note=failure_note,
            )
        else:
            system_prompt, user_prompt = build_generation_prompt(
                tweet_text=tweet_text,
                author_username=username,
                angle=angle,
                creator_style=style,
                client_policy=policy,
                previous_replies=previous,
                recent_creator_replies=own_recent,
                target_words=target_words,
                min_words=min_reply_words,
                max_words=max_reply_words,
                reply_style=reply_style,
                is_client_tweet=is_client_tweet,
                failure_note=failure_note,
            )

        if await _provider_generation_paused():
            raise RuntimeError("Noyra AI reply generation is temporarily paused. Please try again.")

        try:
            result = await generator.complete(
                system_prompt,
                user_prompt,
                temperature=(
                    settings.GENERATION_TEMPERATURE
                ),
            )

            try:
                await repository.save_provider_usage(
                    request_id=request_id, telegram_id=telegram_id,
                    provider=result.provider, model=result.model,
                    request_type="generation", mode=mode,
                    input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                    total_tokens=result.total_tokens,
                    cache_hit_input_tokens=result.cache_hit_input_tokens,
                    cache_miss_input_tokens=result.cache_miss_input_tokens,
                )
            except Exception:
                logger.exception("[USAGE] Could not persist generation usage request=%s", request_id)

        except ProviderAPIError as exc:
            logger.exception("[GENERATOR] Provider API failure; pausing request=%s", request_id)
            await _pause_after_provider_error(exc, request_id)
            raise

        except Exception as exc:
            last_provider_error = exc

            logger.exception(
                "[GENERATOR] Provider failed "
                "request=%s attempt=%s",
                request_id,
                attempt + 1,
            )

            failure_note = (
                "The previous generation request failed. Follow the saved custom prompt "
                "and try again with one usable reply."
                if mode == "custom"
                else (
                    "The previous generation request failed. "
                    f"Return one natural reply between "
                    f"{min_reply_words} and {max_reply_words} words."
                )
            )
            continue

        candidate = (
            result.text
            or ""
        ).strip()

        if not candidate:
            failure_note = (
                "The previous candidate was empty. Follow the saved custom prompt "
                "and return one usable reply."
                if mode == "custom"
                else (
                    "The previous candidate was empty. "
                    f"Return one natural reply between "
                    f"{min_reply_words} and {max_reply_words} words."
                )
            )
            continue

        candidate_hash = normalized_hash(
            candidate
        )

        deterministic = deterministic_check(
            candidate,
            previous,
            target_words=target_words,
            source_text=tweet_text,
            min_words=min_reply_words,
            max_words=max_reply_words,
            custom_mode=(mode == "custom"),
            basic_mode=(mode == "basic"),
        )

        judge_json = None
        judge_ok: bool | None = None

        reject_reason = (
            None
            if deterministic.ok
            else (
                deterministic.reason
                or "deterministic_quality_failed"
            )
        )

        if (
            deterministic.ok
            and judge is not None
        ):
            (
                judge_system,
                judge_user,
            ) = build_judge_prompt(
                tweet_text,
                candidate,
                previous,
                policy,
            )

            if await _provider_generation_paused():
                raise RuntimeError("Noyra AI reply generation is temporarily paused. Please try again later.")

            try:
                judged = await judge.complete(
                    judge_system,
                    judge_user,
                    temperature=(
                        settings.JUDGE_TEMPERATURE
                    ),
                )

                try:
                    await repository.save_provider_usage(
                        request_id=request_id, telegram_id=telegram_id,
                        provider=judged.provider, model=judged.model,
                        request_type="judge", mode=mode,
                        input_tokens=judged.input_tokens, output_tokens=judged.output_tokens,
                        total_tokens=judged.total_tokens,
                    )
                except Exception:
                    logger.exception("[USAGE] Could not persist judge usage request=%s", request_id)

                judge_json = parse_judge_json(
                    judged.text
                )

                judged_result = judge_pass(
                    judge_json
                )

                judge_ok = (
                    judged_result.ok
                )

                if not judged_result.ok:
                    reject_reason = (
                        judged_result.reason
                        or "judge_rejected"
                    )

            except ProviderAPIError as exc:
                logger.exception("[JUDGE] Judge API failure; pausing request=%s", request_id)
                await _pause_after_provider_error(exc, request_id)
                raise

            except Exception as exc:
                logger.exception(
                    "[JUDGE] Judge failed; candidate will not be accepted "
                    "request=%s attempt=%s",
                    request_id,
                    attempt + 1,
                )
                raise RuntimeError(
                    "Quality judge failed; candidate was not accepted."
                ) from exc

        accepted = (
            deterministic.ok
            and reject_reason is None
        )

        if reject_reason:
            last_reject_reason = reject_reason
            logger.warning(
                "[GENERATOR] Candidate rejected request=%s tweet=%s mode=%s attempt=%s/%s "
                "reason=%s words=%s allowed=%s-%s",
                request_id,
                tweet_id,
                mode,
                attempt + 1,
                max_attempts,
                reject_reason,
                len(words(candidate)),
                min_reply_words,
                max_reply_words,
            )

        await repository.save_attempt(
            request_id=request_id,
            telegram_id=telegram_id,
            tweet_id=tweet_id,
            provider=result.provider,
            model=result.model,
            angle=angle,
            candidate_text=candidate,
            normalized_hash=candidate_hash,
            accepted=accepted,
            reject_reason=reject_reason,
            judge_json=judge_json,
        )

        if accepted:
            await repository.save_delivered(
                request_id=request_id,
                telegram_id=telegram_id,
                tweet_id=tweet_id,
                reply_text=candidate,
                normalized_hash=candidate_hash,
                angle=angle,
                provider=result.provider,
            )

            return GeneratedReply(
                text=candidate,
                request_id=request_id,
                provider=result.provider,
                model=result.model,
                angle=angle,
            )

        if mode == "custom":
            failure_note = (
                "The previous candidate failed an output-integrity check: "
                f"{reject_reason or 'quality check'}. Follow the saved custom prompt "
                "and produce a different valid reply."
            )

        elif (
            reject_reason
            and reject_reason.startswith(
                "source_copy:"
            )
        ):
            failure_note = (
                "The previous reply copied wording from the source post. "
                "React in completely fresh wording and stay between "
                f"{min_reply_words} and {max_reply_words} words."
            )

        elif (
            reject_reason
            and reject_reason.startswith(
                "vocabulary_reused:"
            )
        ):
            repeated_words = reject_reason.split(
                ":",
                1,
            )[1]

            failure_note = (
                "The previous reply reused vocabulary already used by other "
                f"creators: {repeated_words}. Use a genuinely different "
                "conversational angle and natural wording. Stay between "
                f"{min_reply_words} and {max_reply_words} words."
            )

        else:
            failure_note = (
                f"The previous reply was rejected for: "
                f"{reject_reason or 'quality'}. "
                "Write a genuinely different, natural reply between "
                f"{min_reply_words} and {max_reply_words} words. "
                f"Aim around {target_words} words."
            )

        previous = [
            *previous,
            candidate,
        ]

        used_angles.append(
            angle
        )

    if last_provider_error is not None:
        raise RuntimeError(
            "Reply provider did not return a usable reply."
        ) from last_provider_error

    if last_reject_reason:
        raise RuntimeError(
            f"Ultra/reply quality checks rejected every candidate. Last reason: {last_reject_reason}"
            if mode == "ultra"
            else f"Reply quality checks rejected every candidate. Last reason: {last_reject_reason}"
        )

    raise RuntimeError(
        "Reply provider did not return a usable reply after all generation attempts."
    )





async def generate_replies_batch(

    *,

    telegram_id: int,

    items: list[dict],

    role: str,

    concurrency: int = 24,

    on_done: Callable[

        [

            int,

            GeneratedReply | None,

            Exception | None,

        ],

        Awaitable[None] | None,

    ] | None = None,

) -> list[

    GeneratedReply | Exception

]:

    if not items:

        return []



    semaphore = asyncio.Semaphore(

        max(

            1,

            int(

                concurrency

            ),

        )

    )



    results: list[

        GeneratedReply | Exception | None

    ] = [

        None

        for _ in items

    ]



    async def worker(

        index: int,

        item: dict,

    ) -> None:

        generated: GeneratedReply | None = None

        error: Exception | None = None



        try:

            async with semaphore:

                generated = await generate_reply(

                    telegram_id=telegram_id,

                    tweet=item,

                    role=role,

                )



            results[

                index

            ] = generated



        except Exception as exc:

            error = exc

            results[

                index

            ] = exc



            logger.warning(

                "[BATCH] Reply failed index=%s tweet=%s error=%s",

                index,

                item.get(

                    "tweet_id"

                ),

                exc,

            )



        finally:

            if on_done is not None:

                try:

                    callback_result = on_done(

                        index,

                        generated,

                        error,

                    )



                    if inspect.isawaitable(

                        callback_result

                    ):

                        await callback_result



                except Exception:

                    logger.exception(

                        "[BATCH] Progress callback failed"

                    )



    await asyncio.gather(

        *[

            asyncio.create_task(

                worker(

                    index,

                    item,

                )

            )

            for index, item in enumerate(

                items

            )

        ]

    )



    return [

        (

            result

            if result is not None

            else RuntimeError(

                "Reply generation did not return a result."

            )

        )

        for result in results

    ]
