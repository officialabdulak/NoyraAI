from __future__ import annotations

import re
from dataclasses import dataclass

from .twitter import parse_tweet_url, TwitterApiIo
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


def parse_quest_code(text: str) -> str | None:
    """
    Accept Korvex quest inputs in either form:

        52
        #52

    and normalize both to:

        #52
    """
    value = (text or "").strip()

    match = re.fullmatch(
        r"#?(\d{1,12})",
        value,
    )

    if not match:
        return None

    return f"#{match.group(1)}"


async def resolve_input(
    text: str,
    *,
    role: str,
) -> ResolvedTweet:
    clean_role = (role or "").strip().lower()

    if clean_role not in {
        "creator",
        "admin",
        "super_admin",
    }:
        raise PermissionError("Invalid Reply Bot access role.")

    # ---------------------------------------------------------
    # 1. QUEST CODE
    # ---------------------------------------------------------
    quest_code = parse_quest_code(text)

    if quest_code is not None:
        row = await repository.get_tweet_by_quest(
            quest_code
        )

        if not row:
            raise ValueError(
                "Quest not found in Korvex Reply records."
            )

        # Creators must still be protected by the current
        # authoritative client state. Old cached stream history
        # must not grant access to a paused/removed client.
        if clean_role == "creator":
            client_id = row["client_id"]

            active_client = None

            if client_id:
                active_client = (
                    await repository.get_active_client_by_id(
                        str(client_id)
                    )
                )

            if not active_client:
                active_client = (
                    await repository.get_active_client_by_username(
                        str(row["client_username"])
                    )
                )

            if not active_client:
                raise PermissionError(
                    "Replies are not enabled for this client."
                )

        return _row_to_resolved(row)

    # ---------------------------------------------------------
    # 2. X TWEET LINK
    # ---------------------------------------------------------
    parsed = parse_tweet_url(text)

    if not parsed:
        raise ValueError(
            "Send a quest code like #52, or a valid X tweet link."
        )

    # ---------------------------------------------------------
    # 3. LOCAL STREAM/FALLBACK CACHE FIRST
    # ---------------------------------------------------------
    row = await repository.get_tweet_by_id(
        parsed.tweet_id
    )

    if row:
        if clean_role == "creator":
            active_client = None

            if row["client_id"]:
                active_client = (
                    await repository.get_active_client_by_id(
                        str(row["client_id"])
                    )
                )

            if not active_client:
                active_client = (
                    await repository.get_active_client_by_username(
                        str(row["client_username"])
                    )
                )

            if not active_client:
                raise PermissionError(
                    "Replies are not enabled for this client."
                )

        return _row_to_resolved(row)

    # ---------------------------------------------------------
    # 4. CREATOR AUTHORIZATION BEFORE FALLBACK API CALL
    # ---------------------------------------------------------
    client = await repository.get_active_client_by_username(
        parsed.username
    )

    if clean_role == "creator" and not client:
        raise PermissionError(
            "This tweet is not from an active Korvex client."
        )

    # Admins and Super Admins may fetch external tweets.
    # Creators only reach this point for an already-authorized
    # active Korvex client.
    api = TwitterApiIo()

    fetched = await api.fetch_tweet(
        parsed.tweet_id
    )

    fetched_text = (
        fetched.get("text")
        or ""
    ).strip()

    if not fetched_text:
        raise ValueError(
            "Tweet text could not be retrieved."
        )

    fetched_username = (
        fetched.get("username")
        or parsed.username
        or ""
    ).strip().lstrip("@")

    if not fetched_username:
        raise ValueError(
            "Tweet author could not be determined."
        )

    # ---------------------------------------------------------
    # 5. VERIFY THE ACTUAL FETCHED AUTHOR
    # ---------------------------------------------------------
    if clean_role == "creator":
        requested_username = (
            parsed.username
            .strip()
            .lstrip("@")
            .lower()
        )

        actual_username = (
            fetched_username
            .strip()
            .lstrip("@")
            .lower()
        )

        if actual_username != requested_username:
            raise PermissionError(
                "Tweet author could not be verified as the active client."
            )

        # Re-check using the actual author returned by TwitterAPI.io.
        # This protects against malformed or misleading URLs.
        verified_client = (
            await repository.get_active_client_by_username(
                actual_username
            )
        )

        if not verified_client:
            raise PermissionError(
                "This tweet is not from an active Korvex client."
            )

        client = verified_client

    # For admins, attach a client_id only if this is a known
    # currently active Korvex client. External admin lookups stay
    # client_id=None.
    elif client is None:
        client = await repository.get_active_client_by_username(
            fetched_username
        )

    client_id = (
        str(client["client_id"])
        if client
        else None
    )

    await repository.save_fallback_tweet(
        tweet_id=parsed.tweet_id,
        tweet_url=parsed.url,
        tweet_text=fetched_text,
        username=fetched_username,
        client_id=client_id,
    )

    return ResolvedTweet(
        tweet_id=parsed.tweet_id,
        tweet_url=parsed.url,
        tweet_text=fetched_text,
        client_id=client_id,
        client_username=fetched_username,
        source="twitterapi",
        quest_code=None,
    )


def _row_to_resolved(row) -> ResolvedTweet:
    return ResolvedTweet(
        tweet_id=str(row["tweet_id"]),
        tweet_url=str(row["tweet_url"]),
        tweet_text=str(row["tweet_text"]),
        client_id=(
            str(row["client_id"])
            if row["client_id"] is not None
            else None
        ),
        client_username=str(
            row["client_username"]
        ),
        source=str(
            row["source"]
        ),
        quest_code=(
            str(row["quest_code"])
            if row["quest_code"] is not None
            else None
        ),
    )
