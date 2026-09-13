from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable

from .config import get_settings
from .providers.factory import build_provider
from .prompts.generate_reply import build_generation_prompt
from .prompts.judge_reply import build_judge_prompt
from .quality import (
    deterministic_check,
    judge_pass,
    normalized_hash,
    parse_judge_json,
)
from .angles import choose_angle
from .style import creator_style
from . import repository


logger = logging.getLogger(__name__)

MIN_REPLY_WORDS = 4
MAX_REPLY_WORDS = 10


@dataclass
class GeneratedReply:
    text: str
    request_id: str
    provider: str
    model: str
    angle: str


def _random_target_words() -> int:
    """
    Uniformly choose a target length from 4 through 10 inclusive.

    Every length has the same chance, so replies do not keep clustering
    around 7-8 words.
    """
    return MIN_REPLY_WORDS + secrets.randbelow(
        MAX_REPLY_WORDS - MIN_REPLY_WORDS + 1
    )


async def generate_reply(
    *,
    telegram_id: int,
    tweet: dict,
    role: str,
) -> GeneratedReply:
    settings = get_settings()

    generator = build_provider(
        settings.REPLY_GENERATOR_PROVIDER
    )

    judge = (
        build_provider(
            settings.REPLY_JUDGE_PROVIDER
        )
        if settings.QUALITY_JUDGE_ENABLED
        else None
    )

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
        "creator",
        "admin",
        "super_admin",
    }:
        raise PermissionError(
            "Invalid Reply Bot access role."
        )

    (
        previous,
        used_angles,
        own_recent,
        policy,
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
            client_id
        ),
    )

    style = creator_style(
        telegram_id
    )

    request_id = str(
        uuid.uuid4()
    )

    failure_note: str | None = None

    max_attempts = max(
        1,
        int(
            settings.MAX_GENERATION_ATTEMPTS
        ),
    )

    for attempt in range(
        max_attempts
    ):
        angle = choose_angle(
            tweet_id,
            telegram_id,
            used_angles,
            attempt,
        )

        # Pick a fresh random target for every attempt.
        # This creates real 4-10 word variation instead of repeatedly
        # nudging the model toward the middle of the range.
        target_words = (
            _random_target_words()
        )

        (
            system_prompt,
            user_prompt,
        ) = build_generation_prompt(
            tweet_text=tweet_text,
            author_username=username,
            angle=angle,
            creator_style=style,
            client_policy=policy,
            previous_replies=previous,
            recent_creator_replies=own_recent,
            target_words=target_words,
            failure_note=failure_note,
        )

        try:
            result = await generator.complete(
                system_prompt,
                user_prompt,
                temperature=(
                    settings.GENERATION_TEMPERATURE
                ),
            )

        except Exception:
            logger.exception(
                "[GENERATOR] Provider failed "
                "request=%s attempt=%s",
                request_id,
                attempt + 1,
            )

            failure_note = (
                "The previous generation attempt failed. "
                "Produce a fresh natural reply at the requested length."
            )

            continue

        candidate = (
            result.text
            or ""
        ).strip()

        if not candidate:
            failure_note = (
                "The previous candidate was empty. "
                "Write a complete natural reply."
            )
            continue

        candidate_hash = normalized_hash(
            candidate
        )

        deterministic = deterministic_check(
            candidate,
            previous,
            target_words=target_words,
        )

        judge_json = None

        reject_reason = (
            None
            if deterministic.ok
            else (
                deterministic.reason
                or
                "deterministic_quality_failed"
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

            try:
                judged = await judge.complete(
                    judge_system,
                    judge_user,
                    temperature=(
                        settings.JUDGE_TEMPERATURE
                    ),
                )

                judge_json = parse_judge_json(
                    judged.text
                )

                judged_result = judge_pass(
                    judge_json
                )

                if not judged_result.ok:
                    reject_reason = (
                        judged_result.reason
                        or "judge_rejected"
                    )

            except Exception:
                logger.exception(
                    "[JUDGE] Judge failed "
                    "request=%s attempt=%s",
                    request_id,
                    attempt + 1,
                )

                reject_reason = (
                    "judge_failed"
                )

        accepted = (
            deterministic.ok
            and reject_reason is None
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

        failure_note = (
            f"The previous candidate failed: {reject_reason}. "
            f"Write a completely different reply. Aim for about "
            f"{target_words} words, but stay between 4 and 10 words."
        )

        previous = [
            *previous,
            candidate,
        ]

        used_angles.append(
            angle
        )

    raise RuntimeError(
        "No candidate passed Korvex quality checks. Try again."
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
