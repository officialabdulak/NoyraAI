from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class StreamTweetIn(BaseModel):
    tweet_id: str
    tweet_url: str
    tweet_text: str
    client_id: str
    client_x_user_id: str | None = None
    client_username: str
    quest_code: str | None = None

    # Let Pydantic validate/parse ISO-8601 timestamps before they reach
    # asyncpg/PostgreSQL. This avoids passing arbitrary timestamp strings
    # into repository.save_stream_tweet().
    created_at: datetime | None = None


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
