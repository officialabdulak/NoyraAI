from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator


class StreamTweetIn(BaseModel):
    tweet_id: str
    tweet_url: str
    tweet_text: str
    client_id: str
    client_x_user_id: str | None = None
    client_username: str
    quest_code: str | None = None

    # Let Pydantic validate/parse ISO-8601 timestamps before they reach
    # asyncpg/PostgreSQL.
    #
    # Production historically uses datetime.utcnow(), which creates a naive
    # datetime. Treat those timestamps as UTC so PostgreSQL TIMESTAMPTZ always
    # receives an explicit timezone-aware datetime.
    created_at: datetime | None = None

    @field_validator(
        "created_at",
        mode="after",
    )
    @classmethod
    def normalize_created_at(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        if value is None:
            return None

        if value.tzinfo is None:
            return value.replace(
                tzinfo=timezone.utc
            )

        return value


class ClientSyncIn(BaseModel):
    client_id: str
    x_user_id: str | None = None
    username: str
    active: bool = True
    reply_bot_enabled: bool = True
    policy: dict[str, Any] = Field(
        default_factory=dict
    )


class UserSyncIn(BaseModel):
    telegram_id: int
    creator_id: str | None = None
    role: str
    active: bool = True
