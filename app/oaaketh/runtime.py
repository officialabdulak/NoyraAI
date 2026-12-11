from __future__ import annotations

import asyncio
import io
import json
import logging
from datetime import datetime, time, timedelta, timezone

from aiogram import Bot, Dispatcher
from aiogram.types import (
    BotCommand, BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
    BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
)

from ..config import get_settings
from ..secure_config import set_encrypted_setting
from ..db import pool
from .engagement import (
    apply_pending_offenses, clear_false_self_link_offenses, close_submission_window,
    create_scheduled_session, ensure_schema, sync_configured_group,
    finish_session, scheduled_sessions_due, claim_scheduled_verification,
    release_scheduled_verification, complete_scheduled_verification,
    record_oaaketh_event, claim_daily_topic_open, complete_daily_topic_open,
    release_daily_topic_open,
    recover_scheduled_submission_window,
)
from .handlers import register_handlers

logger = logging.getLogger(__name__)

async def _reopen_topic(bot: Bot, chat_id: int, topic_id: int) -> None:
    try:
        await bot.reopen_forum_topic(chat_id=chat_id, message_thread_id=topic_id)
    except Exception as exc:
        if "TOPIC_NOT_CLOSED" in str(exc).upper() or "NOT CLOSED" in str(exc).upper() or "TOPIC_NOT_MODIFIED" in str(exc).upper():
            return
        raise

async def _close_topic(bot: Bot, chat_id: int, topic_id: int) -> None:
    try:
        await bot.close_forum_topic(chat_id=chat_id, message_thread_id=topic_id)
    except Exception as exc:
        if "TOPIC_ALREADY_CLOSED" in str(exc).upper() or "ALREADY CLOSED" in str(exc).upper() or "TOPIC_NOT_MODIFIED" in str(exc).upper():
            return
        raise

def _groups() -> list[dict]:
    try:
        value = json.loads(str(get_settings().OAAKETH_GROUPS_JSON or "[]"))
    except (TypeError, ValueError):
        logger.error("[OAAKETH] Group configuration is invalid JSON.")
        return []
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


async def _publish_rules_topic(bot: Bot) -> None:
    """Publish the saved group rules image once, then keep it pinned in RULES."""
    groups = _groups()
    changed = False
    for group in groups:
        if not group.get("enabled", True):
            continue
        try:
            chat_id = int(group.get("chat_id") or 0)
            topics = group.get("topics") or {}
            rules_topic = int(topics.get("rules") or 0)
        except (TypeError, ValueError):
            continue
        if not chat_id or rules_topic <= 0:
            continue

        photo_id = str(group.get("welcome_photo_file_id") or "").strip()
        if not photo_id:
            logger.warning("[OAAKETH] Rules post skipped for group %s: saved Welcome Image is not configured", chat_id)
            continue

        message_id = 0
        try:
            message_id = int(group.get("rules_message_id") or 0)
        except (TypeError, ValueError):
            message_id = 0

        if message_id <= 0:
            caption = (
                "<b>NOYRA — GROUP RULES</b>\n\n"
                "1. <b>Be Respectful</b> — Respect every member.\n"
                "2. <b>No Spam</b> — Avoid flooding or repeated messages.\n"
                "3. <b>Stay on Topic</b> — Keep discussions relevant to Noyra.\n"
                "4. <b>Follow Guidelines</b> — Respect sessions and submission rules.\n"
                "5. <b>No Fake Links</b> — Submit valid, genuine links only.\n"
                "6. <b>No Impersonation</b> — Never pretend to be an admin.\n"
                "7. <b>Respect Admins</b> — Follow admin instructions.\n\n"
                "Rule violations may result in a mute."
            )
            try:
                sent = await bot.send_photo(
                    chat_id=chat_id,
                    photo=photo_id,
                    caption=caption,
                    message_thread_id=rules_topic,
                    parse_mode="HTML",
                )
                message_id = int(sent.message_id)
                group["rules_message_id"] = message_id
                changed = True
                # Persist the message ID before pinning so restarts never post duplicates.
                await set_encrypted_setting("OAAKETH_GROUPS_JSON", json.dumps(groups, separators=(",", ":")))
            except Exception:
                logger.exception("[OAAKETH] Could not publish the Noyra rules post in group %s", chat_id)
                continue

        try:
            await bot.pin_chat_message(
                chat_id=chat_id,
                message_id=message_id,
                disable_notification=True,
            )
            logger.info("[OAAKETH] Noyra rules message %s pinned in group %s", message_id, chat_id)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc).upper() or "ALREADY PINNED" in str(exc).upper():
                continue
            logger.exception(
                "[OAAKETH] Could not pin Noyra rules message %s in group %s. Check Pin Messages permission.",
                message_id, chat_id,
            )

    if changed:
        logger.info("[OAAKETH] Saved Noyra rules message IDs to encrypted group settings")



async def _publish_engagement_schedule_topic(bot: Bot) -> None:
    """Publish the daily engagement schedule once, then keep it pinned in RULES."""
    groups = _groups()
    changed = False
    schedule_text = """<b>NOYRA — DAILY ENGAGEMENT SCHEDULE</b>

Our engagement sessions run every day (UTC).

<b>S1 — Morning</b>
08:00 – 11:30 UTC (09:00 AM – 12:30 PM WAT)

<b>S2 — Afternoon</b>
12:30 – 18:00 UTC (01:30 PM – 07:00 PM WAT)

<b>Night Session</b>
19:00 – 05:00 UTC (next day)
(08:00 PM – 06:00 AM WAT)

<b>Link Submission</b>
Submissions open for the first 5 minutes of each session:

• <b>S1:</b> 08:00 – 08:05 UTC (09:00 – 09:05 AM WAT)
• <b>S2:</b> 12:30 – 12:35 UTC (01:30 – 01:35 PM WAT)
• <b>Night:</b> 19:00 – 19:05 UTC (08:00 – 08:05 PM WAT)

Once submissions close, engagement continues until the session ends.

<b>Checking begins</b> at the end of each session.

Please follow the schedule and group guidelines."""

    for group in groups:
        if not group.get("enabled", True):
            continue
        try:
            chat_id = int(group.get("chat_id") or 0)
            rules_topic = int((group.get("topics") or {}).get("rules") or 0)
        except (TypeError, ValueError):
            continue
        if not chat_id or rules_topic <= 0:
            continue

        try:
            message_id = int(group.get("engagement_schedule_message_id_v2") or 0)
        except (TypeError, ValueError):
            message_id = 0

        if message_id <= 0:
            try:
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=schedule_text,
                    message_thread_id=rules_topic,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                message_id = int(sent.message_id)
                group["engagement_schedule_message_id_v2"] = message_id
                changed = True
                # Persist before pinning so a restart does not publish duplicates.
                await set_encrypted_setting("OAAKETH_GROUPS_JSON", json.dumps(groups, separators=(",", ":")))
                logger.info(
                    "[OAAKETH] Noyra engagement schedule message %s published in RULES topic for group %s",
                    message_id, chat_id,
                )
            except Exception:
                logger.exception(
                    "[OAAKETH] Could not publish the engagement schedule in RULES topic for group %s",
                    chat_id,
                )
                continue

        try:
            await bot.pin_chat_message(
                chat_id=chat_id,
                message_id=message_id,
                disable_notification=True,
            )
            logger.info(
                "[OAAKETH] Noyra engagement schedule message %s pinned in RULES topic for group %s",
                message_id, chat_id,
            )
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc).upper() or "ALREADY PINNED" in str(exc).upper():
                continue
            logger.exception(
                "[OAAKETH] Could not pin engagement schedule message %s in group %s. Check Pin Messages permission.",
                message_id, chat_id,
            )

    if changed:
        logger.info("[OAAKETH] Saved Noyra engagement schedule message IDs to encrypted group settings")

def _daily_window(now: datetime) -> tuple[str, datetime, datetime, datetime] | None:
    now = now.astimezone(timezone.utc)
    day = now.date()
    clock = now.time().replace(tzinfo=None)
    windows = [
        ("morning", time(8, 0), time(11, 30), day),
        ("afternoon", time(12, 30), time(18, 0), day),
        ("night", time(19, 0), time(5, 0), day),
    ]
    if clock < time(5, 0):
        start_day = day - timedelta(days=1)
        windows[-1] = ("night", time(19, 0), time(5, 0), start_day)
    for name, start_clock, end_clock, start_day in windows:
        starts = datetime.combine(start_day, start_clock, tzinfo=timezone.utc)
        ends_day = start_day + timedelta(days=1) if end_clock <= start_clock else start_day
        ends = datetime.combine(ends_day, end_clock, tzinfo=timezone.utc)
        if starts <= now < ends:
            key = f"{start_day.isoformat()}-{name}"
            return key, starts, starts + timedelta(minutes=5), ends
    return None


def _topic(group: dict) -> int | None:
    try:
        value = int((group.get("topics") or {}).get("daily"))
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _configured_topic(group: dict | None, key: str) -> int | None:
    try:
        value = int(((group or {}).get("topics") or {}).get(key))
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _done_keyboard(session_id: int, done_count: int = 0) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"DONE {int(done_count)}",
            callback_data=f"oaaketh:sessiondone:{int(session_id)}",
            style="success",
        )
    ]])

def _session_report(report: dict) -> str:
    lines = [
        f"Oaak.eth Daily Engage report · Session #{report['session_id']}",
        f"Links checked: {len(report['checked_links'])}",
        f"Passed: {report['passed']}",
        f"Defaulters: {report['failed']}",
        "",
        "Checked links:",
    ]
    lines.extend(f"{i}. {item['url']}" for i, item in enumerate(report["checked_links"], 1))
    lines.extend(["", "Participant results:"])
    for item in report["participants"]:
        action = item.get("action", "action pending")
        status = "APPROVED" if item["passed"] else f"DEFAULTER · missing {len(item['missing'])} · {action}"
        lines.append(f"@{item['username']} — {status}")
    return "\n".join(lines) + "\n"

def _session_code(schedule_key: str) -> str:
    session = str(schedule_key or "").rsplit("-", 1)[-1].lower()
    return {"morning": "S1", "afternoon": "S2", "night": "S3"}.get(session, "SESSION")


def _session_export_filename(schedule_key: str) -> str:
    session_code = _session_code(schedule_key)
    session_number = {"S1": 1, "S2": 2, "S3": 3}.get(session_code, 0)
    return f"Session {session_number}.txt" if session_number else "Session.txt"


def _session_open_text(session_code: str, starts: datetime, closes: datetime, now: datetime) -> str:
    if now >= closes:
        return (
            f"{session_code} Engage session opened at {starts:%H:%M} UTC. "
            "The five-minute submission window has closed."
        )
    return f"{session_code} Engage session is now open. Submit your links within five minutes."


def _submission_links_text(session_code: str, links: list[str]) -> str:
    lines = [f"Oaak.eth Daily Engage · {session_code}", f"Submitted links: {len(links)}", ""]
    if links:
        lines.extend(f"{index}. {url}" for index, url in enumerate(links, 1))
    else:
        lines.append("No links were submitted for this session.")
    return "\n".join(lines) + "\n"

def _submission_closed_caption(
    session_code: str, link_count: int, starts: datetime, ends: datetime,
) -> str:
    return (
        f"<b>{session_code} Submissions Closed · {int(link_count)} Links</b>\n\n"
        f"Session started: {starts:%H:%M} UTC • Session ended: {ends:%H:%M} UTC"
    )


async def _session_submission_links(session_id: int) -> list[str]:
    rows = await pool().fetch(
        """SELECT tweet_url FROM (
             SELECT tweet_url,0 AS source_order,id FROM oaaketh_vip_submissions WHERE session_id=$1
             UNION ALL
             SELECT tweet_url,1 AS source_order,id FROM oaaketh_submissions WHERE session_id=$1
           ) submitted ORDER BY source_order,id""",
        int(session_id),
    )
    return [str(row["tweet_url"]) for row in rows]


class OaakethRuntime:
    """Owns only Oaak.eth's Bot session, dispatcher, scheduler and polling task."""

    def __init__(self) -> None:
        self._bot: Bot | None = None
        self._dispatcher: Dispatcher | None = None
        self._task: asyncio.Task | None = None
        self._scheduler_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._username: str | None = None
        self._opened_sessions: set[int] = set()
        self._closed_sessions: set[int] = set()
        self._always_closed_topics: set[tuple[int, int]] = set()
        self._synced_groups: dict[int, str] = {}
        self._verified_sessions: set[int] = set()
        self._retry_at: dict[int, datetime] = {}
        self._next_offense_retry: datetime | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def username(self) -> str | None:
        return self._username

    async def start_if_configured(self) -> bool:
        settings = get_settings()
        if not settings.OAAKETH_BOT_ENABLED or not settings.OAAKETH_BOT_TOKEN.strip():
            return False
        await self.reload()
        return self.running

    async def _activate_candidate_unlocked(self, candidate: Bot, identity) -> bool:
        """Swap to a Telegram-validated bot without interrupting the old one prematurely."""
        await self._stop_unlocked()
        try:
            await _publish_rules_topic(candidate)
            await _publish_engagement_schedule_topic(candidate)
        except Exception:
            logger.exception("[OAAKETH] Rules topic publishing encountered an unexpected error")
        try:
            await candidate.set_my_name(name="𝗢𝗮𝗮𝗸.𝗲𝘁𝗵")
        except Exception as exc:
            logger.info("Oaak.eth display name unchanged or unavailable: %s", exc)
        try:
            # Remove legacy commands from every standard Bot API scope, then
            # publish only /start as the supported menu command.
            for scope in (
                None,
                BotCommandScopeAllPrivateChats(),
                BotCommandScopeAllGroupChats(),
                BotCommandScopeAllChatAdministrators(),
            ):
                if scope is None:
                    await candidate.delete_my_commands()
                else:
                    await candidate.delete_my_commands(scope=scope)
            await candidate.set_my_commands([
                BotCommand(command="start", description="Open Oaak.eth control panel"),
            ])
        except Exception:
            logger.exception("Oaak.eth Telegram command reset was incomplete")
        # A stale webhook prevents getUpdates polling. Clear it without
        # discarding queued messages so /start and callback updates are retained.
        try:
            await candidate.delete_webhook(drop_pending_updates=False)
        except Exception:
            logger.exception("[OAAKETH] Could not clear a stale webhook before polling")
        dispatcher = Dispatcher()
        register_handlers(dispatcher)
        self._bot = candidate
        self._dispatcher = dispatcher
        self._username = identity.username
        self._task = asyncio.create_task(
            self._poll(candidate, dispatcher), name="oaaketh-telegram-polling",
        )
        self._scheduler_task = asyncio.create_task(
            self._schedule(candidate), name="oaaketh-daily-scheduler",
        )
        logger.info("Oaak.eth polling and scheduler started for @%s", identity.username or "bot")
        return True

    async def reload(self) -> bool:
        async with self._lock:
            settings = get_settings()
            token = str(settings.OAAKETH_BOT_TOKEN or "").strip()
            if not settings.OAAKETH_BOT_ENABLED or not token:
                await self._stop_unlocked()
                return False

            candidate = Bot(token=token)
            try:
                identity = await candidate.get_me(request_timeout=10)
                await ensure_schema()
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.warning("Could not close rejected Oaak.eth validation session")
                raise RuntimeError(
                    "Oaak.eth could not validate its token or initialize its isolated database tables."
                ) from None

            return await self._activate_candidate_unlocked(candidate, identity)

    async def replace_token(self, token: str) -> bool:
        """Validate a replacement first, then encrypt it and swap the isolated bot."""
        normalized = str(token or "").strip()
        if not normalized or normalized == "0" or len(normalized) > 256:
            raise ValueError("A valid Telegram bot token is required.")
        async with self._lock:
            candidate = Bot(token=normalized)
            try:
                identity = await candidate.get_me(request_timeout=10)
                await ensure_schema()
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.warning("Could not close rejected Oaak.eth replacement session")
                raise RuntimeError(
                    "Telegram could not validate the replacement token. The saved token and running bot were left unchanged."
                ) from None

            try:
                from ..secure_config import set_encrypted_setting
                await set_encrypted_setting("OAAKETH_BOT_TOKEN", normalized)
            except Exception:
                try:
                    await candidate.session.close()
                except Exception:
                    logger.warning("Could not close Oaak.eth candidate after secure-save failure")
                raise RuntimeError(
                    "The replacement token was validated but could not be saved securely. The existing bot was left running."
                ) from None

            if not get_settings().OAAKETH_BOT_ENABLED:
                await candidate.session.close()
                return False
            return await self._activate_candidate_unlocked(candidate, identity)

    async def _poll(self, bot: Bot, dispatcher: Dispatcher) -> None:
        """Keep Oaak.eth listening through transient Telegram/network failures."""
        retry_delay = 2
        while True:
            try:
                # Do not let a polling-cycle failure close the reusable Bot session.
                await dispatcher.start_polling(
                    bot,
                    handle_signals=False,
                    close_bot_session=False,
                    allowed_updates=dispatcher.resolve_used_update_types(),
                )
                # start_polling normally runs until cancellation. If it returns
                # unexpectedly, treat that as a recoverable interruption.
                logger.warning("[OAAKETH] Polling returned; restarting in %s seconds", retry_delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "[OAAKETH] Polling failed; automatically retrying in %s seconds",
                    retry_delay,
                )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)

    async def _schedule(self, bot: Bot) -> None:
        while True:
            try:
                now = datetime.now(timezone.utc)
                if self._next_offense_retry is None or now >= self._next_offense_retry:
                    cleared_false_self_links = await clear_false_self_link_offenses(bot)
                    if cleared_false_self_links:
                        logger.info("[OAAKETH] Removed %s false self-link offense record(s) across all sessions", cleared_false_self_links)
                    await apply_pending_offenses(bot)
                    self._next_offense_retry = now + timedelta(minutes=1)
                for group in _groups():
                    if not group.get("enabled", True):
                        continue
                    try:
                        chat_id = int(group.get("chat_id"))
                    except (TypeError, ValueError):
                        continue
                    group_title = str(group.get("title") or "")
                    if self._synced_groups.get(chat_id) != group_title:
                        await sync_configured_group(chat_id, group_title)
                        self._synced_groups[chat_id] = group_title
                    topics = group.get("topics") or {}
                    # Administrative topics are protected as closed. Only attempt
                    # the close once per bot runtime; never reopen them, and never
                    # repeatedly call Telegram for topics already handled.
                    for topic_key in ("warning_ban", "approved_done"):
                        try:
                            topic_id = int(topics.get(topic_key) or 0)
                        except (TypeError, ValueError):
                            continue
                        if topic_id <= 0 or (chat_id, topic_id) in self._always_closed_topics:
                            continue
                        try:
                            await _close_topic(bot, chat_id, topic_id)
                            self._always_closed_topics.add((chat_id, topic_id))
                        except Exception:
                            logger.exception(
                                "[OAAKETH] Could not keep %s topic %s closed in group %s",
                                topic_key, topic_id, chat_id,
                            )
                    # Likes, Reposts and Follow are deliberately unmanaged here.
                    # Their open/closed state belongs to the group's admins.
                window = _daily_window(now)
                if window:
                    schedule_key, starts, closes, ends = window
                    for group in _groups():
                        if not group.get("enabled", True):
                            continue
                        try:
                            chat_id = int(group.get("chat_id"))
                            topic_id = _topic(group)
                        except (TypeError, ValueError):
                            continue
                        if not topic_id:
                            logger.warning("[OAAKETH] Daily topic missing for group %s", group.get("chat_id"))
                            continue
                        session = await create_scheduled_session(
                            chat_id, schedule_key, starts, closes, ends,
                        )
                        session_id = int(session.get("id") or 0)
                        if not session_id:
                            continue
                        # A session may close early when it reaches the 200-link cap.
                        # Always honor the persisted close time, even after the opening
                        # notice has already been sent, so the topic closes promptly.
                        if session.get("submission_closes_at") is not None:
                            closes = session["submission_closes_at"]
                        if not session.get("daily_topic_open_notice_sent_at"):
                            opening_now = datetime.now(timezone.utc)
                            recovered_close = await recover_scheduled_submission_window(
                                session_id, schedule_key, opening_now,
                            )
                            if recovered_close is not None:
                                closes = recovered_close
                                session["submission_open"] = True
                            elif session.get("submission_closes_at") is not None:
                                closes = session["submission_closes_at"]
                            if await claim_daily_topic_open(session_id, opening_now):
                                try:
                                    if opening_now < closes and bool(session.get("submission_open")):
                                        await _reopen_topic(bot, chat_id, topic_id)
                                    await bot.send_message(
                                        chat_id,
                                        _session_open_text(_session_code(schedule_key), starts, closes, opening_now),
                                        message_thread_id=topic_id,
                                    )
                                    await complete_daily_topic_open(session_id)
                                    self._opened_sessions.add(session_id)
                                    await record_oaaketh_event(
                                        "session.opened", "session", session_id,
                                        payload={
                                            "chat_id": chat_id,
                                            "schedule_key": schedule_key,
                                            "late_notice": opening_now >= starts + timedelta(minutes=5),
                                        },
                                    )
                                except Exception:
                                    await release_daily_topic_open(session_id)
                                    logger.exception("[OAAKETH] Could not announce Daily Engage opening for topic %s in %s", topic_id, chat_id)
                        if datetime.now(timezone.utc) >= closes and (
                            not session.get("submission_links_exported_at")
                            or not session.get("submission_closed_notice_sent_at")
                            or (
                                _configured_topic(group, "approved_done")
                                and not session.get("done_prompt_message_id")
                            )
                        ):
                            try:
                                await _close_topic(bot, chat_id, topic_id)
                                await close_submission_window(session_id)
                                session_code = _session_code(schedule_key)
                                links = await _session_submission_links(session_id)
                                if not session.get("submission_links_exported_at"):
                                    claimed = await pool().fetchval(
                                        """UPDATE oaaketh_sessions
                                           SET submission_links_export_claimed_at=NOW()
                                           WHERE id=$1 AND submission_links_exported_at IS NULL
                                             AND (submission_links_export_claimed_at IS NULL
                                                  OR submission_links_export_claimed_at < NOW()-INTERVAL '10 minutes')
                                           RETURNING id""",
                                        session_id,
                                    )
                                    if claimed:
                                        try:
                                            export_text = _submission_links_text(session_code, links)
                                            await bot.send_document(
                                                chat_id,
                                                BufferedInputFile(
                                                    export_text.encode("utf-8"),
                                                    filename=_session_export_filename(schedule_key),
                                                ),
                                                message_thread_id=topic_id,
                                                caption=_submission_closed_caption(
                                                    session_code, len(links), starts, ends,
                                                ),
                                                parse_mode="HTML",
                                            )
                                            await pool().execute(
                                                """UPDATE oaaketh_sessions
                                                   SET submission_links_exported_at=NOW(),
                                                       submission_links_export_claimed_at=NULL
                                                   WHERE id=$1""",
                                                session_id,
                                            )
                                        except Exception:
                                            await pool().execute(
                                                "UPDATE oaaketh_sessions SET submission_links_export_claimed_at=NULL WHERE id=$1 AND submission_links_exported_at IS NULL",
                                                session_id,
                                            )
                                            raise
                                if not session.get("submission_closed_notice_sent_at"):
                                    claimed = await pool().fetchval(
                                        """UPDATE oaaketh_sessions
                                           SET submission_closed_notice_claimed_at=NOW()
                                           WHERE id=$1 AND submission_closed_notice_sent_at IS NULL
                                             AND (submission_closed_notice_claimed_at IS NULL
                                                  OR submission_closed_notice_claimed_at < NOW()-INTERVAL '10 minutes')
                                           RETURNING id""",
                                        session_id,
                                    )
                                    if claimed:
                                        try:
                                            await bot.send_message(
                                                chat_id,
                                                f"{session_code} submissions are closed. Engage with all {len(links)} submitted links until session end.",
                                                message_thread_id=topic_id,
                                            )
                                            await pool().execute(
                                                """UPDATE oaaketh_sessions
                                                   SET submission_closed_notice_sent_at=NOW(),
                                                       submission_closed_notice_claimed_at=NULL
                                                   WHERE id=$1""",
                                                session_id,
                                            )
                                        except Exception:
                                            await pool().execute(
                                                "UPDATE oaaketh_sessions SET submission_closed_notice_claimed_at=NULL WHERE id=$1 AND submission_closed_notice_sent_at IS NULL",
                                                session_id,
                                            )
                                            raise
                                approved_topic = _configured_topic(group, "approved_done")
                                if approved_topic and not session.get("done_prompt_message_id"):
                                    claimed_prompt = await pool().fetchval(
                                        """UPDATE oaaketh_sessions
                                           SET done_prompt_claimed_at=NOW()
                                           WHERE id=$1 AND done_prompt_message_id IS NULL
                                             AND (done_prompt_claimed_at IS NULL
                                                  OR done_prompt_claimed_at < NOW()-INTERVAL '10 minutes')
                                           RETURNING id""",
                                        session_id,
                                    )
                                    if claimed_prompt:
                                        try:
                                            prompt = await bot.send_message(
                                                chat_id,
                                                f"Do you complete {session_code} Engage?",
                                                message_thread_id=approved_topic,
                                                reply_markup=_done_keyboard(session_id),
                                            )
                                            await pool().execute(
                                                """UPDATE oaaketh_sessions
                                                   SET done_prompt_message_id=$2,done_prompt_claimed_at=NULL
                                                   WHERE id=$1 AND done_prompt_message_id IS NULL""",
                                                session_id, prompt.message_id,
                                            )
                                        except Exception:
                                            await pool().execute(
                                                """UPDATE oaaketh_sessions SET done_prompt_claimed_at=NULL
                                                   WHERE id=$1 AND done_prompt_message_id IS NULL""",
                                                session_id,
                                            )
                                            raise
                                self._closed_sessions.add(session_id)
                            except Exception:
                                logger.exception("[OAAKETH] Could not close Daily Engage topic %s in %s", topic_id, chat_id)

                due = await scheduled_sessions_due(now)
                for session in due:
                    session_id = int(session["id"])
                    if session_id in self._verified_sessions:
                        continue
                    if not await claim_scheduled_verification(session_id, now):
                        continue
                    chat_id = int(session["chat_id"])
                    group = next((g for g in _groups() if str(g.get("chat_id", "")) == str(chat_id)), None)
                    warning_topic_id = _configured_topic(group, "warning_ban")
                    approved_done_topic_id = _configured_topic(group, "approved_done")
                    deadline = session["scheduled_end_at"] + timedelta(minutes=15)
                    session_code = _session_code(str(session.get("schedule_key") or ""))
                    try:
                        if now >= deadline:
                            retry_count = int(await pool().fetchval(
                                "SELECT COUNT(DISTINCT telegram_id) FROM oaaketh_submissions WHERE session_id=$1",
                                session_id,
                            ) or 0)
                            if warning_topic_id and retry_count:
                                await bot.send_message(
                                    chat_id,
                                    f"{session_code} Engage · RETRY LATER\n"
                                    f"Unverified participants: {retry_count}\n"
                                    "The 15-minute verification window expired. No one was penalized.",
                                    message_thread_id=warning_topic_id,
                                )
                            await pool().execute(
                                "UPDATE oaaketh_sessions SET status='completed',verification_error=COALESCE(verification_error,'Verification window expired; no sanctions applied') WHERE id=$1",
                                session_id,
                            )
                            await complete_scheduled_verification(session_id)
                            await record_oaaketh_event(
                                "session.verification_expired", "session", session_id,
                                payload={"chat_id": chat_id, "unverified_participants": retry_count},
                            )
                            self._verified_sessions.add(session_id)
                            self._retry_at.pop(session_id, None)
                            continue

                        if approved_done_topic_id:
                            notice_claimed = await pool().fetchval(
                                """UPDATE oaaketh_sessions
                                   SET checking_started_notice_claimed_at=NOW()
                                   WHERE id=$1 AND checking_started_notice_sent_at IS NULL
                                     AND (checking_started_notice_claimed_at IS NULL
                                          OR checking_started_notice_claimed_at < NOW()-INTERVAL '10 minutes')
                                   RETURNING id""",
                                session_id,
                            )
                            if notice_claimed:
                                try:
                                    await bot.send_message(
                                        chat_id, "Checking starting..... Make sure you completed all links",
                                        message_thread_id=approved_done_topic_id,
                                    )
                                    await pool().execute(
                                        """UPDATE oaaketh_sessions
                                           SET checking_started_notice_sent_at=NOW(),
                                               checking_started_notice_claimed_at=NULL
                                           WHERE id=$1""",
                                        session_id,
                                    )
                                except Exception:
                                    await pool().execute(
                                        """UPDATE oaaketh_sessions
                                           SET checking_started_notice_claimed_at=NULL
                                           WHERE id=$1 AND checking_started_notice_sent_at IS NULL""",
                                        session_id,
                                    )
                                    logger.exception("[OAAKETH] Could not send checking-start notice for session %s", session_id)
                        remaining = max(1.0, (deadline - now).total_seconds())
                        report = await asyncio.wait_for(
                            finish_session(chat_id, 0, bot, session_id=session_id),
                            timeout=remaining,
                        )
                        if approved_done_topic_id:
                            await bot.send_message(
                                chat_id,
                                f"Checking is Done.\n\n{session_code} Engagers completed: {report['passed']}",
                                message_thread_id=approved_done_topic_id,
                            )
                        defaulters = [item for item in report["participants"] if not item["passed"]]
                        if warning_topic_id and defaulters:
                            lines = [
                                f"{session_code} Engage · DEFAULTERS: {len(defaulters)}",
                                "Sanctions are applied under the existing offense policy.",
                            ]
                            for item in defaulters:
                                action = str(item.get("action", "sanction pending"))
                                pending = " (pending Telegram action)" if "pending Telegram action" in action else ""
                                base_action = action.split(" (", 1)[0]
                                label = {
                                    "mute_7d": "7 days mute",
                                    "mute_14d": "14 days mute",
                                    "mute_30d": "1 month mute",
                                }.get(base_action, "sanction pending")
                                lines.append(f"@{item['username']} — {label}{pending}")
                            await bot.send_message(
                                chat_id, "\n".join(lines), message_thread_id=warning_topic_id
                            )
                        await complete_scheduled_verification(session_id)
                        await record_oaaketh_event(
                            "session.verified", "session", session_id,
                            payload={
                                "chat_id": chat_id,
                                "passed": int(report.get("passed", 0)),
                                "failed": int(report.get("failed", 0)),
                                "participants": len(report.get("participants", [])),
                            },
                        )
                        self._verified_sessions.add(session_id)
                        self._retry_at.pop(session_id, None)
                    except asyncio.TimeoutError:
                        self._retry_at[session_id] = deadline
                        await release_scheduled_verification(session_id, deadline)
                    except RuntimeError as exc:
                        logger.warning("[OAAKETH] Session %s verification will retry within its 15-minute window: %s", session_id, exc)
                        retry_at = min(now + timedelta(minutes=5), deadline)
                        self._retry_at[session_id] = retry_at
                        await release_scheduled_verification(session_id, retry_at)
                        try:
                            await bot.send_message(
                                chat_id,
                                "Reply verification is temporarily unavailable. Nobody was penalized. The same complete submitted-link list will be retried within the 15-minute verification window.",
                                message_thread_id=warning_topic_id,
                            )
                        except Exception:
                            logger.warning("[OAAKETH] Could not send verification retry notice", exc_info=True)
                    except Exception:
                        logger.exception("[OAAKETH] Scheduled verification failed for session %s", session_id)
                        await release_scheduled_verification(
                            session_id, min(now + timedelta(minutes=5), deadline)
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[OAAKETH] Scheduler cycle failed; isolated bot will retry")
            await asyncio.sleep(10)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        tasks = (self._scheduler_task, self._task)
        bot = self._bot
        self._scheduler_task = None
        self._task = None
        self._bot = None
        self._dispatcher = None
        self._username = None
        self._opened_sessions.clear()
        self._closed_sessions.clear()
        self._always_closed_topics.clear()
        self._synced_groups.clear()
        self._verified_sessions.clear()
        self._retry_at.clear()
        self._next_offense_retry = None
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Oaak.eth background task shutdown failed")
        if bot is not None:
            try:
                await bot.session.close()
            except Exception:
                logger.exception("Oaak.eth Telegram session could not be closed cleanly")

oaaketh_runtime = OaakethRuntime()
