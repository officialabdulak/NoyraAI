from __future__ import annotations

import re
from urllib.parse import urlsplit

ACTIVE_STATUSES = (
    "submitting", "pending", "processing", "checking", "in_progress",
    "in progress", "partial", "queued", "awaiting",
)
ALLOWED_TABLES = {
    "views": "x_views_orders",
    "likes": "x_likes_orders",
    "reposts": "x_repost_orders",
    "bookmarks": "x_bookmarks_orders",
}


class DuplicateActiveOrderError(ValueError):
    """Raised when this link already has unfinished work for the same service."""


def normalize_x_post_url(value: str) -> str:
    raw = str(value or "").strip()
    parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    if host in {"twitter.com", "www.twitter.com", "mobile.twitter.com", "x.com", "www.x.com"}:
        match = re.search(r"/status/(\d+)(?:/|$)", parsed.path, re.IGNORECASE)
        if match:
            # Use the tweet ID so username casing and /i/web/status aliases
            # cannot bypass duplicate protection.
            return f"https://x.com/i/status/{match.group(1)}"
    return raw.rstrip("/")


async def reject_duplicate_active_order(conn, *, service: str, post_url: str) -> None:
    table = ALLOWED_TABLES.get(service)
    if not table:
        raise ValueError("Unknown X service for duplicate-order protection.")

    normalized_url = normalize_x_post_url(post_url)
    if not normalized_url:
        raise ValueError("Post URL is required.")

    # Serialize simultaneous checkouts for this service/link, including orders
    # placed by different Telegram accounts and across all bot replicas.
    lock_key = f"noyra-x-order:{service}:{normalized_url}"
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        lock_key,
    )

    # Compare tweet IDs (not usernames or URL variants); strip query/hash
    # parameters for the fallback path in case a legacy URL is non-standard.
    url_expr = """COALESCE(
        (regexp_match(split_part(split_part(lower(post_url), '?', 1), '#', 1), '/status/([0-9]+)'))[1],
        split_part(split_part(lower(post_url), '?', 1), '#', 1)
    )"""
    incoming_expr = """COALESCE(
        (regexp_match(split_part(split_part(lower($1), '?', 1), '#', 1), '/status/([0-9]+)'))[1],
        split_part(split_part(lower($1), '?', 1), '#', 1)
    )"""

    if service == "views":
        query = f"""
            SELECT id FROM {table}
            WHERE {url_expr} = {incoming_expr}
              AND (
                    lower(status) = ANY($2::text[])
                    OR (
                        lower(status) NOT IN ('completed','complete','success','successful','finished','failed','rejected','refunded','cancelled','canceled')
                        AND (
                            CASE WHEN COALESCE(delivery_state->>'remaining_views','') ~ '^[0-9]+$'
                                 THEN (delivery_state->>'remaining_views')::bigint ELSE 0 END > 0
                            OR CASE WHEN COALESCE(provider_response->>'remains','') ~ '^[0-9]+$'
                                    THEN (provider_response->>'remains')::bigint ELSE 0 END > 0
                            OR (
                                lower(COALESCE(delivery_type, 'quick')) = 'slow'
                                AND GREATEST(
                                    quantity - CASE WHEN COALESCE(delivery_state->>'completed_views','') ~ '^[0-9]+$'
                                                    THEN (delivery_state->>'completed_views')::bigint ELSE 0 END,
                                    0
                                ) > 0
                            )
                        )
                    )
              )
            LIMIT 1
        """
        duplicate = await conn.fetchrow(
            query, normalized_url, list(ACTIVE_STATUSES)
        )
    else:
        query = f"""
            SELECT id FROM {table}
            WHERE {url_expr} = {incoming_expr}
              AND (
                    lower(status) = ANY($2::text[])
                    OR (
                        lower(status) NOT IN ('completed','complete','success','successful','finished','failed','rejected','refunded','cancelled','canceled')
                        AND CASE WHEN COALESCE(provider_response->>'remains','') ~ '^[0-9]+
              )
            LIMIT 1
        """
        duplicate = await conn.fetchrow(
            query, normalized_url, list(ACTIVE_STATUSES)
        )

    if duplicate:
        raise DuplicateActiveOrderError(
            "An order for this link is already active or still has remaining work."
        )

                                 THEN (provider_response->>'remains')::bigint ELSE 0 END > 0
                    )
              )
            LIMIT 1
        """
        duplicate = await conn.fetchrow(
            query, normalized_url, list(ACTIVE_STATUSES)
        )

    if duplicate:
        raise DuplicateActiveOrderError(
            "An order for this link is already active or still has remaining work."
        )
