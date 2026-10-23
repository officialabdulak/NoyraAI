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

    source_overlap_reason,

    lexical_reuse_reason,

    words,

)

from .angles import choose_angle

from .style import creator_style

from . import repository





logger = logging.getLogger(__name__)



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





@dataclass

class FallbackCandidate:

    text: str

    provider: str

    model: str

    angle: str

    normalized_hash: str

    score: int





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





def _is_usable_fallback(

    candidate: str,

    min_words: int,

    max_words: int,

    *,

    source_text: str,

    previous: list[str],

) -> bool:

    """

    Final delivery fallback guard.



    Quality filters are allowed to reject wording/style, but they must not

    make the whole user request fail. A candidate can be used as a fallback

    when it is non-empty and still respects the hard Korvex length limits.

    """

    clean = (

        candidate

        or ""

    ).strip()



    if not clean:

        return False



    count = len(

        words(

            clean

        )

    )



    if count < min_words:

        return False



    if count > max_words:

        return False



    if len(clean) > 280:

        return False



    # Source-copy is a HARD rejection. Unlike style/judge failures, copied

    # tweet wording is never eligible for final fallback delivery.

    if source_overlap_reason(

        clean,

        source_text,

    ):

        return False



    # Cross-creator vocabulary reuse is also HARD. A candidate rejected for

    # recycling another creator's meaningful words must never come back as

    # the final fail-open fallback.

    if lexical_reuse_reason(

        clean,

        previous,

        source_text=source_text,

    ):

        return False



    return True





def _fallback_score(

    *,

    deterministic_ok: bool,

    judge_ok: bool | None,

    reject_reason: str | None,

) -> int:

    """

    Rank fallback candidates.



    The judge remains useful for selecting better replies, but no longer has

    the power to make a valid generation request end with no reply.

    """

    score = 0



    if deterministic_ok:

        score += 100



    if judge_ok is True:

        score += 100

    elif judge_ok is None:

        score += 25



    reason = (

        reject_reason

        or ""

    ).lower()



    # Prefer stylistically cleaner candidates when we must fall back.

    penalties = {

        "generic_phrase": 30,

        "low_value_reaction": 30,

        "modelish_opening": 20,

        "modelish_pattern": 20,

        "opening_reused": 15,

        "sequence_similarity": 15,

        "ngram_similarity": 15,

        "judge:generic": 10,

        "judge:naturalness": 8,

        "judge:relevance": 8,

        "judge:spam": 15,

        "judge:unsupported_claim": 20,

    }



    for key, penalty in penalties.items():

        if key in reason:

            score -= penalty



    return score





async def generate_reply(
    *,
    telegram_id: int,
    tweet: dict,
    role: str,
) -> GeneratedReply:
    """
    Generate one Korvex reply.

    Korvex client tweets always stay inside campaign rules and never exceed
    10 words. External tweets use the user's saved Reply Style:
    Balanced 4-7, Standard 7-11, Detailed 11-15.
    """
    from .operations import generation_guard
    await generation_guard()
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

    # Every reply uses the complete refreshed tweet plus available media/article
    # context; failure to access required context is never silently guessed.
    from .context import enrich_tweet
    try:
        tweet_text = await enrich_tweet(tweet_id, tweet_text)
    except Exception as exc:
        from .operations import on_provider_failure
        if isinstance(exc, __import__('httpx').HTTPStatusError):
            await on_provider_failure(RuntimeError(f"Vision API returned HTTP {exc.response.status_code}"), "vision")
        raise RuntimeError("Tweet context is temporarily unavailable. No reply was generated.") from exc


    client_id = tweet.get(
        "client_id"
    )

    is_client_tweet = bool(
        client_id is not None
        and str(client_id).strip()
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
        reply_style,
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
        repository.get_creator_reply_style(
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

    fallback_candidates: list[
        FallbackCandidate
    ] = []

    last_provider_error: Exception | None = None

    for attempt in range(
        max_attempts
    ):
        await generation_guard()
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
            min_words=min_reply_words,
            max_words=max_reply_words,
            reply_style=reply_style,
            is_client_tweet=is_client_tweet,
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

        except Exception as exc:
            last_provider_error = exc

            logger.exception(
                "[GENERATOR] Provider failed "
                "request=%s attempt=%s",
                request_id,
                attempt + 1,
            )

            # A failed AI request is not a creativity problem. Never silently
            # retry a billing/auth/quota failure and never supply fake text.
            from .operations import on_provider_failure
            if await on_provider_failure(exc, generator.name):
                raise RuntimeError("Reply generation temporarily paused") from exc
            failure_note = (
                "The previous generation request failed. "
                f"Return one natural reply between "
                f"{min_reply_words} and {max_reply_words} words."
            )
            continue

        candidate = (
            result.text
            or ""
        ).strip()

        if not candidate:
            failure_note = (
                "The previous candidate was empty. "
                f"Return one natural reply between "
                f"{min_reply_words} and {max_reply_words} words."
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

                judge_ok = (
                    judged_result.ok
                )

                if not judged_result.ok:
                    reject_reason = (
                        judged_result.reason
                        or "judge_rejected"
                    )

            except Exception as exc:
                from .operations import on_provider_failure
                await on_provider_failure(exc, judge.name)
                logger.exception(
                    "[JUDGE] Judge failed "
                    "request=%s attempt=%s",
                    request_id,
                    attempt + 1,
                )

                judge_ok = False
                reject_reason = "quality_judge_unavailable"

        accepted = (
            deterministic.ok
            and reject_reason is None
            and (judge is None or judge_ok is True)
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

            await generation_guard()
            return GeneratedReply(
                text=candidate,
                request_id=request_id,
                provider=result.provider,
                model=result.model,
                angle=angle,
            )

        if _is_usable_fallback(
            candidate,
            min_reply_words,
            max_reply_words,
            source_text=tweet_text,
            previous=previous,
        ):
            fallback_candidates.append(
                FallbackCandidate(
                    text=candidate,
                    provider=result.provider,
                    model=result.model,
                    angle=angle,
                    normalized_hash=candidate_hash,
                    score=_fallback_score(
                        deterministic_ok=deterministic.ok,
                        judge_ok=judge_ok,
                        reject_reason=reject_reason,
                    ),
                )
            )

        if (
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

    # Fail closed. Neither rejected candidates nor hard-coded generic replies
    # may be delivered to a creator when generation/quality checks fail.
    if last_provider_error is not None:
        raise RuntimeError("Reply generation provider unavailable") from last_provider_error
    raise RuntimeError("No candidate passed reply quality validation")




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
