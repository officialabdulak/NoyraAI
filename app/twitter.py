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
X_DATA_BATCH_SIZE = 100

# Multiple fallback batches may run concurrently for very large inputs.
X_DATA_BATCH_CONCURRENCY = 2

# Temporary provider/network failures should not kill an entire large batch.
X_DATA_MAX_ATTEMPTS = 3
X_DATA_RETRY_BASE_SECONDS = 1.0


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


class SocialDataProvider:
    """SocialData X-data adapter with documented 100-ID batch lookup."""

    BASE_URL = "https://api.socialdata.tools"

    def __init__(self):
        self.api_key = str(get_settings().SOCIALDATA_API_KEY or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def balance(self) -> dict:
        if not self.configured:
            raise RuntimeError("SocialData API key is not configured.")
        timeout = httpx.Timeout(20.0, connect=8.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                f"{self.BASE_URL}/user/balance",
                headers=self._headers(self.api_key),
            )
            response.raise_for_status()
            data = response.json()
        if "balance_usd" not in data:
            raise RuntimeError("SocialData returned an unexpected balance response.")
        return {"balance": data["balance_usd"], "currency": "USD"}

    @staticmethod
    def _headers(api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def fetch_tweet(self, tweet_id: str) -> dict | None:
        if not self.configured:
            return None
        timeout = httpx.Timeout(30.0, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(1, X_DATA_MAX_ATTEMPTS + 1):
                try:
                    response = await client.get(
                        f"{self.BASE_URL}/twitter/tweets/{tweet_id}",
                        headers=self._headers(self.api_key),
                    )
                    if response.status_code == 429 or response.status_code >= 500:
                        if attempt < X_DATA_MAX_ATTEMPTS:
                            await asyncio.sleep(X_DATA_RETRY_BASE_SECONDS * attempt)
                            continue
                    response.raise_for_status()
                    return _normalize_tweet_response(response.json(), {str(tweet_id)}).get(str(tweet_id))
                except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500 and exc.response.status_code != 429:
                        logger.warning("[SOCIALDATA] Tweet lookup rejected for %s: HTTP %s", tweet_id, exc.response.status_code)
                        return None
                    if attempt == X_DATA_MAX_ATTEMPTS:
                        logger.warning("[SOCIALDATA] Tweet lookup failed for %s: %s", tweet_id, exc)
        return None

    async def fetch_tweets(self, tweet_ids: list[str]) -> dict[str, dict]:
        if not self.configured:
            return {}
        clean_ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
        if not clean_ids:
            return {}

        output: dict[str, dict] = {}
        timeout = httpx.Timeout(30.0, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for chunk in _chunks(clean_ids, 100):
                for attempt in range(1, 4):
                    try:
                        response = await client.post(
                            f"{self.BASE_URL}/twitter/tweets-by-ids",
                            headers=self._headers(self.api_key),
                            json={"ids": chunk},
                        )
                        if response.status_code == 429 or response.status_code >= 500:
                            if attempt < 3:
                                await asyncio.sleep(float(attempt))
                                continue
                        response.raise_for_status()
                        data = response.json()
                        output.update(_normalize_tweet_response(data, set(chunk)))
                        break
                    except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
                        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500 and exc.response.status_code != 429:
                            logger.warning("[SOCIALDATA] Batch lookup rejected (%s IDs): HTTP %s", len(chunk), exc.response.status_code)
                            break
                        if attempt == 3:
                            logger.warning("[SOCIALDATA] Batch lookup failed (%s IDs): %s", len(chunk), exc)
                        else:
                            await asyncio.sleep(float(attempt))
        return output


class TwitterAPIsProvider:
    """TwitterAPIs.com single-tweet lookup adapter."""

    ENDPOINT = "https://api.twitterapis.com/twitter/tweet/detail"

    def __init__(self):
        self.api_key = str(get_settings().TWITTERAPIS_API_KEY or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def balance(self) -> dict:
        if not self.configured:
            raise RuntimeError("TwitterAPIs.com API key is not configured.")
        timeout = httpx.Timeout(20.0, connect=8.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                "https://api.twitterapis.com/account/me",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                },
            )
            response.raise_for_status()
            data = response.json()
        if "credits_remaining" not in data:
            raise RuntimeError("TwitterAPIs.com returned an unexpected balance response.")
        return {
            "balance": data["credits_remaining"],
            "currency": "USD",
            "credits_used": data.get("credits_used"),
            "total_requests": data.get("total_requests"),
        }

    async def fetch_tweet(self, tweet_id: str) -> dict | None:
        if not self.configured:
            return None
        timeout = httpx.Timeout(30.0, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(1, 4):
                try:
                    response = await client.get(
                        self.ENDPOINT,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Accept": "application/json",
                        },
                        params={"id": str(tweet_id)},
                    )
                    if response.status_code == 429 or response.status_code >= 500:
                        if attempt < 3:
                            await asyncio.sleep(float(attempt))
                            continue
                    response.raise_for_status()
                    return _normalize_tweet_response(response.json(), {str(tweet_id)}).get(str(tweet_id))
                except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500 and exc.response.status_code != 429:
                        logger.warning("[TWITTERAPIS] Tweet lookup rejected for %s: HTTP %s", tweet_id, exc.response.status_code)
                        return None
                    if attempt == 3:
                        logger.warning("[TWITTERAPIS] Tweet lookup failed for %s: %s", tweet_id, exc)
        return None

    async def fetch_tweets(self, tweet_ids: list[str]) -> dict[str, dict]:
        if not self.configured:
            return {}
        semaphore = asyncio.Semaphore(5)

        async def fetch_one(tweet_id: str):
            async with semaphore:
                return tweet_id, await self.fetch_tweet(tweet_id)

        results = await asyncio.gather(
            *(fetch_one(str(tweet_id)) for tweet_id in dict.fromkeys(tweet_ids)),
            return_exceptions=True,
        )
        output: dict[str, dict] = {}
        for result in results:
            if isinstance(result, Exception):
                logger.warning("[TWITTERAPIS] Isolated lookup failed: %s", result)
                continue
            tweet_id, tweet = result
            if tweet:
                output[tweet_id] = tweet
        return output


def _normalize_tweet_response(data, requested_ids: set[str]) -> dict[str, dict]:
    """Normalize SocialData and TwitterAPIs response envelopes to Noyra's shape."""
    candidates: list[dict] = []

    def walk(value, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth + 1)
            return
        if not isinstance(value, dict):
            return
        item_id = str(value.get("id_str") or value.get("id") or value.get("tweet_id") or value.get("tweetId") or "").strip()
        text_value = value.get("full_text") or value.get("text") or value.get("tweet_text") or value.get("fullText")
        if item_id and text_value:
            candidates.append(value)
        for nested in value.values():
            if isinstance(nested, (dict, list)):
                walk(nested, depth + 1)

    walk(data)
    output: dict[str, dict] = {}
    for item in candidates:
        tweet_id = str(item.get("id_str") or item.get("id") or item.get("tweet_id") or item.get("tweetId") or "").strip()
        if tweet_id not in requested_ids:
            continue
        author = item.get("author") or item.get("user") or item.get("user_info") or {}
        if not isinstance(author, dict):
            author = {}
        username = (
            item.get("username")
            or item.get("author_username")
            or item.get("userName")
            or author.get("screen_name")
            or author.get("username")
            or author.get("userName")
        )
        username = str(username or "").strip().lstrip("@")
        tweet_text = str(item.get("full_text") or item.get("text") or item.get("tweet_text") or item.get("fullText") or "").strip()
        if not tweet_text:
            continue
        output[tweet_id] = {
            "tweet_id": tweet_id,
            "text": tweet_text,
            "username": username,
            "author_id": str(author.get("id_str") or author.get("id") or item.get("author_id") or item.get("authorId") or ""),
            "conversation_id": str(item.get("conversation_id") or item.get("conversationId") or tweet_id),
            "in_reply_to_id": str(item.get("in_reply_to_status_id_str") or item.get("in_reply_to_status_id") or item.get("inReplyToId") or ""),
            "tweet_url": canonical_tweet_url(username, tweet_id),
            "likes": int(item.get("favorite_count") or item.get("likeCount") or item.get("likes") or 0),
            "replies": int(item.get("reply_count") or item.get("replyCount") or item.get("replies") or 0),
            "views": int(item.get("views_count") or item.get("view_count") or item.get("viewCount") or 0),
        }
    return output


async def fetch_tweets(tweet_ids: list[str]) -> dict[str, dict]:
    """
    Fetch via SocialData batch first, then TwitterAPIs for IDs not returned.
    The second provider is a per-tweet fallback because its documented lookup
    endpoint accepts one ID per call.
    """
    clean_ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not clean_ids:
        return {}

    socialdata = SocialDataProvider()
    twitterapis = TwitterAPIsProvider()
    output: dict[str, dict] = {}

    if socialdata.configured:
        if len(clean_ids) == 1:
            tweet = await socialdata.fetch_tweet(clean_ids[0])
            if tweet:
                output[clean_ids[0]] = tweet
        else:
            output.update(await socialdata.fetch_tweets(clean_ids))

    missing = [tweet_id for tweet_id in clean_ids if tweet_id not in output]
    if missing and twitterapis.configured:
        output.update(await twitterapis.fetch_tweets(missing))

    if not socialdata.configured and not twitterapis.configured:
        logger.warning("[X_DATA] No X data provider API keys are configured.")
    return output
