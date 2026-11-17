from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

import httpx

from .config import get_settings


TWEET_RE = re.compile(
    r"(?<![A-Za-z0-9@])(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/"
    r"(?:(?P<username>[A-Za-z0-9_]+)/status(?:es)?/(?P<tweet_id>\d+)|"
    r"i/status/(?P<tweet_id_only>\d+))",
    re.IGNORECASE,
)

logger = logging.getLogger(__name__)

# Keep provider requests comfortably sized. This is intentionally
# conservative and can be raised later if the provider account allows it.
TWITTERAPI_BATCH_SIZE = 50

# Multiple fallback batches may run concurrently for very large inputs.
TWITTERAPI_BATCH_CONCURRENCY = 2

# Temporary provider/network failures should not kill an entire large batch.
TWITTERAPI_MAX_ATTEMPTS = 3
TWITTERAPI_RETRY_BASE_SECONDS = 1.0


@dataclass
class ParsedTweetUrl:
    username: str
    tweet_id: str
    url: str


def canonical_tweet_url(
    username: str,
    tweet_id: str,
) -> str:
    clean_username = (
        username
        or ""
    ).strip().lstrip("@")

    if clean_username:
        return (
            f"https://x.com/"
            f"{clean_username}/status/{tweet_id}"
        )

    return (
        f"https://x.com/i/status/"
        f"{tweet_id}"
    )


def parse_tweet_url(
    text: str,
) -> ParsedTweetUrl | None:
    match = TWEET_RE.search(
        text
        or ""
    )

    if not match:
        return None

    username = match.group("username") or ""

    tweet_id = match.group("tweet_id") or match.group("tweet_id_only")

    return ParsedTweetUrl(
        username=username,
        tweet_id=tweet_id,
        url=canonical_tweet_url(
            username,
            tweet_id,
        ),
    )


def extract_tweet_links(
    text: str,
    *,
    include_duplicates: bool = False,
) -> list[str]:
    """
    Extract every X/Twitter status link from arbitrary Telegram text.

    No paragraph, newline, comma, or whitespace separator is required.
    The regex ends at the numeric tweet id, so concatenated links can
    still be discovered individually.

    Duplicate tweet IDs are removed while preserving the user's order.
    """
    source = (
        text
        or ""
    )

    output: list[str] = []
    seen_ids: set[str] = set()

    for match in TWEET_RE.finditer(
        source
    ):
        tweet_id = match.group("tweet_id") or match.group("tweet_id_only")

        if tweet_id in seen_ids and not include_duplicates:
            continue

        seen_ids.add(
            tweet_id
        )

        output.append(
            canonical_tweet_url(
                match.group("username") or "",
                tweet_id,
            )
        )

    return output


def _chunks(
    items: list[str],
    size: int,
):
    for start in range(
        0,
        len(items),
        size,
    ):
        yield items[
            start:start + size
        ]


class TwitterApiIo:
    """
    TwitterAPI.io fallback adapter.

    Single lookups still work through fetch_tweet(), while large Reply Bot
    batches use fetch_tweets() so many tweet IDs can be retrieved per HTTP
    request instead of making one request for every tweet.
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

    def _request_config(
        self,
    ) -> tuple[str, dict]:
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
            endpoint = (
                f"/{endpoint}"
            )

        return (
            f"{self.base_url}{endpoint}",
            {
                "X-API-Key": self.api_key,
            },
        )

    async def fetch_tweet(
        self,
        tweet_id: str,
    ) -> dict:
        results = await self.fetch_tweets(
            [
                str(tweet_id)
            ]
        )

        tweet = results.get(
            str(tweet_id)
        )

        if not tweet:
            raise RuntimeError(
                "Tweet not found in TwitterAPI.io response"
            )

        return tweet

    async def fetch_tweets(
        self,
        tweet_ids: list[str],
    ) -> dict[str, dict]:
        """
        Fetch many tweet IDs efficiently and resiliently.

        IDs are deduplicated and chunked. Provider calls are deliberately
        bounded, retried for temporary failures, and isolated so one failed
        chunk cannot make every tweet in a large batch fail.
        """
        clean_ids: list[str] = []
        seen: set[str] = set()

        for tweet_id in tweet_ids:
            value = str(
                tweet_id
            ).strip()

            if (
                not value
                or value in seen
            ):
                continue

            seen.add(
                value
            )

            clean_ids.append(
                value
            )

        if not clean_ids:
            return {}

        url, headers = (
            self._request_config()
        )

        semaphore = asyncio.Semaphore(
            TWITTERAPI_BATCH_CONCURRENCY
        )

        timeout = httpx.Timeout(
            30.0,
            connect=10.0,
        )

        async with httpx.AsyncClient(
            timeout=timeout
        ) as client:

            async def fetch_chunk(
                ids: list[str],
            ) -> dict[str, dict]:
                async with semaphore:
                    last_error: Exception | None = None

                    for attempt in range(
                        1,
                        TWITTERAPI_MAX_ATTEMPTS + 1,
                    ):
                        try:
                            response = await client.get(
                                url,
                                headers=headers,
                                params={
                                    "tweet_ids": ",".join(
                                        ids
                                    ),
                                },
                            )

                            if (
                                response.status_code == 429
                                or response.status_code >= 500
                            ):
                                retry_after = response.headers.get(
                                    "Retry-After"
                                )

                                try:
                                    delay = float(
                                        retry_after
                                    )
                                except (
                                    TypeError,
                                    ValueError,
                                ):
                                    delay = (
                                        TWITTERAPI_RETRY_BASE_SECONDS
                                        * attempt
                                    )

                                if (
                                    attempt
                                    < TWITTERAPI_MAX_ATTEMPTS
                                ):
                                    await asyncio.sleep(
                                        max(
                                            0.5,
                                            delay,
                                        )
                                    )
                                    continue

                            response.raise_for_status()

                            data = response.json()

                            return self._extract_tweets(
                                data,
                                set(ids),
                            )

                        except (
                            httpx.RequestError,
                            httpx.HTTPStatusError,
                            ValueError,
                        ) as exc:
                            last_error = exc

                            if (
                                attempt
                                < TWITTERAPI_MAX_ATTEMPTS
                            ):
                                await asyncio.sleep(
                                    TWITTERAPI_RETRY_BASE_SECONDS
                                    * attempt
                                )
                                continue

                    logger.warning(
                        "[TWITTERAPI] Batch fetch failed for %s IDs: %s",
                        len(ids),
                        last_error,
                    )
                    return {}

            tasks = [
                asyncio.create_task(
                    fetch_chunk(
                        chunk
                    )
                )
                for chunk in _chunks(
                    clean_ids,
                    TWITTERAPI_BATCH_SIZE,
                )
            ]

            parts = await asyncio.gather(
                *tasks,
                return_exceptions=True,
            )

        output: dict[str, dict] = {}

        for part in parts:
            if isinstance(
                part,
                Exception,
            ):
                logger.warning(
                    "[TWITTERAPI] Isolated batch task failed: %s",
                    part,
                )
                continue

            output.update(
                part
            )

        return output

    @classmethod
    def _extract_tweets(
        cls,
        data,
        requested_ids: set[str],
    ) -> dict[str, dict]:
        candidates = (
            cls._collect_candidates(
                data
            )
        )

        output: dict[
            str,
            dict,
        ] = {}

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
            ).strip()

            if (
                not item_id
                or item_id not in requested_ids
            ):
                continue

            text = (
                item.get("text")
                or item.get("full_text")
                or item.get("tweet_text")
                or item.get("fullText")
            )

            if not text:
                continue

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

            clean_username = str(
                username
                or ""
            ).strip().lstrip("@")

            output[
                item_id
            ] = {
                "tweet_id": item_id,
                "text": str(
                    text
                ),
                "username": clean_username,
                "tweet_url": canonical_tweet_url(
                    clean_username,
                    item_id,
                ),
                "likes": int(item.get("likeCount") or item.get("favorite_count") or item.get("likes") or 0),
                "replies": int(item.get("replyCount") or item.get("reply_count") or item.get("replies") or 0),
                "views": int(item.get("viewCount") or item.get("view_count") or item.get("views") or 0),
            }

        return output

    @classmethod
    def _extract_tweet(
        cls,
        data,
        tweet_id: str,
    ) -> dict | None:
        return cls._extract_tweets(
            data,
            {
                str(tweet_id)
            },
        ).get(
            str(tweet_id)
        )

    @staticmethod
    def _collect_candidates(
        data,
    ) -> list[dict]:
        """
        Recursively collect likely tweet objects from common provider
        envelopes without depending on only one response shape.
        """
        output: list[dict] = []

        def walk(
            value,
            depth: int = 0,
        ) -> None:
            if depth > 5:
                return

            if isinstance(
                value,
                list,
            ):
                for item in value:
                    walk(
                        item,
                        depth + 1,
                    )
                return

            if not isinstance(
                value,
                dict,
            ):
                return

            has_tweet_id = any(
                key in value
                for key in (
                    "id",
                    "tweet_id",
                    "tweetId",
                    "id_str",
                )
            )

            has_text = any(
                key in value
                for key in (
                    "text",
                    "full_text",
                    "tweet_text",
                    "fullText",
                )
            )

            if (
                has_tweet_id
                and has_text
            ):
                output.append(
                    value
                )

            for nested in value.values():
                if isinstance(
                    nested,
                    (
                        list,
                        dict,
                    ),
                ):
                    walk(
                        nested,
                        depth + 1,
                    )

        walk(
            data
        )

        return output
