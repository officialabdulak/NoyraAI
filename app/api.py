from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from .models import (
    StreamTweetIn,
    ClientSyncIn,
    UserSyncIn,
)
from .security import verify_bridge_secret
from . import repository


router = APIRouter()


@router.get("/health")
async def health():
    return {
        "ok": True,
        "service": "korvex-reply-bot",
    }


@router.post(
    "/internal/stream-tweet",
    dependencies=[Depends(verify_bridge_secret)],
)
async def stream_tweet(data: StreamTweetIn):
    """
    Receive a tweet from Korvex Production.

    Important:
    Stream events are NOT authoritative for client access state.

    A tweet may only be stored if the client has already been synced
    through /internal/sync-client. This prevents an old or unexpected
    stream event from recreating/reactivating a paused or removed client.
    """
    client = await repository.get_client_by_id(
        data.client_id
    )

    if not client:
        raise HTTPException(
            status_code=409,
            detail=(
                "Client is not synced to Korvex Reply yet. "
                "Sync the client before sending stream tweets."
            ),
        )

    # Validate that the incoming stream identity still matches the
    # authoritative synced client record.
    synced_username = (
        str(client["username"])
        .strip()
        .lstrip("@")
        .lower()
    )

    incoming_username = (
        str(data.client_username)
        .strip()
        .lstrip("@")
        .lower()
    )

    if (
        synced_username
        and incoming_username
        and synced_username != incoming_username
    ):
        raise HTTPException(
            status_code=409,
            detail="Stream client username does not match synced client.",
        )

    synced_x_user_id = (
        str(client["x_user_id"])
        if client["x_user_id"] is not None
        else None
    )

    incoming_x_user_id = (
        str(data.client_x_user_id)
        if data.client_x_user_id is not None
        else None
    )

    if (
        synced_x_user_id
        and incoming_x_user_id
        and synced_x_user_id != incoming_x_user_id
    ):
        raise HTTPException(
            status_code=409,
            detail="Stream client X user ID does not match synced client.",
        )

    # Store the tweet regardless of whether the client is currently
    # enabled for creator usage. Access decisions are made by the
    # resolver using the current clients.active/reply_bot_enabled flags.
    #
    # This lets admins retain useful stream history while ensuring
    # creators cannot use paused/removed/disabled clients.
    await repository.save_stream_tweet(data)

    return {
        "ok": True,
        "tweet_id": data.tweet_id,
        "quest_code": data.quest_code,
    }


@router.post(
    "/internal/sync-client",
    dependencies=[Depends(verify_bridge_secret)],
)
async def sync_client(data: ClientSyncIn):
    await repository.upsert_client(data)

    return {
        "ok": True,
        "client_id": data.client_id,
        "active": data.active,
        "reply_bot_enabled": data.reply_bot_enabled,
    }


@router.post(
    "/internal/sync-user",
    dependencies=[Depends(verify_bridge_secret)],
)
async def sync_user(data: UserSyncIn):
    if data.role not in {
        "creator",
        "admin",
        "super_admin",
    }:
        raise HTTPException(
            status_code=422,
            detail="Invalid user role.",
        )

    await repository.upsert_access_user(data)

    return {
        "ok": True,
        "telegram_id": data.telegram_id,
        "role": data.role,
        "active": data.active,
    }
