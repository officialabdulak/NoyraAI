from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from .config import get_settings


TWEET_RE = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com)/"
    r"(?P<username>[A-Za-z0-9_]+)/status/(?P<tweet_id>\d+)",
    re.IGNORECASE,
)


@dataclass
class ParsedTweetUrl:
    username: str
    tweet_id: str
    url: str


def canonical_tweet_url(
    username: str,
    tweet_id: str,
) -> str:
    """
    Build the canonical URL for the original X post.
    """
    clean_username = (
        username
        or ""
    ).strip().lstrip("@")

    if clean_username:
        return (
            f"https://x.com/"
            f"{clean_username}/status/{tweet_id}"
        )

    return f"https://x.com/i/status/{tweet_id}"


def parse_tweet_url(
    text: str,
) -> ParsedTweetUrl | None:
    match = TWEET_RE.search(
        (text or "").strip()
    )

    if not match:
        return None

    username = match.group(
        "username"
    )

    tweet_id = match.group(
        "tweet_id"
    )

    return ParsedTweetUrl(
        username=username,
        tweet_id=tweet_id,
        url=canonical_tweet_url(
            username,
            tweet_id,
        ),
    )


class TwitterApiIo:
    """
    Isolated TwitterAPI.io adapter.

    Korvex Reply uses this only as a fallback when a requested tweet
    is not already available from the Korvex production stream/cache.

    Endpoint/base URL remain configurable so provider-side endpoint
    changes do not require changes to the rest of the bot.
    """

    def __init__(self):
        settings = get_settings()

        self.api_key = (
            settings.TWITTERAPI_IO_API_KEY
        )

        self.base_url = (
            settings.TWITTERAPI_IO_BASE_URL
            .strip()
            .rstrip("/")
        )

        self.endpoint = (
            settings.TWITTERAPI_IO_TWEET_ENDPOINT
            .strip()
        )

    async def fetch_tweet(
        self,
        tweet_id: str,
    ) -> dict:
        if not self.api_key:
            raise RuntimeError(
                "TWITTERAPI_IO_API_KEY is not configured"
            )

        if not self.base_url:
            raise RuntimeError(
                "TWITTERAPI_IO_BASE_URL is not configured"
            )

        if not self.endpoint:
            raise RuntimeError(
                "TWITTERAPI_IO_TWEET_ENDPOINT is not configured"
            )

        endpoint = self.endpoint

        if not endpoint.startswith("/"):
            endpoint = f"/{endpoint}"

        url = (
            f"{self.base_url}"
            f"{endpoint}"
        )

        headers = {
            "X-API-Key": self.api_key,
        }

        params = {
            "tweet_ids": str(tweet_id),
        }

        async with httpx.AsyncClient(
            timeout=15.0
        ) as client:
            response = await client.get(
                url,
                headers=headers,
                params=params,
            )

            response.raise_for_status()
            data = response.json()

        tweet = self._extract_tweet(
            data,
            str(tweet_id),
        )

        if not tweet:
            raise RuntimeError(
                "Tweet not found in TwitterAPI.io response"
            )

        return tweet

    @staticmethod
    def _extract_tweet(
        data,
        tweet_id: str,
    ) -> dict | None:
        candidates: list[dict] = []

        if isinstance(
            data,
            list,
        ):
            candidates.extend(
                item
                for item in data
                if isinstance(
                    item,
                    dict,
                )
            )

        elif isinstance(
            data,
            dict,
        ):
            for key in (
                "tweets",
                "data",
                "results",
                "result",
            ):
                value = data.get(
                    key
                )

                if isinstance(
                    value,
                    list,
                ):
                    candidates.extend(
                        item
                        for item in value
                        if isinstance(
                            item,
                            dict,
                        )
                    )

                elif isinstance(
                    value,
                    dict,
                ):
                    candidates.append(
                        value
                    )

                    for nested_key in (
                        "tweets",
                        "data",
                        "results",
                    ):
                        nested_value = (
                            value.get(
                                nested_key
                            )
                        )

                        if isinstance(
                            nested_value,
                            list,
                        ):
                            candidates.extend(
                                item
                                for item in nested_value
                                if isinstance(
                                    item,
                                    dict,
                                )
                            )

                        elif isinstance(
                            nested_value,
                            dict,
                        ):
                            candidates.append(
                                nested_value
                            )

            candidates.append(
                data
            )

        for item in candidates:
            if not isinstance(
                item,
                dict,
            ):
                continue

            item_id = str(
                item.get("id")
                or item.get("tweet_id")
                or item.get("tweetId")
                or item.get("id_str")
                or ""
            )

            if (
                item_id
                and item_id != str(tweet_id)
            ):
                continue

            text = (
                item.get("text")
                or item.get("full_text")
                or item.get("tweet_text")
                or item.get("fullText")
            )

            author = (
                item.get("author")
                or item.get("user")
                or item.get("user_info")
                or {}
            )

            username = (
                item.get("username")
                or item.get("author_username")
                or item.get("userName")
            )

            if (
                not username
                and isinstance(
                    author,
                    dict,
                )
            ):
                username = (
                    author.get("userName")
                    or author.get("username")
                    or author.get("screen_name")
                )

            if text:
                clean_username = str(
                    username
                    or ""
                ).strip().lstrip("@")

                return {
                    "tweet_id": str(
                        tweet_id
                    ),
                    "text": str(
                        text
                    ),
                    "username": clean_username,
                    "tweet_url": canonical_tweet_url(
                        clean_username,
                        str(tweet_id),
                    ),
                }

        return None
