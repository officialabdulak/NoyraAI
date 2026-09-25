from __future__ import annotations

import re
from dataclasses import dataclass

from .twitter import (
    canonical_tweet_url,
    parse_tweet_url,
    TwitterApiIo,
)
from . import repository


@dataclass
class ResolvedTweet:
    tweet_id: str
    tweet_url: str
    tweet_text: str
    client_id: str | None
    client_username: str
    source: str
    quest_code: str | None = None

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def parse_quest_code(
    text: str,
) -> str | None:
    value = (
        text
        or ""
    ).strip()

    match = re.fullmatch(
        r"#?(\d{1,12})",
        value,
    )

    if not match:
        return None

    return (
        f"#{match.group(1)}"
    )


def _clean_role(
    role: str,
) -> str:
    clean = (
        role
        or ""
    ).strip().lower()

    if clean not in {
        "creator",
        "admin",
        "super_admin",
    }:
        raise PermissionError(
            "Invalid Reply Bot access role."
        )

    return clean


async def resolve_input(
    text: str,
    *,
    role: str,
) -> ResolvedTweet:
    clean_role = _clean_role(
        role
    )

    creator_external_allowed = (
        clean_role == "creator"
        and await repository.get_creator_external_replies_allowed()
    )

    quest_code = parse_quest_code(
        text
    )

    if quest_code is not None:
        row = await repository.get_tweet_by_quest(
            quest_code
        )

        if not row:
            raise ValueError(
                "Quest not found in Korvex Reply records."
            )

        if clean_role == "creator" and not creator_external_allowed:
            active_client = None

            if row["client_id"]:
                active_client = (
                    await repository.get_active_client_by_id(
                        str(
                            row["client_id"]
                        )
                    )
                )

            if not active_client:
                active_client = (
                    await repository.get_active_client_by_username(
                        str(
                            row["client_username"]
                        )
                    )
                )

            if not active_client:
                raise PermissionError(
                    "Replies are not enabled for this client."
                )

        return _row_to_resolved(
            row
        )

    results = await resolve_tweet_links(
        [
            text
        ],
        role=clean_role,
    )

    if not results:
        raise ValueError(
            "Send a quest code like #52, or a valid X tweet link."
        )

    first = results[0]

    if isinstance(
        first,
        ResolvedTweet,
    ):
        return first

    message = str(
        first
        or
        "Tweet could not be resolved."
    )

    if message.startswith(
        "PERMISSION:"
    ):
        raise PermissionError(
            message.removeprefix(
                "PERMISSION:"
            ).strip()
        )

    raise ValueError(
        message
    )


async def resolve_tweet_links(
    links: list[str],
    *,
    role: str,
) -> list[
    ResolvedTweet | str
]:
    """
    Resolve a batch of X links while preserving input order.

    - Cached stream tweets are used first.
    - Missing tweets are fetched from TwitterAPI.io in batches.
    - Creator authorization is checked before fallback fetches.
    - Current client state remains authoritative.
    """
    clean_role = _clean_role(
        role
    )

    creator_external_allowed = (
        clean_role == "creator"
        and await repository.get_creator_external_replies_allowed()
    )

    parsed_items = []

    for link in links:
        parsed = parse_tweet_url(
            link
        )

        parsed_items.append(
            parsed
        )

    valid_parsed = [
        item
        for item in parsed_items
        if item is not None
    ]

    if not valid_parsed:
        return [
            "Invalid X tweet link."
            for _ in links
        ]

    tweet_ids = [
        item.tweet_id
        for item in valid_parsed
    ]

    cached = await repository.get_tweets_by_ids(
        tweet_ids
    )

    # Bulk-load active clients once instead of one DB query per tweet.
    cached_client_ids = [
        str(
            row["client_id"]
        )
        for row in cached.values()
        if row[
            "client_id"
        ] is not None
    ]

    cached_usernames = [
        str(
            row["client_username"]
        )
        for row in cached.values()
        if row[
            "client_username"
        ]
    ]

    requested_usernames = [
        item.username
        for item in valid_parsed
    ]

    active_by_id = (
        await repository.get_active_clients_by_ids(
            cached_client_ids
        )
    )

    active_by_username = (
        await repository.get_active_clients_by_usernames(
            [
                *cached_usernames,
                *requested_usernames,
            ]
        )
    )

    resolved_by_id: dict[
        str,
        ResolvedTweet,
    ] = {}

    errors_by_id: dict[
        str,
        str,
    ] = {}

    missing = []

    parsed_by_id = {
        item.tweet_id: item
        for item in valid_parsed
    }

    for item in valid_parsed:
        row = cached.get(
            item.tweet_id
        )

        if row is None:
            missing.append(
                item
            )
            continue

        if clean_role == "creator" and not creator_external_allowed:
            active_client = None

            if row[
                "client_id"
            ] is not None:
                active_client = active_by_id.get(
                    str(
                        row["client_id"]
                    )
                )

            if not active_client:
                active_client = active_by_username.get(
                    repository.norm_username(
                        str(
                            row[
                                "client_username"
                            ]
                        )
                    )
                )

            if not active_client:
                errors_by_id[
                    item.tweet_id
                ] = (
                    "PERMISSION: Replies are not enabled "
                    "for this client."
                )
                continue

        resolved_by_id[
            item.tweet_id
        ] = _row_to_resolved(
            row
        )

    # Before paying for fallback requests, reject creator links whose URL
    # username is not an active Reply-enabled client.
    fetchable = []

    for item in missing:
        if clean_role == "creator" and not creator_external_allowed:
            requested_norm = (
                repository.norm_username(
                    item.username
                )
            )

            if (
                requested_norm
                not in active_by_username
            ):
                errors_by_id[
                    item.tweet_id
                ] = (
                    "PERMISSION: This tweet is not from "
                    "an active Korvex client."
                )
                continue

        fetchable.append(
            item
        )

    if fetchable:
        api = TwitterApiIo()

        try:
            fetched_map = await api.fetch_tweets(
                [
                    item.tweet_id
                    for item in fetchable
                ]
            )
        except Exception:
            fetched_map = {}

            for item in fetchable:
                errors_by_id[
                    item.tweet_id
                ] = (
                    "Tweet lookup temporarily failed. "
                    "Please retry this link."
                )

        to_save: list[
            dict
        ] = []

        # If admins fetch a known active client that did not appear in the
        # original username list, bulk-load those actual returned usernames.
        fetched_usernames = [
            str(
                item.get(
                    "username"
                )
                or ""
            ).strip().lstrip("@")
            for item in fetched_map.values()
            if item.get(
                "username"
            )
        ]

        if fetched_usernames:
            extra_active = (
                await repository.get_active_clients_by_usernames(
                    fetched_usernames
                )
            )

            active_by_username.update(
                extra_active
            )

        for item in fetchable:
            fetched = fetched_map.get(
                item.tweet_id
            )

            if not fetched:
                errors_by_id[
                    item.tweet_id
                ] = (
                    "Tweet text could not be retrieved."
                )
                continue

            fetched_text = (
                fetched.get(
                    "text"
                )
                or ""
            ).strip()

            fetched_username = (
                fetched.get(
                    "username"
                )
                or item.username
                or ""
            ).strip().lstrip("@")

            if not fetched_text:
                errors_by_id[
                    item.tweet_id
                ] = (
                    "Tweet text could not be retrieved."
                )
                continue

            if not fetched_username:
                errors_by_id[
                    item.tweet_id
                ] = (
                    "Tweet author could not be determined."
                )
                continue

            requested_norm = (
                repository.norm_username(
                    item.username
                )
            )

            actual_norm = (
                repository.norm_username(
                    fetched_username
                )
            )

            client = active_by_username.get(
                actual_norm
            )

            if clean_role == "creator" and not creator_external_allowed:
                if (
                    actual_norm
                    != requested_norm
                ):
                    errors_by_id[
                        item.tweet_id
                    ] = (
                        "PERMISSION: Tweet author could not "
                        "be verified as the active client."
                    )
                    continue

                if not client:
                    errors_by_id[
                        item.tweet_id
                    ] = (
                        "PERMISSION: This tweet is not from "
                        "an active Korvex client."
                    )
                    continue

            client_id = (
                str(
                    client["client_id"]
                )
                if client
                else None
            )

            tweet_url = canonical_tweet_url(
                fetched_username,
                item.tweet_id,
            )

            resolved = ResolvedTweet(
                tweet_id=item.tweet_id,
                tweet_url=tweet_url,
                tweet_text=fetched_text,
                client_id=client_id,
                client_username=fetched_username,
                source="twitterapi",
                quest_code=None,
            )

            resolved_by_id[
                item.tweet_id
            ] = resolved

            to_save.append(
                {
                    "tweet_id": item.tweet_id,
                    "tweet_url": tweet_url,
                    "tweet_text": fetched_text,
                    "username": fetched_username,
                    "client_id": client_id,
                }
            )

        await repository.save_fallback_tweets(
            to_save
        )

    output: list[
        ResolvedTweet | str
    ] = []

    for parsed in parsed_items:
        if parsed is None:
            output.append(
                "Invalid X tweet link."
            )
            continue

        resolved = resolved_by_id.get(
            parsed.tweet_id
        )

        if resolved:
            output.append(
                resolved
            )
            continue

        output.append(
            errors_by_id.get(
                parsed.tweet_id,
                "Tweet could not be resolved.",
            )
        )

    return output


def _row_to_resolved(
    row,
) -> ResolvedTweet:
    return ResolvedTweet(
        tweet_id=str(
            row["tweet_id"]
        ),
        tweet_url=str(
            row["tweet_url"]
        ),
        tweet_text=str(
            row["tweet_text"]
        ),
        client_id=(
            str(
                row["client_id"]
            )
            if row[
                "client_id"
            ] is not None
            else None
        ),
        client_username=str(
            row[
                "client_username"
            ]
        ),
        source=str(
            row["source"]
        ),
        quest_code=(
            str(
                row["quest_code"]
            )
            if row[
                "quest_code"
            ] is not None
            else None
        ),
    )
