from __future__ import annotations

from urllib.parse import urlsplit

ACTIVE_STATUSES = (
    "submitting", "pending", "processing", "checking", "in_progress",
    "in progress", "partial", "queued", "awaiting",
)
TERMINAL_STATUSES = (
    "completed", "complete", "success", "successful", "finished",
    "failed", "rejected", "refunded", "cancelled", "canceled",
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
    if host in {"twitter.com", "www.twitter.com", "mobile.twitter.com", "www.x.com"}:
        host = "x.com"
    path = parsed.path.rstrip("/")
    if host not in {"x.com"} or not path:
        return raw.rstrip("/")
    return f"https://x.com{path}"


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
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", lock_key)

    if service == "views":
        query = f"""
            SELECT id FROM {table}
            WHERE regexp_replace(lower(post_url), '/+$', '') = regexp_replace(lower($1), '/+$', '')
              AND (
                    lower(status) = ANY($2::text[])
                    OR (
                        lower(status) NOT IN ($3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                        AND (
                            COALESCE((delivery_state->>'remaining_views')::bigint, 0) > 0
                            OR COALESCE((provider_response->>'remains')::bigint, 0) > 0
                            OR (
                                lower(COALESCE(delivery_type, 'quick')) = 'slow'
                                AND GREATEST(
                                    quantity - COALESCE((delivery_state->>'completed_views')::bigint, 0),
                                    0
                                ) > 0
                            )
                        )
                    )
              )
            LIMIT 1
        """
    else:
        query = f"""
            SELECT id FROM {table}
            WHERE regexp_replace(lower(post_url), '/+$', '') = regexp_replace(lower($1), '/+$', '')
              AND (
                    lower(status) = ANY($2::text[])
                    OR (
                        regexp_replace(COALESCE(provider_response->>'remains', ''), '[^0-9]', '', 'g') <> ''
                        AND regexp_replace(COALESCE(provider_response->>'remains', ''), '[^0-9]', '', 'g')::bigint > 0
                    )
              )
            LIMIT 1
        """

    if service == "views":
        duplicate = await conn.fetchrow(
            query, normalized_url, list(ACTIVE_STATUSES), *TERMINAL_STATUSES
        )
    else:
        duplicate = await conn.fetchrow(query, normalized_url, list(ACTIVE_STATUSES))

    if duplicate:
        raise DuplicateActiveOrderError(
            "An order for this link is already active or still has remaining work."
        )
