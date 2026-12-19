from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .config import get_settings
from .db import pool
from .twitter import fetch_tweets, parse_tweet_url
from . import subscriptions

logger = logging.getLogger(__name__)
router = Router(name="community_campaign")
CAMPAIGN_ID = "noyra-launch-001"
CAMPAIGN_TITLE = "MAKE NOYRA KNOWN"
_pending_campaign_submissions: set[int] = set()
MAX_TWEETS = 3
DAILY_SUBMISSION_LIMIT = 1


def _campaign_code_from_start_text(message_text: str | None) -> str | None:
    parts = (message_text or "").split(maxsplit=1)
    if len(parts) != 2 or parts[0].split("@", 1)[0].lower() != "/start":
        return None
    payload = parts[1].strip()
    if not payload.startswith("camp_"):
        return None
    code = payload[5:]
    return code if re.fullmatch(r"[A-Za-z0-9]{6,16}", code) else None


async def ensure_schema() -> None:
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS community_campaigns (
            campaign_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS community_campaign_participants (
            campaign_id TEXT NOT NULL REFERENCES community_campaigns(campaign_id),
            telegram_id BIGINT NOT NULL,
            referral_code TEXT NOT NULL UNIQUE,
            joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(campaign_id,telegram_id)
        );
        CREATE TABLE IF NOT EXISTS community_campaign_submissions (
            id BIGSERIAL PRIMARY KEY,
            campaign_id TEXT NOT NULL REFERENCES community_campaigns(campaign_id),
            telegram_id BIGINT NOT NULL,
            tweet_id TEXT NOT NULL UNIQUE,
            tweet_url TEXT NOT NULL,
            tweet_text TEXT NOT NULL,
            account_category TEXT NOT NULL DEFAULT 'user',
            submission_day DATE NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','approved','rejected')),
            rejection_reason TEXT,
            likes BIGINT,
            replies BIGINT,
            views BIGINT,
            reward_credits BIGINT NOT NULL DEFAULT 0,
            reward_subscription_days INTEGER NOT NULL DEFAULT 0,
            verified_at TIMESTAMPTZ,
            rewarded_at TIMESTAMPTZ,
            submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(campaign_id,telegram_id,submission_day)
        );
        CREATE INDEX IF NOT EXISTS ix_campaign_submissions_pending
            ON community_campaign_submissions(campaign_id,status,submitted_at);
        CREATE INDEX IF NOT EXISTS ix_campaign_submissions_user
            ON community_campaign_submissions(campaign_id,telegram_id,submitted_at DESC);
        CREATE TABLE IF NOT EXISTS community_campaign_referrals (
            campaign_id TEXT NOT NULL REFERENCES community_campaigns(campaign_id),
            referrer_telegram_id BIGINT NOT NULL,
            referred_telegram_id BIGINT NOT NULL UNIQUE,
            reward_credits BIGINT NOT NULL DEFAULT 50,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(campaign_id,referred_telegram_id)
        );
        CREATE TABLE IF NOT EXISTS community_campaign_template_messages (
            campaign_id TEXT NOT NULL,
            telegram_id BIGINT NOT NULL,
            chat_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(campaign_id,chat_id,message_id)
        );
    """)
    await pool().execute(
        """INSERT INTO community_campaigns(campaign_id,title,active)
           VALUES($1,$2,FALSE) ON CONFLICT(campaign_id) DO NOTHING""",
        CAMPAIGN_ID, CAMPAIGN_TITLE,
    )


async def campaign_active() -> bool:
    return bool(await pool().fetchval(
        "SELECT active FROM community_campaigns WHERE campaign_id=$1", CAMPAIGN_ID
    ))


async def set_campaign_active(active: bool) -> None:
    await pool().execute(
        "UPDATE community_campaigns SET active=$2,updated_at=NOW() WHERE campaign_id=$1",
        CAMPAIGN_ID, bool(active),
    )


async def _participant_code(telegram_id: int) -> str:
    row = await pool().fetchrow(
        "SELECT referral_code FROM community_campaign_participants WHERE campaign_id=$1 AND telegram_id=$2",
        CAMPAIGN_ID, int(telegram_id),
    )
    if row:
        return str(row["referral_code"])
    for _ in range(5):
        code = secrets.token_urlsafe(7).replace("-", "").replace("_", "")[:10]
        try:
            await pool().execute(
                """INSERT INTO community_campaign_participants(campaign_id,telegram_id,referral_code)
                   VALUES($1,$2,$3) ON CONFLICT(campaign_id,telegram_id) DO NOTHING""",
                CAMPAIGN_ID, int(telegram_id), code,
            )
            row = await pool().fetchrow(
                "SELECT referral_code FROM community_campaign_participants WHERE campaign_id=$1 AND telegram_id=$2",
                CAMPAIGN_ID, int(telegram_id),
            )
            if row:
                return str(row["referral_code"])
        except Exception:
            continue
    raise RuntimeError("Could not create a unique campaign referral link.")


async def _user_stats(telegram_id: int) -> dict:
    row = await pool().fetchrow("""
        SELECT COUNT(*) AS submitted,
               COUNT(*) FILTER(WHERE status='approved') AS approved,
               COUNT(*) FILTER(WHERE status='pending') AS pending,
               COUNT(*) FILTER(WHERE status='rejected') AS rejected,
               COALESCE(SUM(reward_credits),0) AS credits,
               COALESCE(SUM(reward_subscription_days),0) AS subscription_days
        FROM community_campaign_submissions
        WHERE campaign_id=$1 AND telegram_id=$2
    """, CAMPAIGN_ID, int(telegram_id))
    referrals = int(await pool().fetchval(
        "SELECT COUNT(*) FROM community_campaign_referrals WHERE campaign_id=$1 AND referrer_telegram_id=$2",
        CAMPAIGN_ID, int(telegram_id),
    ) or 0)
    referral_credits = referrals * 50
    return {
        "submitted": int(row["submitted"] or 0), "approved": int(row["approved"] or 0),
        "pending": int(row["pending"] or 0), "rejected": int(row["rejected"] or 0),
        "credits": int(row["credits"] or 0), "subscription_days": int(row["subscription_days"] or 0),
        "referrals": referrals, "referral_credits": referral_credits,
    }


def _user_keyboard(next_number: int | None) -> InlineKeyboardMarkup:
    rows = []
    if next_number:
        rows.append([InlineKeyboardButton(style="success", 
            text="Submit Tweet" if next_number == 1 else f"Submit {next_number}{'nd' if next_number == 2 else 'rd'} Tweet",
            callback_data="campaign:submit",
        )])
    rows.extend([
        [InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
         InlineKeyboardButton(style="success", text="View Submission", callback_data="campaign:my_submissions")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _campaign_screen(telegram_id: int, bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    stats = await _user_stats(telegram_id)
    remaining = max(0, MAX_TWEETS - stats["submitted"])
    code = await _participant_code(telegram_id)
    link = f"https://t.me/{bot_username.lstrip('@')}?start=camp_{code}"
    state = "OPEN" if await campaign_active() else "NOT YET OPEN"
    body = (
        f"<b>NOYRA AI — {CAMPAIGN_TITLE}</b>\n"
        f"<b>Campaign status:</b> {state}\n\n"
        f"<b>Tweets submitted:</b> {stats['submitted']}/{MAX_TWEETS}\n"
        f"<b>Approved:</b> {stats['approved']}\n"
        f"<b>Pending verification:</b> {stats['pending']}\n"
        f"<b>Rejected:</b> {stats['rejected']}\n"
        f"<b>Tweet credits earned:</b> {stats['credits']:,}\n"
        f"<b>Subscription days earned:</b> {stats['subscription_days']}\n\n"
        f"<b>Campaign referrals:</b> {stats['referrals']}\n"
        f"<b>Referral credits:</b> {stats['referral_credits']:,}\n\n"
        f"<b>Your campaign link:</b>\n<code>{html.escape(link)}</code>\n\n"
        + ("You can submit your next tweet." if remaining else "You have completed all three tweet submissions.")
    )
    next_number = stats["submitted"] + 1 if remaining else None
    return body, _user_keyboard(next_number)


@router.message(CommandStart(deep_link=True))
async def campaign_deep_link_start(message: Message):
    """Route every /start variant safely; campaign links use their own referral ledger."""
    code = _campaign_code_from_start_text(message.text)
    if code is None:
        from .bot import start as normal_start
        await normal_start(message)
        return

    try:
        referrer = await pool().fetchrow(
            """SELECT telegram_id FROM community_campaign_participants
               WHERE campaign_id=$1 AND referral_code=$2""", CAMPAIGN_ID, code,
        )
        is_active = await campaign_active()
    except Exception:
        logger.exception("[CAMPAIGN] Could not resolve campaign start payload")
        from .bot import start as normal_start
        await normal_start(message)
        return

    if not referrer or not is_active:
        from .bot import start as normal_start
        await normal_start(message)
        return
    new_onboarding = False
    if not await pool().fetchval(
        "SELECT 1 FROM user_onboarding WHERE telegram_id=$1", int(message.from_user.id)
    ):
        account_already_existed = bool(await pool().fetchval(
            "SELECT 1 FROM user_accounts WHERE telegram_id=$1", int(message.from_user.id)
        ))
        from .bot import role_for
        preflight_role = await role_for(int(message.from_user.id))
        if preflight_role is None:
            from .bot import start as normal_start
            await normal_start(message)
            return
        # role_for creates the account row first; onboarding has a foreign key to it.
        # Reserve onboarding without invoking the separate launch or Admin-referral reward paths.
        reserved = await pool().fetchval(
            """INSERT INTO user_onboarding(telegram_id,referred_by,signup_bonus)
               VALUES($1,NULL,0) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id""",
            int(message.from_user.id),
        )
        new_onboarding = bool(reserved) and not account_already_existed

    # Aiogram Message models are frozen; create a copy with a plain /start
    # command instead of mutating the Telegram update in place.
    start_message = message.model_copy(update={"text": "/start"})
    from .bot import start as normal_start
    await normal_start(start_message)

    if (new_onboarding and referrer and int(referrer["telegram_id"]) != int(message.from_user.id)
            and await campaign_active()):
        await _record_campaign_referral(
            int(referrer["telegram_id"]), int(message.from_user.id), message.bot
        )


async def _record_campaign_referral(referrer_id: int, referred_id: int, bot) -> None:
    """Award 1,000 credits to the new user and 50 credits to the referrer once."""
    referrer_id = int(referrer_id)
    referred_id = int(referred_id)
    if referrer_id == referred_id:
        return

    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """INSERT INTO community_campaign_referrals(
                       campaign_id,referrer_telegram_id,referred_telegram_id,reward_credits
                   ) VALUES($1,$2,$3,50)
                   ON CONFLICT(campaign_id,referred_telegram_id) DO NOTHING
                   RETURNING referred_telegram_id""",
                CAMPAIGN_ID, referrer_id, referred_id,
            )
            if not inserted:
                return

            new_user_credit = await conn.fetchval(
                """INSERT INTO credit_ledger(
                       telegram_id,amount,entry_type,reference,description,metadata
                   ) VALUES($1,1000,'credit',$2,'Noyra campaign signup reward',$3::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                referred_id,
                f"campaign-signup:{CAMPAIGN_ID}:{referred_id}",
                '{"campaign_id":"noyra-launch-001","reward_type":"campaign_signup"}',
            )
            if new_user_credit:
                await conn.execute(
                    """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,1000)
                       ON CONFLICT(telegram_id) DO UPDATE
                       SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                    referred_id,
                )
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=1000 WHERE telegram_id=$1",
                    referred_id,
                )

            referrer_credit = await conn.fetchval(
                """INSERT INTO credit_ledger(
                       telegram_id,amount,entry_type,reference,description,metadata
                   ) VALUES($1,50,'credit',$2,'Noyra campaign referral reward',$3::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                referrer_id,
                f"campaign-referral:{CAMPAIGN_ID}:{referred_id}",
                '{"campaign_id":"noyra-launch-001","referred_user_id":' + str(referred_id) + '}',
            )
            if referrer_credit:
                await conn.execute(
                    """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                       ON CONFLICT(telegram_id) DO UPDATE
                       SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                    referrer_id,
                )

    try:
        await bot.send_message(
            referred_id,
            "🎉 <b>Welcome to Noyra AI!</b>\n\n"
            "1,000 credits have been added to your balance. Make your voice more natural, "
            "express yourself better, and bring your ideas to life!",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success", text="My Persona", callback_data="user_persona:open"),
            ]]),
        )
    except Exception:
        logger.info("[CAMPAIGN] Signup reward notification failed for %s", referred_id, exc_info=True)

    try:
        await bot.send_message(
            referrer_id,
            "🎉 <b>New campaign referral!</b>\n\n"
            "Someone joined Noyra AI using your campaign link.\n"
            "<b>+50 credits</b> have been added to your balance.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="Campaign", callback_data="campaign:open"),
                InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
            ]]),
        )
    except Exception:
        logger.info("[CAMPAIGN] Referral reward notification failed for %s", referrer_id, exc_info=True)


@router.callback_query(F.data == "campaign:open")
async def campaign_open(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot access campaigns.", show_alert=True)
        return
    me = await call.bot.get_me()
    body, keyboard = await _campaign_screen(call.from_user.id, str(me.username or ""))
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=keyboard, disable_web_page_preview=True)
    await call.answer()


@router.callback_query(F.data == "campaign:submit")
async def campaign_submit_prompt(call: CallbackQuery):
    from .bot import role_for
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot submit campaign posts.", show_alert=True)
        return
    if not await campaign_active():
        await call.answer("The campaign is not open yet.", show_alert=True)
        return
    stats = await _user_stats(call.from_user.id)
    if stats["submitted"] >= MAX_TWEETS:
        await call.answer("You have completed all three submissions.", show_alert=True)
        return
    today_count = int(await pool().fetchval(
        """SELECT COUNT(*) FROM community_campaign_submissions
           WHERE campaign_id=$1 AND telegram_id=$2 AND submission_day=(NOW() AT TIME ZONE 'UTC')::date""",
        CAMPAIGN_ID, int(call.from_user.id),
    ) or 0)
    if today_count:
        await call.answer("You can submit one tweet per day.", show_alert=True)
        return
    _pending_campaign_submissions.add(int(call.from_user.id))
    await call.message.edit_text(
        "<b>Submit your campaign tweet</b>\n\n"
        "Send the public X post link. Your post must be original and genuinely explain, demonstrate, or share your experience with Noyra AI.\n\n"
        "You can submit one tweet per day, up to three tweets total. Verification runs at 00:00 UTC.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="Cancel", callback_data="campaign:open")
        ]]),
    )
    await call.answer()


_pending_users = set()


async def _is_pending_campaign_submission(message: Message) -> bool:
    return bool(message.from_user and int(message.from_user.id) in _pending_campaign_submissions)


@router.message(_is_pending_campaign_submission, F.text)
async def campaign_capture_submission(message: Message):
    from .bot import role_for
    telegram_id = int(message.from_user.id)
    if telegram_id not in _pending_campaign_submissions:
        return
    text = (message.text or "").strip()
    if text.lower() == "/cancel":
        _pending_campaign_submissions.discard(telegram_id)
        await message.answer("Campaign submission cancelled.")
        return
    parsed = parse_tweet_url(text)
    if not parsed:
        await message.answer("Please send one valid public X post link, or /cancel.")
        return
    if not await campaign_active():
        _pending_campaign_submissions.discard(telegram_id)
        await message.answer("The campaign is currently closed.")
        return
    role = await role_for(telegram_id)
    access = await subscriptions.get_access(telegram_id)
    category = "admin" if role in {"admin", "super_admin"} else "whitelisted" if access["whitelisted"] else "user"
    try:
        tweet = (await fetch_tweets([parsed.tweet_id])).get(parsed.tweet_id)
    except Exception:
        logger.info("[CAMPAIGN] Initial tweet lookup failed for %s; keep retryable", parsed.tweet_id, exc_info=True)
        await message.answer("I couldn't retrieve that post right now. Please retry shortly; nothing was rejected.")
        return
    if not tweet:
        await message.answer("I couldn't retrieve that post right now. Please retry shortly; nothing was rejected.")
        return
    tweet_text = str(tweet.get("text") or "").strip()
    if not tweet_text:
        await message.answer("The post text could not be retrieved. Please check the link and try again.")
        return
    try:
        await pool().execute(
            """INSERT INTO community_campaign_submissions(
                   campaign_id,telegram_id,tweet_id,tweet_url,tweet_text,account_category,submission_day
               ) VALUES($1,$2,$3,$4,$5,$6,(NOW() AT TIME ZONE 'UTC')::date)""",
            CAMPAIGN_ID, telegram_id, parsed.tweet_id, parsed.url, tweet_text, category,
        )
    except Exception as exc:
        error = str(exc).lower()
        if "uq" in error or "unique" in error or "duplicate" in error:
            await message.answer("This tweet was already submitted, or you have already submitted today's tweet.")
        else:
            logger.exception("[CAMPAIGN] Could not save submission for %s", telegram_id)
            await message.answer("I couldn't save that submission. Please try again.")
        return
    _pending_campaign_submissions.discard(telegram_id)
    await message.answer(
        "<b>Tweet received!</b>\n\n"
        "Your post has been saved and is awaiting the scheduled verification at 00:00 UTC.\n"
        "We'll check its content and engagement before deciding its reward.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="Campaign", callback_data="campaign:open"),
            InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        ]]),
    )


@router.callback_query(F.data == "campaign:my_submissions")
async def campaign_my_submissions(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    rows = await pool().fetch("""
        SELECT tweet_url, status, rejection_reason, likes, replies,
               reward_credits, reward_subscription_days
        FROM community_campaign_submissions
        WHERE campaign_id=$1 AND telegram_id=$2
        ORDER BY submitted_at DESC
    """, CAMPAIGN_ID, telegram_id)

    lines = ["<b>YOUR CAMPAIGN SUBMISSIONS</b>", ""]
    if not rows:
        lines.append("You haven't submitted any campaign tweets yet.")
    else:
        for index, row in enumerate(rows, start=1):
            status = str(row["status"]).capitalize()
            lines.append(
                f"<b>Submission {index} — {html.escape(status)}</b>\n"
                f"<a href='{html.escape(str(row['tweet_url']), quote=True)}'>View tweet</a>"
            )
            if row["status"] == "pending":
                lines.append("Awaiting verification at 00:00 UTC.")
            elif row["status"] == "approved":
                lines.append(
                    f"Likes: {int(row['likes'] or 0):,} · Replies: {int(row['replies'] or 0):,}"
                )
                if int(row["reward_credits"] or 0):
                    lines.append(f"Reward: {int(row['reward_credits']):,} credits")
                if int(row["reward_subscription_days"] or 0):
                    lines.append(f"Reward: {int(row['reward_subscription_days'])} subscription days")
            else:
                reason = str(row["rejection_reason"] or "The submission did not meet the campaign requirements.")
                lines.append(f"Reason: {html.escape(reason)}")
            lines.append("")

    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success", text="← Campaign", callback_data="campaign:open")],
            [InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open")],
        ]),
        disable_web_page_preview=True,
    )
    await call.answer()


def _admin_keyboard(active: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success", text="Pause Campaign" if active else "Launch Campaign",
                              callback_data="campaign:toggle")],
        [InlineKeyboardButton(style="success", text="Send Post Templates", callback_data="campaign:templates_send")],
        [InlineKeyboardButton(style="success", text="Delete Sent Templates", callback_data="campaign:templates_delete")],
        [InlineKeyboardButton(style="success", text="Pending Tweet Links", callback_data="campaign:pending:0")],
        [InlineKeyboardButton(style="success", text="Analytics", callback_data="campaign:analytics"),
         InlineKeyboardButton(style="success", text="Participants", callback_data="campaign:participants:0")],
        [InlineKeyboardButton(style="success", text="← Admin Dashboard", callback_data="reply_admin:home")],
    ])


async def _campaign_template_message(telegram_id: int, bot_username: str) -> str:
    from .bot import role_for

    code = await _participant_code(telegram_id)
    link = f"https://t.me/{bot_username.lstrip('@')}?start=camp_{code}"
    role = await role_for(telegram_id)
    access = await subscriptions.get_access(telegram_id)

    if role in {"admin", "super_admin"}:
        reward_text = (
            "<b>REWARDS</b>\n"
            "100 likes + 50 replies = 14-day subscription."
        )
    elif access["whitelisted"]:
        reward_text = (
            "<b>REWARDS</b>\n"
            "100 likes + 50 replies = 7-day subscription."
        )
    else:
        reward_text = (
            "<b>REWARDS</b>\n"
            "• Below 100 likes or 50 replies: 500 credits.\n"
            "• 100 likes + 50 replies: 1,000 credits.\n"
            "• 150 likes + 80 replies: 1,250 credits.\n"
            "• Above 150 likes + 80 replies: 1,500 credits."
        )

    return (
        "<b>NOYRA AI — CAMPAIGN POST TEMPLATES</b>\n\n"
        "Choose any style, personalize it, and post on X.\n\n"
        "<b>1. Personal</b>\n"
        "I've been exploring Noyra AI, a tool helping creators write better X replies while keeping their own voice.\n\n"
        "<b>2. Problem → Solution</b>\n"
        "Meaningful replies take time. Noyra AI makes writing thoughtful X replies easier.\n\n"
        "<b>3. Product</b>\n"
        "Noyra AI helps creators generate context-aware replies and join conversations more naturally.\n\n"
        "<b>4. Opinion</b>\n"
        "AI replies shouldn't sound robotic. They should help people express better thoughts.\n\n"
        "<b>5. Short</b>\n"
        "Better conversations start with better replies. Check out Noyra AI.\n\n"
        "<b>YOUR UNIQUE CAMPAIGN LINK</b>\n"
        f"{html.escape(link)}\n\n"
        "<b>HOW TO PARTICIPATE</b>\n"
        "• Publish a public X post about Noyra AI.\n"
        "• Include your unique referral link.\n"
        "• Submit your post link through the bot.\n"
        "• Maximum 3 posts, one per day.\n"
        "• Verification: 00:00 UTC.\n\n"
        f"{reward_text}\n\n"
        "Views don't count toward rewards. Keep your posts original and meaningful."
    )


@router.callback_query(F.data == "campaign:templates_send")
async def campaign_templates_send_prompt(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    count = int(await pool().fetchval(
        "SELECT COUNT(*) FROM user_accounts WHERE LOWER(account_status)='active'"
    ) or 0)
    await call.message.edit_text(
        "<b>SEND CAMPAIGN TEMPLATES</b>\n\n"
        f"This will send the short campaign guide and five post styles to <b>{count:,} active accounts</b>.\n"
        "Each account receives its own referral link. Continue?",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success", text="Confirm & Send", callback_data="campaign:templates_confirm")],
            [InlineKeyboardButton(style="success", text="Cancel", callback_data="campaign:admin")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "campaign:templates_confirm")
async def campaign_templates_broadcast(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    await call.answer("Sending campaign templates…")
    me = await call.bot.get_me()
    users = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE LOWER(account_status)='active' ORDER BY telegram_id"
    )
    sent = failed = 0
    for row in users:
        telegram_id = int(row["telegram_id"])
        try:
            body = await _campaign_template_message(telegram_id, str(me.username or ""))
            delivered = await call.bot.send_message(
                telegram_id,
                body,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success", text="Campaign", callback_data="campaign:open"),
                ]]),
            )
            sent += 1
            try:
                await pool().execute(
                    """INSERT INTO community_campaign_template_messages(
                           campaign_id,telegram_id,chat_id,message_id
                       ) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING""",
                    CAMPAIGN_ID, telegram_id, int(delivered.chat.id), int(delivered.message_id),
                )
            except Exception:
                logger.exception("[CAMPAIGN] Could not track template message %s for deletion", delivered.message_id)
        except Exception:
            failed += 1
            logger.info("[CAMPAIGN] Template broadcast failed for %s", telegram_id, exc_info=True)
        await asyncio.sleep(0.05)
    await call.message.edit_text(
        "<b>CAMPAIGN TEMPLATES SENT</b>\n\n"
        f"Delivered: <b>{sent:,}</b>\n"
        f"Not delivered: <b>{failed:,}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="← Campaign Controls", callback_data="campaign:admin")
        ]]),
    )


@router.callback_query(F.data == "campaign:templates_delete")
async def campaign_templates_delete_prompt(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    count = int(await pool().fetchval(
        "SELECT COUNT(*) FROM community_campaign_template_messages WHERE campaign_id=$1",
        CAMPAIGN_ID,
    ) or 0)
    if not count:
        await call.message.edit_text(
            "<b>NO TRACKED TEMPLATE MESSAGES</b>\n\nThere are no campaign template broadcasts available to delete.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="← Campaign Controls", callback_data="campaign:admin")
            ]]),
        )
        await call.answer()
        return
    await call.message.edit_text(
        "<b>DELETE SENT CAMPAIGN TEMPLATES</b>\n\n"
        f"This will attempt to delete <b>{count:,}</b> campaign template messages previously sent by the bot. "
        "Campaign submissions, referrals, rewards, and other messages will not be touched.\n\n"
        "Continue?",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success", text="Confirm Delete", callback_data="campaign:templates_delete_confirm")],
            [InlineKeyboardButton(style="success", text="Cancel", callback_data="campaign:admin")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "campaign:templates_delete_confirm")
async def campaign_templates_delete(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    await call.answer("Deleting tracked template messages…")
    rows = await pool().fetch(
        """SELECT chat_id,message_id FROM community_campaign_template_messages
           WHERE campaign_id=$1 ORDER BY sent_at""",
        CAMPAIGN_ID,
    )
    deleted = failed = 0
    for row in rows:
        chat_id = int(row["chat_id"])
        message_id = int(row["message_id"])
        try:
            await call.bot.delete_message(chat_id=chat_id, message_id=message_id)
            await pool().execute(
                """DELETE FROM community_campaign_template_messages
                   WHERE campaign_id=$1 AND chat_id=$2 AND message_id=$3""",
                CAMPAIGN_ID, chat_id, message_id,
            )
            deleted += 1
        except Exception:
            failed += 1
            logger.info(
                "[CAMPAIGN] Could not delete tracked template message chat=%s message=%s",
                chat_id, message_id, exc_info=True,
            )
        await asyncio.sleep(0.05)
    remaining = int(await pool().fetchval(
        "SELECT COUNT(*) FROM community_campaign_template_messages WHERE campaign_id=$1",
        CAMPAIGN_ID,
    ) or 0)
    await call.message.edit_text(
        "<b>CAMPAIGN TEMPLATE CLEANUP</b>\n\n"
        f"Deleted: <b>{deleted:,}</b>\n"
        f"Could not delete: <b>{failed:,}</b>\n"
        f"Still tracked: <b>{remaining:,}</b>\n\n"
        "Messages that Telegram no longer allows the bot to delete may remain.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="← Campaign Controls", callback_data="campaign:admin")
        ]]),
    )


@router.callback_query(F.data == "campaign:admin")
async def campaign_admin_open(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admins can control campaigns.", show_alert=True)
        return
    active = await campaign_active()
    stats = await _admin_stats()
    await call.message.edit_text(
        "<b>NOYRA AI — CAMPAIGN CONTROL</b>\n\n"
        f"<b>Status:</b> {'OPEN' if active else 'PAUSED'}\n"
        f"<b>Participants:</b> {stats['participants']:,}\n"
        f"<b>Submitted tweets:</b> {stats['submitted']:,}\n"
        f"<b>Pending verification:</b> {stats['pending']:,}\n"
        f"<b>Approved:</b> {stats['approved']:,}\n"
        f"<b>Rejected:</b> {stats['rejected']:,}\n"
        f"<b>Campaign referrals:</b> {stats['referrals']:,}\n"
        f"<b>Credits issued:</b> {stats['credits']:,}\n"
        f"<b>Subscription days issued:</b> {stats['subscription_days']:,}",
        parse_mode=ParseMode.HTML, reply_markup=_admin_keyboard(active),
    )
    await call.answer()


async def _admin_stats() -> dict:
    row = await pool().fetchrow("""
        SELECT (SELECT COUNT(*) FROM community_campaign_participants WHERE campaign_id=$1) AS participants,
               COUNT(*) AS submitted,
               COUNT(*) FILTER(WHERE status='pending') AS pending,
               COUNT(*) FILTER(WHERE status='approved') AS approved,
               COUNT(*) FILTER(WHERE status='rejected') AS rejected,
               COALESCE(SUM(reward_credits),0) AS credits,
               COALESCE(SUM(reward_subscription_days),0) AS subscription_days,
               (SELECT COUNT(*) FROM community_campaign_referrals WHERE campaign_id=$1) AS referrals
        FROM community_campaign_submissions WHERE campaign_id=$1
    """, CAMPAIGN_ID)
    return {k: int(row[k] or 0) for k in ("participants","submitted","pending","approved","rejected","credits","subscription_days","referrals")}


@router.callback_query(F.data == "campaign:toggle")
async def campaign_toggle(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    active = not await campaign_active()
    await set_campaign_active(active)
    await campaign_admin_open(call)


@router.callback_query(F.data == "campaign:analytics")
async def campaign_analytics(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    stats = await _admin_stats()
    rows = await pool().fetch("""
        SELECT account_category,COUNT(*) AS tweets,
               COUNT(*) FILTER(WHERE status='approved') AS approved,
               COUNT(*) FILTER(WHERE status='rejected') AS rejected,
               COALESCE(SUM(reward_credits),0) AS credits,
               COALESCE(SUM(reward_subscription_days),0) AS days
        FROM community_campaign_submissions WHERE campaign_id=$1 GROUP BY account_category
    """, CAMPAIGN_ID)
    lines = ["<b>CAMPAIGN ANALYTICS</b>", ""]
    for row in rows:
        lines.append(
            f"<b>{html.escape(str(row['account_category']).title())}</b>: "
            f"{int(row['tweets'])} tweets · {int(row['approved'])} approved · "
            f"{int(row['rejected'])} rejected · {int(row['credits']):,} credits · "
            f"{int(row['days'])} subscription days"
        )
    lines.extend(["", f"Participants: {stats['participants']}", f"Referrals: {stats['referrals']}"])
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="← Campaign Controls", callback_data="campaign:admin")
        ]]))
    await call.answer()


@router.callback_query(F.data.startswith("campaign:pending:"))
async def campaign_pending(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    try:
        offset = max(0, int(call.data.rsplit(":",1)[-1]))
    except ValueError:
        offset = 0
    rows = await pool().fetch("""
        SELECT id,telegram_id,tweet_url,tweet_text,submitted_at,account_category
        FROM community_campaign_submissions
        WHERE campaign_id=$1 AND status='pending'
        ORDER BY submitted_at ASC LIMIT 8 OFFSET $2
    """, CAMPAIGN_ID, offset)
    lines = ["<b>PENDING CAMPAIGN TWEETS</b>", ""]
    for row in rows:
        lines.append(
            f"#{int(row['id'])} · User <code>{int(row['telegram_id'])}</code> · "
            f"{html.escape(str(row['account_category']))}\n"
            f"<a href=\"{html.escape(str(row['tweet_url']), quote=True)}\">Open tweet</a>\n"
            f"{html.escape(str(row['tweet_text'])[:180])}\n"
        )
    if not rows:
        lines.append("No pending submissions.")
    buttons = []
    if offset:
        buttons.append(InlineKeyboardButton(style="success", text="← Previous", callback_data=f"campaign:pending:{max(0,offset-8)}"))
    if len(rows) == 8:
        buttons.append(InlineKeyboardButton(style="success", text="Next →", callback_data=f"campaign:pending:{offset+8}"))
    keyboard = [buttons] if buttons else []
    keyboard.append([InlineKeyboardButton(style="success", text="← Campaign Controls", callback_data="campaign:admin")])
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard), disable_web_page_preview=True)
    await call.answer()


@router.callback_query(F.data.startswith("campaign:participants:"))
async def campaign_participants(call: CallbackQuery):
    from .bot import role_for
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access required.", show_alert=True)
        return
    rows = await pool().fetch("""
        SELECT p.telegram_id,p.joined_at,
               tp.username,tp.display_name,
               COUNT(s.id) AS tweets,
               COUNT(s.id) FILTER(WHERE s.status='approved') AS approved,
               (SELECT COUNT(*) FROM community_campaign_referrals r
                WHERE r.campaign_id=p.campaign_id AND r.referrer_telegram_id=p.telegram_id) AS referrals
        FROM community_campaign_participants p
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=p.telegram_id
        LEFT JOIN community_campaign_submissions s
          ON s.campaign_id=p.campaign_id AND s.telegram_id=p.telegram_id
        WHERE p.campaign_id=$1
        GROUP BY p.campaign_id,p.telegram_id,p.joined_at,tp.username,tp.display_name
        ORDER BY p.joined_at DESC LIMIT 15
    """, CAMPAIGN_ID)
    lines = ["<b>CAMPAIGN PARTICIPANTS</b>", ""]
    for row in rows:
        username = str(row["username"] or "").strip().lstrip("@")
        display_name = str(row["display_name"] or "").strip()
        participant_label = f"@{username}" if username else display_name or "Username unavailable"
        lines.append(
            f"{html.escape(participant_label)} · "
            f"{int(row['approved'])}/{int(row['tweets'])} approved · "
            f"{int(row['referrals'])} referrals"
        )
    if not rows:
        lines.append("No participants yet.")
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="← Campaign Controls", callback_data="campaign:admin")
        ]]))
    await call.answer()


def _engagement_reward(category: str, likes: int, replies: int) -> tuple[int, int, str | None]:
    if category == "admin":
        return (0, 14, None) if likes >= 100 and replies >= 50 else (0, 0, "Admin requirement: at least 100 likes and 50 replies.")
    if category == "whitelisted":
        return (0, 7, None) if likes >= 100 and replies >= 50 else (0, 0, "Whitelisted requirement: at least 100 likes and 50 replies.")
    if likes > 150 and replies > 80:
        return 1500, 0, None
    if likes >= 150 and replies >= 80:
        return 1250, 0, None
    if likes >= 100 and replies >= 50:
        return 1000, 0, None
    return 500, 0, None


def _content_rejection(text: str) -> str | None:
    clean = re.sub(r"https?://\S+", "", str(text or "")).strip()
    if len(clean) < 60:
        return "The post needs more original detail about Noyra AI."
    if "noyra" not in clean.lower():
        return "The post must clearly discuss Noyra AI."
    promotional_spam = ("dm me", "guaranteed profit", "airdrop", "giveaway", "buy now")
    if sum(1 for phrase in promotional_spam if phrase in clean.lower()) >= 2:
        return "The post does not meet the campaign's content guidelines."
    return None


async def verify_due_submissions(bot) -> dict[str, int]:
    today = datetime.now(timezone.utc).date()
    rows = await pool().fetch("""
        SELECT * FROM community_campaign_submissions
        WHERE campaign_id=$1 AND status='pending' AND submission_day < $2
        ORDER BY submitted_at ASC LIMIT 200
    """, CAMPAIGN_ID, today)
    counts = {"approved": 0, "rejected": 0, "retry": 0}
    for row in rows:
        submission_id = int(row["id"])
        try:
            tweet = (await fetch_tweets([str(row["tweet_id"])] )).get(str(row["tweet_id"]))
            if not tweet:
                counts["retry"] += 1
                logger.warning("[CAMPAIGN] Tweet lookup returned no data for %s; verification deferred", row["tweet_id"])
                continue
        except Exception:
            counts["retry"] += 1
            logger.warning("[CAMPAIGN] Tweet verification deferred for %s", row["tweet_id"], exc_info=True)
            continue
        likes = int(tweet.get("likes") or 0)
        replies = int(tweet.get("replies") or 0)
        views = int(tweet.get("views") or 0)
        reason = _content_rejection(str(tweet.get("text") or row["tweet_text"]))
        credits, days, threshold_reason = _engagement_reward(
            str(row["account_category"]), likes, replies
        )
        reason = reason or threshold_reason
        status = "rejected" if reason else "approved"
        async with pool().acquire() as conn:
            async with conn.transaction():
                locked = await conn.fetchrow(
                    "SELECT status FROM community_campaign_submissions WHERE id=$1 FOR UPDATE",
                    submission_id,
                )
                if not locked or locked["status"] != "pending":
                    continue
                await conn.execute("""
                    UPDATE community_campaign_submissions
                    SET status=$2,rejection_reason=$3,likes=$4,replies=$5,views=$6,
                        reward_credits=$7,reward_subscription_days=$8,verified_at=NOW()
                    WHERE id=$1
                """, submission_id,status,reason,likes,replies,views,credits,days)
                if status == "approved" and credits:
                    ledger_ref = f"campaign-tweet:{CAMPAIGN_ID}:{submission_id}"
                    inserted = await conn.fetchval("""
                        INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                        VALUES($1,$2,'credit',$3,'Noyra campaign tweet reward',$4::jsonb)
                        ON CONFLICT(reference) DO NOTHING RETURNING id
                    """, int(row["telegram_id"]),credits,ledger_ref,
                        '{"campaign_id":"noyra-launch-001","submission_id":'+str(submission_id)+'}')
                    if inserted:
                        await conn.execute("""
                            INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                            ON CONFLICT(telegram_id) DO UPDATE
                            SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()
                        """,int(row["telegram_id"]),credits)
                    await conn.execute(
                        "UPDATE community_campaign_submissions SET rewarded_at=NOW() WHERE id=$1",
                        submission_id,
                    )
                elif status == "approved" and days:
                    # Subscription grant is completed below through the existing subscription service.
                    await conn.execute("UPDATE community_campaign_submissions SET rewarded_at=NOW() WHERE id=$1",submission_id)
        if status == "approved" and days:
            try:
                await subscriptions.activate_subscription(
                    int(row["telegram_id"]), None, admin_id=None, duration_days=days
                )
            except Exception:
                logger.exception("[CAMPAIGN] Subscription reward failed for submission %s",submission_id)
                await pool().execute(
                    "UPDATE community_campaign_submissions SET status='pending',rewarded_at=NULL WHERE id=$1",submission_id
                )
                counts["retry"] += 1
                continue
        if status == "approved":
            counts["approved"] += 1
        else:
            counts["rejected"] += 1
        await _notify_decision(bot,row,status,likes,replies,views,credits,days,reason)
    return counts


async def _notify_decision(bot,row,status,likes,replies,views,credits,days,reason):
    approved = status == "approved"
    status_label = "APPROVED" if approved else "REJECTED"
    reward = f"{credits:,} Credits" if credits else f"{days} Days Subscription" if days else "No reward"
    reason_line = f"\n<b>Reason:</b> {html.escape(str(reason))}" if reason else ""
    summary = (
        f"<b>NOYRA AI CAMPAIGN — {status_label}</b>\n\n"
        f"<b>Tweet:</b> #{int(row['id'])}\n"
        f"<b>Likes:</b> {likes:,}\n<b>Replies:</b> {replies:,}\n<b>Views:</b> {views:,}\n"
        f"<b>Status:</b> {status_label}\n<b>Reward:</b> {reward}{reason_line}"
    )
    user_markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard",callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="Campaign",callback_data="campaign:open"),
    ]])
    try:
        await bot.send_message(int(row["telegram_id"]),summary,parse_mode=ParseMode.HTML,reply_markup=user_markup)
    except Exception:
        logger.warning("[CAMPAIGN] Could not notify participant %s",row["telegram_id"],exc_info=True)
    admin_text = (
        "<b>CAMPAIGN TWEET REVIEW RESULT</b>\n\n"
        f"<b>Participant:</b> <code>{int(row['telegram_id'])}</code>\n"
        f"<b>Category:</b> {html.escape(str(row['account_category']))}\n"
        f"<b>Tweet:</b> <a href=\"{html.escape(str(row['tweet_url']),quote=True)}\">Open post</a>\n"
        f"<b>Content:</b> {html.escape(str(row['tweet_text'])[:500])}\n\n{summary}"
    )
    for admin_id in get_settings().super_admin_ids:
        try:
            await bot.send_message(admin_id,admin_text,parse_mode=ParseMode.HTML,disable_web_page_preview=True)
        except Exception:
            logger.warning("[CAMPAIGN] Could not notify Super Admin %s",admin_id,exc_info=True)


async def verification_worker(bot) -> None:
    """Run verification once shortly after 00:00 UTC and retry deferred API failures."""
    last_day = None
    while True:
        now = datetime.now(timezone.utc)
        if now.hour == 0 and now.minute >= 0 and last_day != now.date():
            try:
                result = await verify_due_submissions(bot)
                last_day = now.date()
                logger.info("[CAMPAIGN] Midnight verification completed: %s",result)
            except Exception:
                logger.exception("[CAMPAIGN] Midnight verification failed")
        await asyncio.sleep(30)
