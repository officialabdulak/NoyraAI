from __future__ import annotations

import asyncio
import logging
import io
import json
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

from .config import get_settings
from . import repository
from .twitter import extract_tweet_links

logger = logging.getLogger(__name__)

# Prefix marks messages emitted by the Telethon listener. It separates
# automatic Raid Reader events from manual links sent by the same Telegram user.
RAID_READER_MESSAGE_PREFIX = "[NOYRA-RAID-READER-EVENT]"
# Deduplicate independently per Telegram reader account. A shared cache would
# let the first reader suppress the same post for every other owner/account.
_seen_links_by_account: dict[int, set[str]] = {}
_MAX_SEEN_LINKS = 5000

# Only messages from these Telegram groups/channels are processed.
# Add more marked Telegram chat IDs here when additional sources are approved.
DEFAULT_TRACKED_SOURCE_SETTINGS = [{"chat_id": -1005664169772, "topics": []}]
TRACKED_SOURCE_SETTINGS_KEY = "raid_reader_tracked_sources"

async def get_tracked_source_settings() -> list[dict]:
    raw = await repository.get_bot_setting(TRACKED_SOURCE_SETTINGS_KEY, "")
    if not raw:
        return [dict(item) for item in DEFAULT_TRACKED_SOURCE_SETTINGS]
    try:
        parsed = json.loads(raw)
        return [{"chat_id": int(item["chat_id"]), "topics": sorted({int(t) for t in item.get("topics", []) if int(t) > 0})} for item in parsed if int(item.get("chat_id"))]
    except Exception:
        logger.exception("Invalid Raid Reader source settings; using defaults")
        return [dict(item) for item in DEFAULT_TRACKED_SOURCE_SETTINGS]

async def save_tracked_source_settings(sources: list[dict]) -> None:
    clean = []
    seen = set()
    for item in sources:
        chat_id = int(item["chat_id"])
        if chat_id and chat_id not in seen:
            seen.add(chat_id)
            clean.append({"chat_id": chat_id, "topics": sorted({int(t) for t in item.get("topics", []) if int(t) > 0})})
    await repository.set_bot_setting(TRACKED_SOURCE_SETTINGS_KEY, json.dumps(clean, separators=(",", ":")))

def _message_topic_id(message) -> int | None:
    reply = getattr(message, "reply_to", None)
    if not reply:
        return None
    topic = getattr(reply, "reply_to_top_id", None)
    if topic:
        return int(topic)
    if getattr(reply, "forum_topic", False):
        topic = getattr(reply, "reply_to_msg_id", None)
        return int(topic) if topic else None
    return None
POI_IMAGE_CHAT_ID = -1003515344380
_POI_BACKFILL_ADVISORY_LOCK = 3515344380


async def _store_poi_photo(client: TelegramClient, message) -> bool:
    if not getattr(message, "photo", None):
        return False
    buffer = io.BytesIO()
    downloaded = await client.download_media(message, file=buffer)
    payload = buffer.getvalue() if downloaded is not None else b""
    if not payload:
        return False
    result = await repository.pool().execute(
        """INSERT INTO raid_reader_poi_images(
               source_chat_id, source_message_id, image_bytes, mime_type
           ) VALUES($1,$2,$3,'image/jpeg')
           ON CONFLICT(source_chat_id, source_message_id) DO NOTHING""",
        POI_IMAGE_CHAT_ID, int(message.id), payload,
    )
    return result.endswith("1")


async def _backfill_poi_history(client: TelegramClient, account_id: int) -> None:
    conn = await repository.pool().acquire()
    locked = False
    try:
        locked = bool(await conn.fetchval(
            "SELECT pg_try_advisory_lock($1)", _POI_BACKFILL_ADVISORY_LOCK
        ))
        if not locked:
            logger.info("POI history backfill already running; reader account %s will use shared pool", account_id)
            return
        await conn.execute(
            """INSERT INTO raid_reader_poi_backfill(chat_id, backfill_complete)
               VALUES($1,FALSE) ON CONFLICT(chat_id) DO NOTHING""",
            POI_IMAGE_CHAT_ID,
        )
        complete = await conn.fetchval(
            "SELECT backfill_complete FROM raid_reader_poi_backfill WHERE chat_id=$1",
            POI_IMAGE_CHAT_ID,
        )
        if complete:
            return
        scanned = saved = 0
        async for old_message in client.iter_messages(POI_IMAGE_CHAT_ID, reverse=True):
            scanned += 1
            if not getattr(old_message, "photo", None):
                continue
            buffer = io.BytesIO()
            downloaded = await client.download_media(old_message, file=buffer)
            payload = buffer.getvalue() if downloaded is not None else b""
            if not payload:
                continue
            result = await conn.execute(
                """INSERT INTO raid_reader_poi_images(
                       source_chat_id, source_message_id, image_bytes, mime_type
                   ) VALUES($1,$2,$3,'image/jpeg')
                   ON CONFLICT(source_chat_id, source_message_id) DO NOTHING""",
                POI_IMAGE_CHAT_ID, int(old_message.id), payload,
            )
            if result.endswith("1"):
                saved += 1
        await conn.execute(
            """UPDATE raid_reader_poi_backfill
               SET backfill_complete=TRUE, completed_at=NOW(), updated_at=NOW()
               WHERE chat_id=$1""",
            POI_IMAGE_CHAT_ID,
        )
        logger.info("POI backfill complete: account_id=%s scanned=%s new_images=%s", account_id, scanned, saved)
    except Exception:
        logger.exception("POI history backfill failed for reader account %s; it will retry after reconnect", account_id)
    finally:
        if locked:
            try:
                await conn.execute("SELECT pg_advisory_unlock($1)", _POI_BACKFILL_ADVISORY_LOCK)
            except Exception:
                logger.warning("Could not release POI backfill lock", exc_info=True)
        await repository.pool().release(conn)


async def reserve_poi_image() -> dict | None:
    row = await repository.pool().fetchrow(
        """WITH candidate AS (
               SELECT id FROM raid_reader_poi_images
               WHERE consumed_at IS NULL
                 AND (reserved_at IS NULL OR reserved_at < NOW() - INTERVAL '10 minutes')
               ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1
           )
           UPDATE raid_reader_poi_images AS image
           SET reserved_at=NOW()
           FROM candidate
           WHERE image.id=candidate.id
           RETURNING image.id, image.image_bytes"""
    )
    return dict(row) if row else None


async def mark_poi_image_used(image_id: int) -> None:
    await repository.pool().execute(
        """UPDATE raid_reader_poi_images SET consumed_at=NOW(), reserved_at=NULL
           WHERE id=$1 AND consumed_at IS NULL""",
        int(image_id),
    )


async def release_poi_image(image_id: int) -> None:
    await repository.pool().execute(
        """UPDATE raid_reader_poi_images SET reserved_at=NULL
           WHERE id=$1 AND consumed_at IS NULL""",
        int(image_id),
    )


class ReaderPasswordRequired(Exception):
    """Telegram requires the account's two-step verification password."""



@dataclass
class ReaderQRLogin:
    label: str
    api_id: int
    api_hash: str
    owner_telegram_id: int
    client: TelegramClient
    qr_login: Any


async def begin_reader_qr_login(
    *, label: str, api_id: str, api_hash: str, owner_telegram_id: int,
) -> ReaderQRLogin:
    if not reader_credentials_ready():
        raise RuntimeError("Reader encryption is not configured. Contact the deployment administrator.")
    clean_hash = str(api_hash).strip()
    clean_label = str(label).strip()[:48] or "Telegram account"
    try:
        numeric_api_id = int(str(api_id).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("Telegram API ID must be a number.") from exc
    if numeric_api_id <= 0 or not clean_hash or clean_hash == "0":
        raise ValueError("Enter a valid Telegram API ID and API Hash.")
    if len(await repository.list_raid_reader_accounts()) >= 10:
        raise ValueError("The reader supports up to 10 Telegram accounts.")
    client = TelegramClient(
        StringSession(), numeric_api_id, clean_hash,
        connection_retries=2, request_retries=2, auto_reconnect=False,
    )
    try:
        await client.connect()
        qr_login = await client.qr_login()
        logger.info("Telegram reader QR login created; expires_at=%s", qr_login.expires)
        return ReaderQRLogin(clean_label, numeric_api_id, clean_hash, int(owner_telegram_id), client, qr_login)
    except Exception as exc:
        logger.warning("Telegram reader QR login setup failed; exception_type=%s", type(exc).__name__)
        await client.disconnect()
        raise


async def _save_qr_reader_session(login: ReaderQRLogin) -> int:
    if not login.client.is_connected() or not await login.client.is_user_authorized():
        raise RuntimeError("Telegram QR authorization did not complete.")
    me = await login.client.get_me()
    phone = str(getattr(me, "phone", None) or f"telegram-user:{me.id}")
    account_id = await repository.create_raid_reader_account(
        label=login.label,
        phone=encrypt_secret(phone),
        encrypted_api_id=encrypt_secret(str(login.api_id)),
        encrypted_api_hash=encrypt_secret(login.api_hash),
        encrypted_session=encrypt_secret(login.client.session.save()),
        reader_telegram_id=int(me.id),
        owner_telegram_id=login.owner_telegram_id,
    )
    await login.client.disconnect()
    return account_id


async def wait_reader_qr_login(login: ReaderQRLogin) -> int:
    try:
        await login.qr_login.wait()
    except SessionPasswordNeededError as exc:
        raise ReaderPasswordRequired from exc
    return await _save_qr_reader_session(login)


async def finish_reader_qr_login(login: ReaderQRLogin, *, password: str) -> int:
    if not login.client.is_connected():
        raise RuntimeError("Telegram QR authorization expired. Start again.")
    await login.client.sign_in(password=str(password))
    return await _save_qr_reader_session(login)


async def cancel_reader_qr_login(login: ReaderQRLogin | None) -> None:
    if login is not None:
        try:
            await login.client.disconnect()
        except Exception:
            logger.debug("Could not close cancelled Telegram QR login client", exc_info=True)


@dataclass
class ReaderLogin:
    label: str
    phone: str
    api_id: int
    api_hash: str
    owner_telegram_id: int
    client: TelegramClient
    phone_code_hash: str
    delivery_hint: str


def _fernet() -> Fernet:
    key = str(get_settings().RAID_READER_ENCRYPTION_KEY or "").strip()
    if not key or key == "0":
        raise RuntimeError("Raid Reader encryption key is not configured.")
    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("Raid Reader encryption key is invalid. Use a Fernet key.") from exc


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    try:
        return _fernet().decrypt(str(value).encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError) as exc:
        raise RuntimeError("Stored Raid Reader credentials could not be decrypted.") from exc


def reader_credentials_ready() -> bool:
    """Compatibility name used by the existing System / Bot Status screen."""
    try:
        _fernet()
        return True
    except RuntimeError:
        return False


async def begin_reader_login(
    *, label: str, phone: str, api_id: str, api_hash: str,
    owner_telegram_id: int,
) -> ReaderLogin:
    if not reader_credentials_ready():
        raise RuntimeError("Reader encryption is not configured. Contact the deployment administrator.")
    clean_hash = str(api_hash).strip()
    clean_phone = str(phone).strip()
    clean_label = str(label).strip()[:48]
    try:
        numeric_api_id = int(str(api_id).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("Telegram API ID must be a number.") from exc
    if numeric_api_id <= 0 or not clean_hash or clean_hash == "0":
        raise ValueError("Enter a valid Telegram API ID and API Hash.")
    if not clean_phone.startswith("+") or len(clean_phone) < 8:
        raise ValueError("Enter the phone number with its country code, starting with +.")
    if not clean_label:
        clean_label = clean_phone
    accounts = await repository.list_raid_reader_accounts()
    if len(accounts) >= 10:
        raise ValueError("The reader supports up to 10 Telegram accounts.")
    for item in await repository.list_raid_reader_accounts(include_secrets=True):
        try:
            if decrypt_secret(item.get("phone") or "") == clean_phone:
                raise ValueError("This phone number is already registered.")
        except RuntimeError:
            continue
    client = TelegramClient(
        StringSession(), numeric_api_id, clean_hash,
        connection_retries=2, request_retries=2, auto_reconnect=False,
    )
    try:
        await client.connect()
        sent = await client.send_code_request(clean_phone)
        sent_type = type(getattr(sent, "type", None)).__name__
        next_type = type(getattr(sent, "next_type", None)).__name__ if getattr(sent, "next_type", None) else ""
        delivery_labels = {
            "SentCodeTypeApp": "Telegram app (check the verified Telegram service chat)",
            "SentCodeTypeSms": "SMS",
            "SentCodeTypeCall": "phone call",
            "SentCodeTypeFlashCall": "flash call",
            "SentCodeTypeMissedCall": "missed call",
            "SentCodeTypeEmailCode": "email",
        }
        delivery_hint = delivery_labels.get(sent_type, "Telegram-selected delivery method (unrecognized by this version)")
        if next_type:
            next_labels = {
                "CodeTypeSms": "SMS", "CodeTypeCall": "phone call",
                "CodeTypeFlashCall": "flash call", "CodeTypeMissedCall": "missed call",
                "CodeTypeEmail": "email", "CodeTypeFragmentSms": "SMS",
            }
            next_hint = next_labels.get(next_type)
            if next_hint:
                delivery_hint += f"; next available option may be {next_hint}"
        logger.info(
            "Telegram reader code request accepted; delivery_type=%s next_type=%s timeout=%s",
            sent_type, next_type or "none", getattr(sent, "timeout", None),
        )
        return ReaderLogin(
            label=clean_label, phone=clean_phone, api_id=numeric_api_id,
            api_hash=clean_hash, owner_telegram_id=int(owner_telegram_id), client=client,
            phone_code_hash=str(sent.phone_code_hash), delivery_hint=delivery_hint,
        )
    except Exception as exc:
        logger.warning("Telegram reader code request failed; exception_type=%s", type(exc).__name__)
        await client.disconnect()
        raise


async def finish_reader_login(
    login: ReaderLogin, *, code: str | None = None, password: str | None = None,
) -> int:
    if not login.client.is_connected():
        raise RuntimeError("Telegram login expired. Start Add Account again.")
    if password is not None:
        await login.client.sign_in(password=str(password))
    else:
        try:
            await login.client.sign_in(
                phone=login.phone, code=str(code or "").strip(),
                phone_code_hash=login.phone_code_hash,
            )
        except SessionPasswordNeededError as exc:
            raise ReaderPasswordRequired from exc
    if not await login.client.is_user_authorized():
        raise RuntimeError("Telegram did not authorize this account.")
    session_string = login.client.session.save()
    me = await login.client.get_me()
    account_id = await repository.create_raid_reader_account(
        label=login.label,
        phone=encrypt_secret(login.phone),
        encrypted_api_id=encrypt_secret(str(login.api_id)),
        encrypted_api_hash=encrypt_secret(login.api_hash),
        encrypted_session=encrypt_secret(session_string),
        reader_telegram_id=int(me.id),
        owner_telegram_id=login.owner_telegram_id,
    )
    await login.client.disconnect()
    return account_id


async def cancel_reader_login(login: ReaderLogin | None) -> None:
    if login is not None:
        try:
            await login.client.disconnect()
        except Exception:
            logger.debug("Could not close cancelled Telegram login client", exc_info=True)


async def _run_account(bot, account: dict) -> None:
    account_id = int(account["id"])
    client: TelegramClient | None = None
    try:
        await repository.set_raid_reader_account_status(account_id, "connecting")
        api_id = int(decrypt_secret(account["encrypted_api_id"]))
        api_hash = decrypt_secret(account["encrypted_api_hash"])
        session = decrypt_secret(account["encrypted_session"])
        identity = await bot.get_me()
        bot_username = str(identity.username or "").strip()
        if not bot_username:
            raise RuntimeError("Noyra bot username is unavailable.")
        client = TelegramClient(
            StringSession(session), api_id, api_hash,
            connection_retries=5, auto_reconnect=True,
        )
        await client.connect()
        if not await client.is_user_authorized():
            await repository.set_raid_reader_account_status(
                account_id, "unauthorized", "Telegram authorization expired. Reconnect this account."
            )
            return
        reader_identity = await client.get_me()
        owner_telegram_id = account.get("owner_telegram_id")
        if owner_telegram_id is None:
            configured_super_admins = tuple(
                int(value) for value in get_settings().super_admin_ids
            )
            if len(configured_super_admins) == 1:
                owner_telegram_id = configured_super_admins[0]
        await repository.set_raid_reader_account_identity(
            account_id, int(reader_identity.id),
            int(owner_telegram_id) if owner_telegram_id is not None else None,
        )
        if owner_telegram_id is None:
            logger.warning(
                "Raid Reader account %s connected without an owner mapping; automatic generation is disabled until assigned",
                account_id,
            )
        await repository.set_raid_reader_account_status(account_id, "connected")
        logger.info("Raid Reader account %s connected", account_id)

        @client.on(events.NewMessage)
        async def handle_raid_message(event):
            try:
                if not (event.is_group or event.is_channel):
                    return
                source_chat_id = int(getattr(event, "chat_id", 0) or 0)
                source_chat = await event.get_chat()
                source_title = (
                    getattr(source_chat, "title", None)
                    or getattr(source_chat, "username", None)
                    or "Unknown group"
                )
                if source_chat_id == POI_IMAGE_CHAT_ID:
                    if getattr(event.message, "photo", None):
                        try:
                            inserted = await _store_poi_photo(client, event.message)
                            if inserted:
                                logger.info("Stored live POI image message=%s", event.message.id)
                        except Exception:
                            logger.exception("Could not store live POI image message=%s", event.message.id)
                    return
                tracked_sources = await get_tracked_source_settings()
                source_config = next((item for item in tracked_sources if int(item["chat_id"]) == source_chat_id), None)
                topic_id = _message_topic_id(event.message)
                is_allowed_source = bool(source_config) and (not source_config["topics"] or topic_id in source_config["topics"])
                logger.info(
                    "Raid Reader source detected: account_id=%s title=%r chat_id=%s is_group=%s is_channel=%s allowed=%s",
                    account_id,
                    source_title,
                    source_chat_id,
                    bool(event.is_group),
                    bool(event.is_channel),
                    is_allowed_source,
                )
                if not is_allowed_source:
                    return
                message = event.message
                candidates = [message.message or ""]
                for row in (getattr(message, "buttons", None) or []):
                    for button in row:
                        url = getattr(button, "url", None)
                        if url:
                            candidates.append(str(url))
                links = extract_tweet_links("\n".join(candidates), include_duplicates=False)
                account_seen_links = _seen_links_by_account.setdefault(account_id, set())
                for link in links:
                    if link in account_seen_links:
                        continue
                    # Mark before awaiting send_message so concurrent event handlers
                    # for this account cannot forward the same URL twice.
                    account_seen_links.add(link)
                    if len(account_seen_links) > _MAX_SEEN_LINKS:
                        account_seen_links.clear()
                        account_seen_links.add(link)
                    await client.send_message(
                        bot_username,
                        f"{RAID_READER_MESSAGE_PREFIX}\n{link}",
                        link_preview=False,
                    )
                    logger.info("Raid Reader account %s forwarded an X link", account_id)
            except Exception:
                logger.exception("Raid Reader account %s failed while handling a group message", account_id)

        await _backfill_poi_history(client, account_id)

        while client.is_connected():
            current = await repository.get_raid_reader_account(account_id)
            if not current or not current.get("enabled"):
                break
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Raid Reader account %s encountered an error", account_id)
        try:
            await repository.set_raid_reader_account_status(account_id, "error", str(exc))
        except Exception:
            logger.exception("Could not update Raid Reader account status")
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                logger.warning("Raid Reader account %s disconnect failed", account_id, exc_info=True)
        try:
            current = await repository.get_raid_reader_account(account_id)
            if current and not current.get("enabled"):
                await repository.set_raid_reader_account_status(account_id, "disconnected")
        except Exception:
            logger.debug("Could not update Raid Reader disconnect state", exc_info=True)


async def raid_reader_worker(bot) -> None:
    """Keep Raid Reader idle until at least one usable account can connect."""
    tasks: dict[int, asyncio.Task] = {}
    idle_logged = False
    if not reader_credentials_ready():
        logger.warning("Raid Reader is disabled until RAID_READER_ENCRYPTION_KEY is configured.")
        return
    try:
        while True:
            try:
                accounts = await repository.list_raid_reader_accounts(include_secrets=True)
                eligible_accounts = [
                    row for row in accounts
                    if bool(row.get("enabled"))
                    and str(row.get("status") or "disconnected") not in {"error", "unauthorized"}
                ]
                eligible_ids = {int(row["id"]) for row in eligible_accounts}

                # No enabled, authorized account: keep the supervisor lightweight
                # and do not run any Telegram reader clients or message handlers.
                # The supervisor remains asleep/polling so a newly added or
                # re-enabled account can be picked up without restarting Noyra.
                if not eligible_accounts:
                    for account_id, task in list(tasks.items()):
                        if not task.done():
                            task.cancel()
                        tasks.pop(account_id, None)
                    if not idle_logged:
                        logger.info("Raid Reader idle: waiting for an enabled Telegram account.")
                        idle_logged = True
                    await asyncio.sleep(30)
                    continue

                idle_logged = False
                for account_id, task in list(tasks.items()):
                    if account_id not in eligible_ids:
                        if not task.done():
                            task.cancel()
                        tasks.pop(account_id, None)

                for account in eligible_accounts:
                    account_id = int(account["id"])
                    existing = tasks.get(account_id)
                    if existing is None or existing.done():
                        tasks[account_id] = asyncio.create_task(
                            _run_account(bot, account),
                            name=f"noyra-raid-reader-{account_id}",
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Raid Reader supervisor failed to refresh accounts")
            await asyncio.sleep(8)
    finally:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks.values(), return_exceptions=True)
