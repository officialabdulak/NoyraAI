from __future__ import annotations



import asyncio

import html

import logging

from dataclasses import dataclass



from aiogram import Dispatcher, F, Router

from aiogram.enums import ParseMode

from aiogram.filters import Command, CommandStart

from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message



from .config import get_settings

from . import repository

from .resolver import (

    ResolvedTweet,

    resolve_input,

    resolve_tweet_links,

)

from .generator import (

    GeneratedReply,

    generate_reply,

    generate_replies_batch,

)

from .twitter import extract_tweet_links





logger = logging.getLogger(__name__)

router = Router()



# Keep well below Telegram's 4096-character message ceiling so HTML

# entity markup never pushes a result chunk over the limit.

RESULT_CHUNK_LIMIT = 3600



# Update the same progress message roughly once per second.

PROGRESS_INTERVAL_SECONDS = 1.0



# Keep large community batches stable instead of flooding the model provider.

GENERATION_CONCURRENCY = 8



# Telegram may split a huge pasted/forwarded link list into multiple messages.

# Collect consecutive link messages briefly and process them as one batch.

BATCH_COLLECTION_SECONDS = 1.5



# Temporary resolver/generator failures are retried internally. They are not

# exposed as frontend failures unless the link/tweet itself is permanently

# unavailable after lookup retries.

BATCH_RESOLVE_ATTEMPTS = 3

BATCH_GENERATION_ATTEMPTS = 3

BATCH_RETRY_DELAY_SECONDS = 1.0



# Super-admin add/remove flows are intentionally lightweight. They only hold

# the pending action while the user sends a Telegram ID.

_pending_admin_actions: dict[int, str] = {}



# (chat_id, telegram_id) -> pending collected link batch.

_pending_link_batches: dict[tuple[int, int], dict] = {}

_pending_link_batches_lock = asyncio.Lock()



# Serialize generation per creator so parallel messages cannot bypass the

# external daily limit.

_user_generation_locks: dict[int, asyncio.Lock] = {}





@dataclass

class BatchItem:

    resolved: ResolvedTweet | None

    error: str | None = None





async def role_for(telegram_id: int) -> str | None:

    settings = get_settings()



    if telegram_id in settings.super_admin_ids:

        return "super_admin"



    if await repository.is_reply_admin(

        telegram_id

    ):

        return "admin"



    row = await repository.get_access(

        telegram_id

    )



    if not row:

        return None



    if not bool(row["active"]):

        return None



    role = str(

        row["role"]

    ).strip().lower()



    if role not in {

        "creator",

        "admin",

        "super_admin",

    }:

        logger.warning(

            "[ACCESS] Invalid stored role for Telegram ID %s: %s",

            telegram_id,

            role,

        )

        return None



    return role





def _display_name_from_user(

    user,

) -> str:

    name = (

        getattr(

            user,

            "full_name",

            None,

        )

        or getattr(

            user,

            "first_name",

            None,

        )

        or "there"

    )



    return str(name).strip() or "there"





async def _remember_user(

    user,

) -> None:

    if not user:

        return



    try:

        await repository.upsert_telegram_profile(

            int(user.id),

            display_name=_display_name_from_user(

                user

            ),

            username=getattr(

                user,

                "username",

                None,

            ),

        )

    except Exception:

        logger.exception(

            "[PROFILE] Could not store Telegram profile for %s",

            getattr(

                user,

                "id",

                "unknown",

            ),

        )





def _admin_panel_keyboard(

    *,

    is_super_admin: bool,

) -> InlineKeyboardMarkup:

    rows = [

        [

            InlineKeyboardButton(

                text="Reply Style",

                callback_data="reply_style:open",

            )

        ],

        [

            InlineKeyboardButton(

                text="Bot Status",

                callback_data="reply_admin:status",

            )

        ],

    ]



    if is_super_admin:
        rows.append([InlineKeyboardButton(text="System Controls", callback_data="reply_admin:system")])
        rows.insert(

            0,

            [

                InlineKeyboardButton(

                    text="Creator Reply Access",

                    callback_data="reply_admin:creator_access",

                )

            ],

        )



        rows.insert(

            1,

            [

                InlineKeyboardButton(

                    text="Analytics",

                    callback_data="reply_admin:analytics",

                )

            ],

        )



        rows.insert(

            2,

            [

                InlineKeyboardButton(

                    text="Manage Admins",

                    callback_data="reply_admin:manage_admins",

                )

            ],

        )



    return InlineKeyboardMarkup(

        inline_keyboard=rows

    )





def _back_to_admin_keyboard() -> InlineKeyboardMarkup:

    return InlineKeyboardMarkup(

        inline_keyboard=[

            [

                InlineKeyboardButton(

                    text="Back",

                    callback_data="reply_admin:home",

                )

            ]

        ]

    )





async def _creator_access_keyboard() -> InlineKeyboardMarkup:

    external_allowed = (

        await repository.get_creator_external_replies_allowed()

    )



    return InlineKeyboardMarkup(

        inline_keyboard=[

            [

                InlineKeyboardButton(

                    text=(

                        "[✓] Client Tweets Only"

                        if not external_allowed

                        else "[ ] Client Tweets Only"

                    ),

                    callback_data="reply_admin:creator_mode:client",

                )

            ],

            [

                InlineKeyboardButton(

                    text=(

                        "[✓] Any X Tweet"

                        if external_allowed

                        else "[ ] Any X Tweet"

                    ),

                    callback_data="reply_admin:creator_mode:any",

                )

            ],

            [

                InlineKeyboardButton(

                    text="Creator Daily Limit",

                    callback_data="reply_admin:creator_limit",

                )

            ],

            [

                InlineKeyboardButton(

                    text="Back",

                    callback_data="reply_admin:home",

                )

            ],

        ]

    )





REPLY_STYLE_META = {
    # Preserve saved database keys and generation behavior.
    "balanced": {"label": "Quick Take", "range": "4–7 words", "description": "One focused observation."},
    "standard": {"label": "Conversation", "range": "7–11 words", "description": "Room for a useful additional point."},
    "detailed": {"label": "Deeper Take", "range": "11–15 words", "description": "More context without repeating the tweet."},
}


def _creator_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✍️ Reply Style", callback_data="reply_style:open")
    ]])


def _reply_style_text(current: str) -> str:
    mode = current if current in REPLY_STYLE_META else "balanced"
    selection = REPLY_STYLE_META[mode]
    return (
        "✍️ <b>KORVEX · REPLY STYLE</b>\n\n"
        f"<b>Selected:</b> {selection['label']} ✅\n"
        f"<b>Length:</b> {selection['range']}\n\n"
        "Choose how much space a reply has to contribute something useful.\n"
        "• Quick Take — one clear observation\n"
        "• Conversation — a specific added point\n"
        "• Deeper Take — additional context or implication\n\n"
        "The style controls length, <b>not</b> the quality standard. "
        "Every reply must relate to the whole tweet and add value.\n\n"
        "<i>Client tweets always follow Korvex campaign rules.</i>"
    )


def _reply_style_keyboard(current: str) -> InlineKeyboardMarkup:
    mode = current if current in REPLY_STYLE_META else "balanced"
    rows = []
    for key in ("balanced", "standard", "detailed"):
        meta = REPLY_STYLE_META[key]
        selected = key == mode
        label = f"{'✅' if selected else '▫️'} {meta['label']} · {meta['range']}"
        rows.append([InlineKeyboardButton(
            text=label,
            callback_data="reply_style:open" if selected else f"reply_style:set:{key}",
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data="reply_style:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _manage_admins_keyboard() -> InlineKeyboardMarkup:

    return InlineKeyboardMarkup(

        inline_keyboard=[

            [

                InlineKeyboardButton(

                    text="Add Admin",

                    callback_data="reply_admin:add_admin",

                )

            ],

            [

                InlineKeyboardButton(

                    text="View Admins",

                    callback_data="reply_admin:view_admins",

                )

            ],

            [

                InlineKeyboardButton(

                    text="Remove Admin",

                    callback_data="reply_admin:remove_admin",

                )

            ],

            [

                InlineKeyboardButton(

                    text="Back",

                    callback_data="reply_admin:home",

                )

            ],

        ]

    )





async def _render_admin_home(

    target,

    *,

    role: str,

    welcome_name: str | None = None,

) -> None:

    is_super = (

        role == "super_admin"

    )



    panel_text = (

        "Korvex Reply Admin\n\n"

        + (

            "Super Admin access."

            if is_super

            else "Admin access."

        )

    )



    text = (

        f"Welcome back, <b>{welcome_name}</b>.\n\n"

        f"{panel_text}"

        if welcome_name

        else panel_text

    )



    markup = _admin_panel_keyboard(

        is_super_admin=is_super

    )



    if isinstance(

        target,

        CallbackQuery,

    ):

        try:

            await target.message.edit_text(

                text,

                reply_markup=markup,

                parse_mode=ParseMode.HTML,

            )

        except Exception as exc:

            if "message is not modified" not in str(exc).lower():

                raise

    else:

        await target.answer(

            text,

            reply_markup=markup,

            parse_mode=ParseMode.HTML,

        )





async def _resolve_admin_identity(

    bot,

    telegram_id: int,

) -> tuple[str, str | None]:

    profile = await repository.get_telegram_profile(

        telegram_id

    )



    if profile:

        display_name = (

            str(

                profile["display_name"]

                or ""

            ).strip()

        )



        username = (

            str(

                profile["username"]

                or ""

            ).strip()

            or None

        )



        if display_name:

            return (

                display_name,

                username,

            )



    try:

        chat = await bot.get_chat(

            telegram_id

        )



        display_name = (

            getattr(

                chat,

                "full_name",

                None,

            )

            or getattr(

                chat,

                "first_name",

                None,

            )

            or str(telegram_id)

        )



        username = getattr(

            chat,

            "username",

            None,

        )



        await repository.upsert_telegram_profile(

            telegram_id,

            display_name=str(

                display_name

            ),

            username=username,

        )



        return (

            str(display_name),

            (

                str(username)

                if username

                else None

            ),

        )



    except Exception:

        return (

            str(telegram_id),

            None,

        )





async def _admin_list_text(

    bot,

) -> str:

    settings = get_settings()



    records = await repository.list_reply_admin_records()



    by_id: dict[

        int,

        dict,

    ] = {

        int(

            row["telegram_id"]

        ): dict(row)

        for row in records

    }



    for telegram_id in settings.super_admin_ids:

        row = by_id.get(

            int(telegram_id),

            {},

        )



        row.update(

            {

                "telegram_id": int(

                    telegram_id

                ),

                "role": "super_admin",

                "source": "config",

            }

        )



        by_id[

            int(telegram_id)

        ] = row



    if not by_id:

        return (

            "Admin List\n\n"

            "No admins found."

        )



    super_rows = []

    admin_rows = []



    for telegram_id, row in by_id.items():

        display_name = (

            str(

                row.get(

                    "display_name",

                    "",

                )

                or ""

            ).strip()

        )



        username = (

            str(

                row.get(

                    "username",

                    "",

                )

                or ""

            ).strip()

        )



        if not display_name:

            (

                display_name,

                fetched_username,

            ) = await _resolve_admin_identity(

                bot,

                telegram_id,

            )



            username = (

                username

                or fetched_username

                or ""

            )



        safe_name = html.escape(

            display_name

            or str(telegram_id)

        )



        username_line = (

            f"\nUsername: @{html.escape(username)}"

            if username

            else ""

        )



        entry = (

            f"{safe_name}\n"

            f"ID: <code>{telegram_id}</code>"

            f"{username_line}"

        )



        if (

            row.get(

                "role"

            )

            == "super_admin"

        ):

            super_rows.append(

                entry

            )

        else:

            admin_rows.append(

                entry

            )



    sections = [

        "Admin List"

    ]



    if super_rows:

        sections.append(

            "Super Admins\n\n"

            + "\n\n".join(

                super_rows

            )

        )



    if admin_rows:

        sections.append(

            "Admins\n\n"

            + "\n\n".join(

                admin_rows

            )

        )



    return "\n\n".join(

        sections

    )





@router.message(CommandStart())

async def start(message: Message):

    telegram_id = message.from_user.id



    await _remember_user(

        message.from_user

    )



    role = await role_for(

        telegram_id

    )



    if role is None:

        await message.answer(

            "Access is not active for this Korvex Reply Bot account."

        )

        return



    safe_name = html.escape(

        _display_name_from_user(

            message.from_user

        )

    )



    # Admins and Super Admins open directly into the same panel as /admin.

    if role in {

        "admin",

        "super_admin",

    }:

        _pending_admin_actions.pop(

            telegram_id,

            None,

        )



        await _render_admin_home(

            message,

            role=role,

            welcome_name=safe_name,

        )

        return



    # Keep the creator welcome intentionally short.

    await message.answer(

        f"Welcome back, <b>{safe_name}</b>.\n\n"

        "Send a quest code or paste one or multiple X tweet links.",

        parse_mode=ParseMode.HTML,

        reply_markup=_creator_home_keyboard(),

    )





@router.callback_query(
    F.data == "reply_style:open"
)
async def reply_style_open(
    call: CallbackQuery,
):
    role = await role_for(
        call.from_user.id
    )

    if role is None:
        await call.answer(
            "Reply Bot access is not active.",
            show_alert=True,
        )
        return

    await _remember_user(
        call.from_user
    )

    current = (
        await repository.get_creator_reply_style(
            call.from_user.id
        )
    )

    from aiogram.exceptions import TelegramBadRequest
    try:
        await call.message.edit_text(
            _reply_style_text(current),
            parse_mode=ParseMode.HTML,
            reply_markup=_reply_style_keyboard(current),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await call.answer()


@router.callback_query(
    F.data.startswith(
        "reply_style:set:"
    )
)
async def reply_style_set(
    call: CallbackQuery,
):
    role = await role_for(
        call.from_user.id
    )

    if role is None:
        await call.answer(
            "Reply Bot access is not active.",
            show_alert=True,
        )
        return

    mode = call.data.rsplit(
        ":",
        1,
    )[-1].strip().lower()

    if mode not in REPLY_STYLE_META:
        await call.answer(
            "Invalid reply style.",
            show_alert=True,
        )
        return

    await repository.set_creator_reply_style(
        call.from_user.id,
        mode,
    )

    await call.message.edit_text(
        _reply_style_text(
            mode
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=(
            _reply_style_keyboard(
                mode
            )
        ),
    )

    await call.answer(
        "Reply style updated."
    )


@router.callback_query(
    F.data == "reply_style:back"
)
async def reply_style_back(
    call: CallbackQuery,
):
    role = await role_for(
        call.from_user.id
    )

    if role is None:
        await call.answer(
            "Reply Bot access is not active.",
            show_alert=True,
        )
        return

    if role in {
        "admin",
        "super_admin",
    }:
        await _render_admin_home(
            call,
            role=role,
        )

    else:
        safe_name = html.escape(
            _display_name_from_user(
                call.from_user
            )
        )

        await call.message.edit_text(
            f"Welcome back, <b>{safe_name}</b>.\n\n"
            "Send a quest code or paste one or multiple X tweet links.",
            parse_mode=ParseMode.HTML,
            reply_markup=(
                _creator_home_keyboard()
            ),
        )

    await call.answer()


@router.message(Command("help"))

async def help_cmd(message: Message):

    await start(message)





@router.message(Command("admin"))

async def admin_cmd(

    message: Message,

):

    await _remember_user(

        message.from_user

    )



    role = await role_for(

        message.from_user.id

    )



    if role not in {

        "admin",

        "super_admin",

    }:

        await message.answer(

            "Admin access is required."

        )

        return



    _pending_admin_actions.pop(

        message.from_user.id,

        None,

    )



    await _render_admin_home(

        message,

        role=role,

    )





@router.callback_query(

    F.data == "reply_admin:home"

)

async def reply_admin_home(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role not in {

        "admin",

        "super_admin",

    }:

        await call.answer(

            "Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions.pop(

        call.from_user.id,

        None,

    )



    await _remember_user(

        call.from_user

    )



    await _render_admin_home(

        call,

        role=role,

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:analytics"

)

async def reply_admin_analytics(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    stats = (

        await repository.get_reply_bot_analytics()

    )



    active_today = int(

        stats["active_today"]

    )



    replies_today = int(

        stats["replies_today"]

    )



    average_today = (

        replies_today

        / active_today

        if active_today

        else 0.0

    )



    text = (
        "📊 <b>KORVEX · REPLY ANALYTICS</b>\n\n"
        "<b>✍️ Generated replies</b>\n"
        f"Today: <b>{stats['replies_today']:,}</b>   |   7 days: <b>{stats['replies_7d']:,}</b>\n"
        f"30 days: {stats['replies_30d']:,}   |   Total: {stats['replies_total']:,}\n\n"
        "<b>👥 Creator activity</b>\n"
        f"Generated today: {stats['generators_today']:,} creators\n"
        f"Generated in 7 days: {stats['generators_7d']:,}\n"
        f"Generated in 30 days: {stats['generators_30d']:,}\n\n"
        "<b>📈 Audience & usage</b>\n"
        f"Total users: {stats['total_users']:,}   |   New today: {stats['new_users_today']:,}\n"
        f"Active today: {stats['active_today']:,}   |   7 days: {stats['active_7d']:,}\n"
        f"Active 30 days: {stats['active_30d']:,}\n"
        f"Tweets processed today: {stats['tweets_today']:,}\n"
        f"Tweets processed all time: {stats['tweets_total']:,}\n"
        f"Average per active user today: {average_today:.1f}\n\n"
        "<i>Generated = saved by the bot, not confirmed delivered or posted on X. "
        "Use Reply History to audit creators and actual reply text.</i>"
    )

    await call.message.edit_text(

        text,
        parse_mode=ParseMode.HTML,

        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='🔎 View Creator Reply History', callback_data='audit:creators:0')], [InlineKeyboardButton(text='Back', callback_data='reply_admin:home')]]),

    )



    await call.answer()





# Super-admin reply audit, using the existing generated-replies history.
# Keep pagination bounded so Telegram never receives an oversized edit.
_AUDIT_PAGE_SIZE = 5


async def _audit_safe_edit(call: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup) -> None:
    from aiogram.exceptions import TelegramBadRequest
    try:
        await call.message.edit_text(text, parse_mode=ParseMode.HTML,
                                     reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await call.answer()


@router.callback_query(F.data.startswith("audit:creators:"))
async def audit_creators(call: CallbackQuery) -> None:
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        page = max(0, int(call.data.split(":")[-1]))
    except (ValueError, IndexError):
        await call.answer("Invalid page.", show_alert=True)
        return
    count, rows = await repository.audit_reply_creators(
        offset=page * _AUDIT_PAGE_SIZE, limit=_AUDIT_PAGE_SIZE
    )
    max_page = max(0, (count - 1) // _AUDIT_PAGE_SIZE)
    if page > max_page:
        page = max_page
        count, rows = await repository.audit_reply_creators(
            offset=page * _AUDIT_PAGE_SIZE, limit=_AUDIT_PAGE_SIZE
        )
    lines = ["<b>Reply Analytics — Creators</b>",
             f"People with generated replies: {count}",
             f"Page {page + 1}/{max_page + 1}", ""]
    buttons = []
    for row in rows:
        uid = int(row["telegram_id"])
        name = str(row["display_name"])
        safe = html.escape(name)
        lines.append(f'• <a href="tg://user?id={uid}">{safe}</a> '
                     f'— {row["total_generated"]} total, {row["today_generated"]} today')
        buttons.append([InlineKeyboardButton(
            text=f'📄 {name[:22]} · {row["total_generated"]}',
            callback_data=f"audit:user:{uid}:0")])
    pager = []
    if page > 0:
        pager.append(InlineKeyboardButton(text="◀ Previous", callback_data=f"audit:creators:{page-1}"))
    if page < max_page:
        pager.append(InlineKeyboardButton(text="Next ▶", callback_data=f"audit:creators:{page+1}"))
    if pager:
        buttons.append(pager)
    buttons.append([InlineKeyboardButton(text="Back to Analytics", callback_data="reply_admin:analytics")])
    await _audit_safe_edit(call, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("audit:user:"))
async def audit_user_replies(call: CallbackQuery) -> None:
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        _, _, raw_id, raw_page = call.data.split(":")
        uid, page = int(raw_id), max(0, int(raw_page))
        if uid <= 0:
            raise ValueError("Invalid user")
    except (ValueError, IndexError):
        await call.answer("Invalid selection.", show_alert=True)
        return
    count = await repository.audit_creator_reply_count(uid)
    max_page = max(0, (count-1)//_AUDIT_PAGE_SIZE)
    page = min(page, max_page)
    rows = await repository.audit_creator_replies(
        uid, offset=page*_AUDIT_PAGE_SIZE, limit=_AUDIT_PAGE_SIZE
    )
    profile = await repository.get_telegram_profile(uid)
    name = str(profile["display_name"] or profile["username"] or uid) if profile else str(uid)
    lines = [f'<b>Generated Replies — <a href="tg://user?id={uid}">{html.escape(name)}</a></b>',
             f"Total: {count} | Page {page+1}/{max_page+1}",
             "Saved generations, not proof of publication on X.", ""]
    for index, row in enumerate(rows, page*_AUDIT_PAGE_SIZE+1):
        tweet_id = str(row["tweet_id"])
        # Tweet IDs come from our resolver and must be numeric to construct a link.
        url = f"https://x.com/i/status/{tweet_id}" if tweet_id.isdecimal() else None
        date = row["created_at"].strftime("%Y-%m-%d %H:%M UTC")
        label = f'<a href="{url}">Reply on 𝕏</a>' if url else 'Tweet ID: ' + html.escape(tweet_id)
        reply = html.escape(str(row["reply_text"]))
        lines.append(f"<b>{index}. {label}</b> · {date}\n<code>{reply}</code>")
    buttons = []
    pager = []
    if page > 0:
        pager.append(InlineKeyboardButton(text="◀ Previous", callback_data=f"audit:user:{uid}:{page-1}"))
    if page < max_page:
        pager.append(InlineKeyboardButton(text="View more ▶", callback_data=f"audit:user:{uid}:{page+1}"))
    if pager:
        buttons.append(pager)
    buttons.append([InlineKeyboardButton(text="👥 All Creators", callback_data="audit:creators:0")])
    await _audit_safe_edit(call, "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(

    F.data == "reply_admin:creator_access"

)

async def reply_admin_creator_access(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    external_allowed = (

        await repository.get_creator_external_replies_allowed()

    )



    mode = (

        "Any X Tweet"

        if external_allowed

        else "Client Tweets Only"

    )



    daily_limit = (

        await repository.get_creator_external_daily_limit()

    )



    await call.message.edit_text(

        "Creator Reply Access\n\n"

        f"Current mode: {mode}\n"

        f"Any X Tweet daily limit: {daily_limit}\n\n"

        "The daily limit applies only while creators can reply to Any X Tweet. "

        "Client Tweets Only remains unlimited. "

        "Admins and Super Admins remain unlimited.",

        reply_markup=(

            await _creator_access_keyboard()

        ),

    )



    await call.answer()





@router.callback_query(

    F.data.startswith(

        "reply_admin:creator_mode:"

    )

)

async def reply_admin_creator_mode(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    mode = call.data.rsplit(

        ":",

        1,

    )[-1]



    enabled = (

        mode == "any"

    )



    await repository.set_creator_external_replies_allowed(

        enabled

    )



    current = (

        "Any X Tweet"

        if enabled

        else "Client Tweets Only"

    )



    daily_limit = (

        await repository.get_creator_external_daily_limit()

    )



    await call.message.edit_text(

        "Creator Reply Access\n\n"

        f"Current mode: {current}\n"

        f"Any X Tweet daily limit: {daily_limit}\n\n"

        "The daily limit applies only while creators can reply to Any X Tweet. "

        "Client Tweets Only remains unlimited. "

        "Admins and Super Admins remain unlimited.",

        reply_markup=(

            await _creator_access_keyboard()

        ),

    )



    await call.answer(

        "Creator reply access updated."

    )





@router.callback_query(

    F.data == "reply_admin:creator_limit"

)

async def reply_admin_creator_limit(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    current_limit = (

        await repository.get_creator_external_daily_limit()

    )



    _pending_admin_actions[

        call.from_user.id

    ] = "creator_limit"



    await call.message.edit_text(

        "Creator Daily Limit\n\n"

        f"Current limit: {current_limit} replies per day.\n\n"

        "Send the new daily limit as a whole number.\n"

        "Example: 100, 250, 500",

        reply_markup=(

            _back_to_admin_keyboard()

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:manage_admins"

)

async def reply_admin_manage_admins(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions.pop(

        call.from_user.id,

        None,

    )



    await call.message.edit_text(

        "Manage Admins",

        reply_markup=(

            _manage_admins_keyboard()

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:add_admin"

)

async def reply_admin_add_admin_prompt(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions[

        call.from_user.id

    ] = "add"



    await call.message.edit_text(

        "Add Admin\n\n"

        "Send the Telegram ID of the admin you want to add.",

        reply_markup=(

            _back_to_admin_keyboard()

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:remove_admin"

)

async def reply_admin_remove_admin_prompt(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions[

        call.from_user.id

    ] = "remove"



    await call.message.edit_text(

        "Remove Admin\n\n"

        "Send the Telegram ID of the Reply Bot admin you want to remove.",

        reply_markup=(

            _back_to_admin_keyboard()

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:view_admins"

)

async def reply_admin_view_admins(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    text = await _admin_list_text(

        call.bot

    )



    await call.message.edit_text(

        text,

        parse_mode=ParseMode.HTML,

        reply_markup=(

            InlineKeyboardMarkup(

                inline_keyboard=[

                    [

                        InlineKeyboardButton(

                            text="Back",

                            callback_data="reply_admin:manage_admins",

                        )

                    ]

                ]

            )

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:status"

)

async def reply_admin_status(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role not in {

        "admin",

        "super_admin",

    }:

        await call.answer(

            "Admin access is required.",

            show_alert=True,

        )

        return



    counts = await repository.bot_status_counts()



    external_allowed = (

        await repository.get_creator_external_replies_allowed()

    )



    creator_mode = (

        "Any X Tweet"

        if external_allowed

        else "Client Tweets Only"

    )



    daily_limit = (

        await repository.get_creator_external_daily_limit()

    )



    text = (

        "Bot Status\n\n"

        f"Creator Reply Access: {creator_mode}\n"

        f"Any X Tweet Daily Limit: {daily_limit}\n"

        f"Active Creators: {counts['active_creators']}\n"

        f"Active Clients: {counts['active_clients']}\n"

        f"Reply Bot Admins: {counts['reply_admins']}"

    )



    await call.message.edit_text(

        text,

        reply_markup=(

            _back_to_admin_keyboard()

        ),

    )



    await call.answer()





async def _handle_pending_admin_action(

    message: Message,

) -> bool:

    action = _pending_admin_actions.get(

        message.from_user.id

    )



    if not action:

        return False



    role = await role_for(

        message.from_user.id

    )



    if role != "super_admin":

        _pending_admin_actions.pop(

            message.from_user.id,

            None,

        )

        return False



    raw = (

        message.text

        or ""

    ).strip()



    if action == "creator_limit":

        if not raw.isdigit():

            await message.answer(

                "Send a valid whole-number daily limit."

            )

            return True



        new_limit = int(

            raw

        )



        if (

            new_limit < 1

            or new_limit > 100000

        ):

            await message.answer(

                "Daily limit must be between 1 and 100000."

            )

            return True



        await repository.set_creator_external_daily_limit(

            new_limit

        )



        _pending_admin_actions.pop(

            message.from_user.id,

            None,

        )



        await message.answer(

            "Creator Daily Limit Updated\n\n"

            f"Any X Tweet limit: {new_limit} replies per creator per day.\n\n"

            "Client Tweets Only remains unlimited.",

            reply_markup=(

                _back_to_admin_keyboard()

            ),

        )

        return True



    if not raw.isdigit():

        await message.answer(

            "Send a valid numeric Telegram ID."

        )

        return True



    target_id = int(

        raw

    )



    settings = get_settings()



    if action == "add":

        if target_id in settings.super_admin_ids:

            await message.answer(

                "That account is already a Super Admin.",

                reply_markup=(

                    _back_to_admin_keyboard()

                ),

            )



            _pending_admin_actions.pop(

                message.from_user.id,

                None,

            )



            return True



        await repository.add_reply_admin(

            target_id,

            added_by=message.from_user.id,

        )



        (

            display_name,

            username,

        ) = await _resolve_admin_identity(

            message.bot,

            target_id,

        )



        safe_name = html.escape(

            display_name

        )



        username_line = (

            f"\nUsername: @{html.escape(username)}"

            if username

            else ""

        )



        await message.answer(

            "Admin Added\n\n"

            f"{safe_name}\n"

            f"ID: <code>{target_id}</code>"

            f"{username_line}",

            parse_mode=ParseMode.HTML,

            reply_markup=(

                _back_to_admin_keyboard()

            ),

        )



    elif action == "remove":

        if target_id in settings.super_admin_ids:

            await message.answer(

                "A configured Super Admin cannot be removed from this panel.",

                reply_markup=(

                    _back_to_admin_keyboard()

                ),

            )



            _pending_admin_actions.pop(

                message.from_user.id,

                None,

            )



            return True



        removed = await repository.remove_reply_admin(

            target_id

        )



        if removed:

            await message.answer(

                "Admin Removed\n\n"

                f"ID: <code>{target_id}</code>",

                parse_mode=ParseMode.HTML,

                reply_markup=(

                    _back_to_admin_keyboard()

                ),

            )

        else:

            await message.answer(

                "That ID is not a removable Reply Bot admin. "

                "Production-managed admins must be changed from Korvex Production.",

                reply_markup=(

                    _back_to_admin_keyboard()

                ),

            )



    _pending_admin_actions.pop(

        message.from_user.id,

        None,

    )



    return True





async def _delete_user_message(

    message: Message,

) -> None:

    """

    Best-effort deletion.



    Telegram permissions differ by chat type. If Telegram does not allow

    the bot to delete the incoming user message, processing continues.

    """

    try:

        await message.delete()

    except Exception:

        logger.debug(

            "[BATCH] Could not delete incoming message chat=%s message=%s",

            message.chat.id,

            message.message_id,

            exc_info=True,

        )





def _tweet_url(

    resolved: ResolvedTweet,

) -> str:

    url = (

        resolved.tweet_url

        or ""

    ).strip()



    if url:

        return url



    username = (

        resolved.client_username

        or ""

    ).strip().lstrip("@")



    if username:

        return (

            f"https://x.com/"

            f"{username}/status/{resolved.tweet_id}"

        )



    return (

        f"https://x.com/i/status/"

        f"{resolved.tweet_id}"

    )





def _result_block(

    resolved: ResolvedTweet,

    generated: GeneratedReply,

    number: int | None = None,

) -> str:

    safe_url = html.escape(

        _tweet_url(resolved),

        quote=True,

    )



    safe_reply = html.escape(

        generated.text.strip()

    )



    # One result block:

    #

    # Reply on 𝕏   <- clickable original tweet link

    # reply text   <- Telegram code area for easy tap/long-press copying

    prefix = (

        f"{number}. "

        if number is not None

        else ""

    )



    return (

        f'{prefix}<a href="{safe_url}"><b>Reply on 𝕏</b></a>\n\n'

        f"<code>{safe_reply}</code>"

    )





def _split_result_blocks(

    blocks: list[str],

) -> list[str]:

    """

    Split only between complete tweet/reply blocks.

    A reply block is never cut in half.

    """

    if not blocks:

        return []



    chunks: list[str] = []

    current = ""



    for block in blocks:

        candidate = (

            block

            if not current

            else f"{current}\n\n{block}"

        )



        if (

            current

            and len(candidate) > RESULT_CHUNK_LIMIT

        ):

            chunks.append(current)

            current = block

        else:

            current = candidate



    if current:

        chunks.append(current)



    return chunks





def _generation_lock(

    telegram_id: int,

) -> asyncio.Lock:

    lock = _user_generation_locks.get(

        int(

            telegram_id

        )

    )



    if lock is None:

        lock = asyncio.Lock()

        _user_generation_locks[

            int(

                telegram_id

            )

        ] = lock



    return lock





async def _external_daily_remaining(

    *,

    role: str,

    telegram_id: int,

) -> int | None:

    """

    None means no daily cap applies:

    - Client Tweets Only mode

    - Admin

    - Super Admin

    """

    if role != "creator":

        return None



    external_allowed = (

        await repository.get_creator_external_replies_allowed()

    )



    if not external_allowed:

        return None



    used = await repository.get_creator_daily_delivered_count(

        telegram_id

    )



    daily_limit = (

        await repository.get_creator_external_daily_limit()

    )



    return max(

        0,

        daily_limit - used,

    )





def _split_link_list_messages(

    *,

    title: str,

    links: list[str],

) -> list[str]:

    if not links:

        return []



    chunks: list[str] = []

    current = f"{title}\n\n"



    for link in links:

        line = f"{link}\n\n"



        if (

            len(current) + len(line) > RESULT_CHUNK_LIMIT

            and current.strip() != title

        ):

            chunks.append(

                current.rstrip()

            )

            current = f"{title} (continued)\n\n"



        current += line



    if current.strip():

        chunks.append(

            current.rstrip()

        )



    return chunks





async def _send_retry_links(

    *,

    message: Message,

    failed_links: list[str],

    not_processed_links: list[str],

) -> None:

    for title, links in (

        (

            f"Failed Links ({len(failed_links)})",

            failed_links,

        ),

        (

            f"Not Processed Links ({len(not_processed_links)})",

            not_processed_links,

        ),

    ):

        for chunk in _split_link_list_messages(

            title=title,

            links=links,

        ):

            await message.bot.send_message(

                chat_id=message.chat.id,

                text=chunk,

                disable_web_page_preview=True,

            )





async def _flush_collected_link_batch(

    key: tuple[int, int],

    version: int,

) -> None:

    await asyncio.sleep(

        BATCH_COLLECTION_SECONDS

    )



    async with _pending_link_batches_lock:

        entry = _pending_link_batches.get(

            key

        )



        if (

            not entry

            or int(

                entry.get(

                    "version",

                    0,

                )

            ) != version

        ):

            return



        _pending_link_batches.pop(

            key,

            None,

        )



    message = entry["message"]

    links = list(

        entry["links"]

    )

    role = str(

        entry["role"]

    )

    telegram_id = int(

        entry["telegram_id"]

    )



    try:

        await _handle_link_batch(

            message=message,

            role=role,

            telegram_id=telegram_id,

            links=links,

        )

    except Exception:

        logger.exception(

            "[KORVEX REPLY] Collected batch failed "

            "for Telegram ID %s",

            telegram_id,

        )



        try:

            await message.bot.send_message(

                chat_id=message.chat.id,

                text=(

                    "Could not complete this reply batch right now. "

                    "The links below were not processed."

                ),

            )



            await _send_retry_links(

                message=message,

                failed_links=[],

                not_processed_links=links,

            )

        except Exception:

            logger.exception(

                "[KORVEX REPLY] Could not return unprocessed links "

                "for Telegram ID %s",

                telegram_id,

            )





async def _queue_link_batch(

    *,

    message: Message,

    role: str,

    telegram_id: int,

    links: list[str],

) -> None:

    await _delete_user_message(

        message

    )



    key = (

        int(

            message.chat.id

        ),

        int(

            telegram_id

        ),

    )



    async with _pending_link_batches_lock:

        entry = _pending_link_batches.get(

            key

        )



        if entry is None:

            entry = {

                "message": message,

                "role": role,

                "telegram_id": telegram_id,

                "links": [],

                "seen": set(),

                "version": 0,

            }

            _pending_link_batches[

                key

            ] = entry



        entry["message"] = message

        entry["role"] = role



        for link in links:

            clean = str(

                link

            ).strip()



            if (

                not clean

                or clean in entry["seen"]

            ):

                continue



            entry["seen"].add(

                clean

            )

            entry["links"].append(

                clean

            )



        entry["version"] = int(

            entry.get(

                "version",

                0,

            )

        ) + 1



        version = int(

            entry["version"]

        )



    asyncio.create_task(

        _flush_collected_link_batch(

            key,

            version,

        )

    )





async def _progress_loop(

    status: Message,

    total: int,

    state: dict,

    done: asyncio.Event,

) -> None:

    """

    Animate the same Telegram status message while replies are generated.



    Example:

        Generating replies >

        12/100



        Generating replies >>

        13/100



        Generating replies >>>

        14/100

    """

    frame = 0

    last_text: str | None = None



    while not done.is_set():

        completed = min(

            total,

            max(

                0,

                int(

                    state.get(

                        "completed",

                        0,

                    )

                ),

            ),

        )



        arrows = ">" * (

            (

                frame

                % 3

            )

            + 1

        )



        text = (

            f"Generating replies {arrows}\n"

            f"{completed}/{total}"

        )



        if text != last_text:

            try:

                await status.edit_text(

                    text

                )

                last_text = text

            except Exception:

                logger.debug(

                    "[BATCH] Progress edit failed",

                    exc_info=True,

                )



        frame += 1



        try:

            await asyncio.wait_for(

                done.wait(),

                timeout=PROGRESS_INTERVAL_SECONDS,

            )

        except asyncio.TimeoutError:

            pass





async def _handle_single_non_link(

    *,

    message: Message,

    status: Message,

    text: str,

    role: str,

    telegram_id: int,

) -> None:

    """

    Preserve single quest-code support while applying the external-mode

    daily limit to creators.

    """

    async with _generation_lock(

        telegram_id

    ):

        remaining = await _external_daily_remaining(

            role=role,

            telegram_id=telegram_id,

        )



        if remaining == 0:

            daily_limit = (

                await repository.get_creator_external_daily_limit()

            )



            await status.edit_text(

                "Daily reply limit reached.\n\n"

                f"You can generate up to {daily_limit} replies per day "

                "while Creator Reply Access is set to Any X Tweet."

            )

            return



        resolved = await resolve_input(

            text,

            role=role,

        )



        generated = await generate_reply(

            telegram_id=telegram_id,

            tweet=resolved.as_dict(),

            role=role,

        )



        await status.edit_text(

            _result_block(

                resolved,

                generated,

            ),

            parse_mode=ParseMode.HTML,

            disable_web_page_preview=True,

        )





def _is_permission_failure(error: str) -> bool:

    return str(error or "").strip().startswith("PERMISSION:")





def _is_permanent_link_failure(error: str) -> bool:

    value = str(error or "").strip().lower()



    return any(

        marker in value

        for marker in (

            "invalid x tweet link",

            "tweet text could not be retrieved",

            "tweet author could not be determined",

            "tweet could not be resolved",

        )

    )





async def _resolve_links_with_retries(

    *,

    links: list[str],

    role: str,

) -> list[ResolvedTweet | str]:

    results: list[

        ResolvedTweet | str | None

    ] = [

        None

        for _ in links

    ]



    pending = list(

        range(

            len(

                links

            )

        )

    )



    for attempt in range(

        1,

        BATCH_RESOLVE_ATTEMPTS + 1,

    ):

        if not pending:

            break



        subset = [

            links[index]

            for index in pending

        ]



        try:

            subset_results = await resolve_tweet_links(

                subset,

                role=role,

            )

        except Exception as exc:

            logger.warning(

                "[BATCH] Resolver attempt %s/%s failed: %s",

                attempt,

                BATCH_RESOLVE_ATTEMPTS,

                exc,

            )



            subset_results = [

                "Tweet lookup temporarily failed. Please retry this link."

                for _ in subset

            ]



        retry_indexes: list[int] = []



        for local_index, original_index in enumerate(

            pending

        ):

            item = (

                subset_results[

                    local_index

                ]

                if local_index

                < len(

                    subset_results

                )

                else (

                    "Tweet lookup temporarily failed. "

                    "Please retry this link."

                )

            )



            if isinstance(

                item,

                ResolvedTweet,

            ):

                results[

                    original_index

                ] = item

                continue



            error = str(

                item

                or ""

            ).strip()



            results[

                original_index

            ] = error



            if (

                "invalid x tweet link"

                in error.lower()

                or _is_permission_failure(

                    error

                )

            ):

                continue



            retry_indexes.append(

                original_index

            )



        pending = retry_indexes



        if (

            pending

            and attempt

            < BATCH_RESOLVE_ATTEMPTS

        ):

            await asyncio.sleep(

                BATCH_RETRY_DELAY_SECONDS

                * attempt

            )



    return [

        (

            item

            if item is not None

            else "Tweet text could not be retrieved."

        )

        for item in results

    ]





async def _generate_batch_with_retries(

    *,

    telegram_id: int,

    valid: list[

        tuple[

            int,

            ResolvedTweet,

        ]

    ],

    role: str,

    on_done=None,

) -> tuple[

    dict[

        int,

        GeneratedReply,

    ],

    dict[

        int,

        str,

    ],

]:

    successes: dict[

        int,

        GeneratedReply,

    ] = {}



    backend_errors: dict[

        int,

        str,

    ] = {}



    pending = list(

        valid

    )



    finalized: set[int] = set()



    async def mark_done(

        original_index: int,

        generated_reply: GeneratedReply | None,

        error: Exception | None,

    ) -> None:

        if original_index in finalized:

            return



        finalized.add(

            original_index

        )



        if on_done is None:

            return



        result = on_done(

            original_index,

            generated_reply,

            error,

        )



        if asyncio.iscoroutine(

            result

        ):

            await result



    for attempt in range(

        1,

        BATCH_GENERATION_ATTEMPTS + 1,

    ):

        if not pending:

            break



        current = list(

            pending

        )



        async def on_attempt_done(

            local_index: int,

            generated_reply: GeneratedReply | None,

            error: Exception | None,

        ) -> None:

            # generate_replies_batch reports each worker as soon as it finishes.

            # Map that local batch index back to the original submitted link.

            if (

                local_index < 0

                or local_index >= len(

                    current

                )

            ):

                return



            original_index = current[

                local_index

            ][0]



            # Count successful replies immediately so Telegram shows a genuinely

            # live 1/100, 2/100, 3/100... counter.

            #

            # A temporary failed attempt is NOT counted here because that item

            # will be retried. If all retries fail, it is counted once below.

            if generated_reply is not None:

                await mark_done(

                    original_index,

                    generated_reply,

                    None,

                )



        try:

            generated = await generate_replies_batch(

                telegram_id=telegram_id,

                items=[

                    resolved.as_dict()

                    for _, resolved in current

                ],

                role=role,

                concurrency=GENERATION_CONCURRENCY,

                on_done=on_attempt_done,

            )

        except Exception as exc:

            generated = [

                exc

                for _ in current

            ]



        next_pending: list[

            tuple[

                int,

                ResolvedTweet,

            ]

        ] = []



        for position, (

            original_index,

            resolved,

        ) in enumerate(

            current

        ):

            result = (

                generated[

                    position

                ]

                if position

                < len(

                    generated

                )

                else RuntimeError(

                    "Reply generation did not complete."

                )

            )



            if isinstance(

                result,

                GeneratedReply,

            ):

                successes[

                    original_index

                ] = result



                backend_errors.pop(

                    original_index,

                    None,

                )



                await mark_done(

                    original_index,

                    result,

                    None,

                )

                continue



            backend_errors[

                original_index

            ] = str(

                result

                or "Reply generation temporarily failed."

            )



            next_pending.append(

                (

                    original_index,

                    resolved,

                )

            )



        pending = next_pending



        if (

            pending

            and attempt

            < BATCH_GENERATION_ATTEMPTS

        ):

            await asyncio.sleep(

                BATCH_RETRY_DELAY_SECONDS

                * attempt

            )



    for original_index, error_text in backend_errors.items():

        await mark_done(

            original_index,

            None,

            RuntimeError(

                error_text

            ),

        )



    return (

        successes,

        backend_errors,

    )





async def _handle_link_batch(

    *,

    message: Message,

    role: str,

    telegram_id: int,

    links: list[str],

) -> None:

    submitted_total = len(

        links

    )



    if submitted_total <= 0:

        return



    async with _generation_lock(

        telegram_id

    ):

        remaining = await _external_daily_remaining(

            role=role,

            telegram_id=telegram_id,

        )



        process_links = list(

            links

        )



        daily_not_processed: list[

            str

        ] = []



        if remaining is not None:

            process_links = links[

                :remaining

            ]



            daily_not_processed = links[

                remaining:

            ]



        if not process_links:

            daily_limit = (

                await repository.get_creator_external_daily_limit()

            )



            await message.bot.send_message(

                chat_id=message.chat.id,

                text=(

                    "Daily reply limit reached.\n\n"

                    f"You can generate up to {daily_limit} replies per day "

                    "while Creator Reply Access is set to Any X Tweet."

                ),

            )



            await _send_retry_links(

                message=message,

                failed_links=[],

                not_processed_links=(

                    daily_not_processed

                ),

            )

            return



        process_total = len(

            process_links

        )



        status = await message.bot.send_message(

            chat_id=message.chat.id,

            text=(

                "Generating replies >\n"

                f"0/{process_total}"

            ),

        )



        state = {

            "completed": 0,

        }



        done = asyncio.Event()



        progress_task = asyncio.create_task(

            _progress_loop(

                status,

                process_total,

                state,

                done,

            )

        )



        try:

            resolved_results = (

                await _resolve_links_with_retries(

                    links=process_links,

                    role=role,

                )

            )



            valid: list[

                tuple[

                    int,

                    ResolvedTweet,

                ]

            ] = []



            permanent_failures: dict[

                int,

                str,

            ] = {}



            backend_not_processed: dict[

                int,

                str,

            ] = {}



            for index, item in enumerate(

                resolved_results

            ):

                if isinstance(

                    item,

                    ResolvedTweet,

                ):

                    valid.append(

                        (

                            index,

                            item,

                        )

                    )

                    continue



                error = str(

                    item

                    or "Tweet could not be resolved."

                )



                if _is_permission_failure(

                    error

                ):

                    backend_not_processed[

                        index

                    ] = error



                elif _is_permanent_link_failure(

                    error

                ):

                    permanent_failures[

                        index

                    ] = error



                else:

                    backend_not_processed[

                        index

                    ] = error



            # Retain structured error details in Railway logs. Never reveal
            # raw provider responses or credentials to ordinary users.
            for error_index, reason in {**permanent_failures, **backend_not_processed}.items():
                logger.warning("[BATCH] resolve-failure tweet=%s category=%s reason=%s",
                               error_index, "failed" if error_index in permanent_failures else "not_processed",
                               reason[:180])

            # Links that cannot proceed past resolution are already finished

            # jobs. Generation progress starts after these are accounted for.

            state[

                "completed"

            ] = (

                len(

                    permanent_failures

                )

                + len(

                    backend_not_processed

                )

            )



            generated_by_index: dict[

                int,

                GeneratedReply,

            ] = {}



            generation_not_processed: dict[

                int,

                str,

            ] = {}



            async def on_generation_done(

                _index: int,

                _reply: GeneratedReply | None,

                _error: Exception | None,

            ) -> None:

                state[

                    "completed"

                ] = min(

                    process_total,

                    int(

                        state.get(

                            "completed",

                            0,

                        )

                    )

                    + 1,

                )



            if valid:

                (

                    generated_by_index,

                    generation_not_processed,

                ) = await _generate_batch_with_retries(

                    telegram_id=telegram_id,

                    valid=valid,

                    role=role,

                    on_done=on_generation_done,

                )



            for error_index, reason in generation_not_processed.items():
                logger.warning("[BATCH] generate-failure item=%s reason=%s", error_index, reason[:180])

            valid_by_index = {

                index: resolved

                for index, resolved in valid

            }



            completed = [

                (

                    index,

                    valid_by_index[

                        index

                    ],

                    generated,

                )

                for index, generated

                in generated_by_index.items()

                if index in valid_by_index

            ]



            completed.sort(

                key=lambda item: item[0]

            )



            blocks = [

                _result_block(

                    resolved,

                    generated_reply,

                    number=display_number,

                )

                for display_number, (

                    _,

                    resolved,

                    generated_reply,

                ) in enumerate(

                    completed,

                    start=1,

                )

            ]



            failed_links = [

                process_links[

                    index

                ]

                for index in sorted(

                    permanent_failures

                )

                if (

                    0

                    <= index

                    < len(

                        process_links

                    )

                )

            ]



            not_processed_indexes = sorted(

                {

                    *backend_not_processed.keys(),

                    *generation_not_processed.keys(),

                }

            )



            runtime_not_processed = [

                process_links[

                    index

                ]

                for index in not_processed_indexes

                if (

                    0

                    <= index

                    < len(

                        process_links

                    )

                )

            ]



            combined_not_processed = list(

                dict.fromkeys(

                    [

                        *runtime_not_processed,

                        *daily_not_processed,

                    ]

                )

            )



            state[

                "completed"

            ] = process_total



            done.set()



            try:

                await progress_task

            except asyncio.CancelledError:

                pass



            success_count = len(

                completed

            )



            failed_count = len(

                failed_links

            )



            not_processed_count = len(

                combined_not_processed

            )



            summary_parts = [

                f"{success_count} replies ready"

            ]



            if failed_count:

                summary_parts.append(

                    f"{failed_count} failed"

                )



            if not_processed_count:

                summary_parts.append(

                    f"{not_processed_count} not processed"

                )



            try:

                await status.edit_text(

                    f"Completed {submitted_total} submitted\n"

                    + ", ".join(

                        summary_parts

                    )

                    + "."

                )

            except Exception:

                logger.debug(

                    "[BATCH] Final progress edit failed",

                    exc_info=True,

                )



            for chunk in _split_result_blocks(

                blocks

            ):

                await message.bot.send_message(

                    chat_id=message.chat.id,

                    text=chunk,

                    parse_mode=ParseMode.HTML,

                    disable_web_page_preview=True,

                )



            await _send_retry_links(

                message=message,

                failed_links=failed_links,

                not_processed_links=(

                    combined_not_processed

                ),

            )



        finally:

            done.set()



            if not progress_task.done():

                progress_task.cancel()



                try:

                    await progress_task

                except asyncio.CancelledError:

                    pass





@router.message(F.text | F.caption)

async def generate_from_text(

    message: Message,

):

    if (

        message.text

        and await _handle_pending_admin_action(

            message

        )

    ):

        return



    telegram_id = message.from_user.id



    role = await role_for(

        telegram_id

    )



    if role is None:

        await message.answer(

            "Your Korvex Reply Bot access is not active."

        )

        return



    # Every real Reply Bot interaction refreshes user analytics activity.

    await _remember_user(

        message.from_user

    )



    text = (

        message.text

        or message.caption

        or ""

    ).strip()



    if not text:

        return



    if text.startswith("/"):

        return



    links = extract_tweet_links(

        text

    )



    # Batch mode: one or more X links anywhere in the same Telegram text.

    # They do not need blank lines or separators.

    if links:

        await _queue_link_batch(

            message=message,

            role=role,

            telegram_id=telegram_id,

            links=links,

        )

        return



    # No X links were found. Keep the existing quest-code flow.

    status = await message.answer(

        "Creating a reply…"

    )



    try:

        await _handle_single_non_link(

            message=message,

            status=status,

            text=text,

            role=role,

            telegram_id=telegram_id,

        )



    except PermissionError as exc:

        await status.edit_text(

            str(exc)

        )



    except ValueError as exc:

        await status.edit_text(

            str(exc)

        )



    except Exception:

        logger.exception(

            "[KORVEX REPLY] Reply generation failed "

            "for Telegram ID %s",

            telegram_id,

        )



        await status.edit_text(

            "Could not generate a safe reply right now. "

            "Please try again."

        )









# Operational buttons are exposed inside the existing super-admin panel.
# Persisted state, not button-local state, determines the selected indicators.
def _system_keyboard(current: str, provider_paused: bool, manual_paused: bool) -> InlineKeyboardMarkup:
    rows = []
    for value, label in (
        ("active", "Active"),
        ("maintenance", "Maintenance"),
        ("stopped", "Stopped"),
    ):
        selected = current == value
        rows.append([InlineKeyboardButton(
            text=f"{'✅' if selected else '▫️'} {label}{' · SELECTED' if selected else ''}",
            callback_data="reply_admin:system" if selected else f"reply_admin:mode:{value}",
        )])

    if provider_paused:
        ai_label = "🔒 AI PROVIDER LOCKED · OFF"
        ai_callback = "reply_admin:system"
    elif manual_paused:
        ai_label = "🔴 AI SWITCH: OFF · Turn ON"
        ai_callback = "reply_admin:ai_toggle"
    else:
        ai_label = "🟢 AI SWITCH: ON · Turn OFF"
        ai_callback = "reply_admin:ai_toggle"
    rows.append([InlineKeyboardButton(text=ai_label, callback_data=ai_callback)])
    if provider_paused:
        rows.append([InlineKeyboardButton(
            text="🔓 Provider Unlock (confirmation)",
            callback_data="reply_admin:ai_resume_confirm",
        )])
    rows.extend([
        [InlineKeyboardButton(text="🔄 Refresh", callback_data="reply_admin:system")],
        [InlineKeyboardButton(text="⬅️ Back to Admin", callback_data="reply_admin:home")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_system_panel(event: CallbackQuery | Message) -> None:
    current = await _system_mode()
    provider_paused = await _system_setting("ai_generation_paused", "false") == "true"
    manual_paused = await _system_setting("ai_manual_paused", "false") == "true"
    effective_on = current == "active" and not provider_paused and not manual_paused
    text = (
        "⚙️ <b>KORVEX · SYSTEM CONTROLS</b>\n\n"
        f"<b>Operating mode:</b> {current.upper()} ✅\n"
        f"<b>AI generation:</b> {'ON' if effective_on else 'OFF / PAUSED'}\n"
        f"<b>Manual AI switch:</b> {'OFF' if manual_paused else 'ON'}\n"
        f"<b>Provider lock:</b> {'LOCKED' if provider_paused else 'CLEAR'}\n\n"
        "Only <b>one operating mode</b> can be selected. "
        "The AI switch is independent: ON does not override Maintenance, STOP, or a provider lock.\n\n"
        "<i>STOP blocks application operations. A physical Railway stop "
        "requires the independent controller.</i>"
    )
    markup = _system_keyboard(current, provider_paused, manual_paused)
    if isinstance(event, CallbackQuery):
        from aiogram.exceptions import TelegramBadRequest
        try:
            await event.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        await event.answer()
    else:
        await event.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "reply_admin:system")
async def system_panel_callback(event: CallbackQuery):
    if event.from_user.id not in get_settings().super_admin_ids:
        await event.answer("Super Admin access required.", show_alert=True)
        return
    await _show_system_panel(event)


@router.callback_query(F.data.startswith("reply_admin:mode:"))
async def system_mode_callback(event: CallbackQuery):
    if event.from_user.id not in get_settings().super_admin_ids:
        await event.answer("Super Admin access required.", show_alert=True)
        return
    requested = event.data.rsplit(":", 1)[-1]
    if requested not in {"active", "maintenance", "stopped"}:
        await event.answer("Unknown mode", show_alert=True)
        return
    if requested == "stopped":
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        await event.message.edit_text(
            "Stop all bot operations? You will need the independent controller "
            "to restart the main Railway service if its deployment is stopped.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔴 Confirm STOP", callback_data="reply_admin:confirm_stop")],
                [InlineKeyboardButton(text="Cancel", callback_data="reply_admin:system")],
            ]),
        )
        await event.answer()
        return
    await _set_system_setting("system_mode", requested)
    await _show_system_panel(event)


@router.callback_query(F.data == "reply_admin:confirm_stop")
async def confirm_system_stop(event: CallbackQuery):
    if event.from_user.id not in get_settings().super_admin_ids:
        await event.answer("Super Admin access required.", show_alert=True)
        return
    await _set_system_setting("system_mode", "stopped")
    await _show_system_panel(event)
    import os
    if all(os.getenv(k) for k in (
        "RAILWAY_CONTROL_TOKEN", "RAILWAY_MAIN_SERVICE_ID", "RAILWAY_MAIN_ENVIRONMENT_ID"
    )):
        try:
            from .railway_control import stop_main
            await stop_main()
        except Exception:
            logger.exception("Railway stop failed; application STOP remains enforced")


@router.callback_query(F.data == "reply_admin:ai_toggle")
async def ai_toggle_callback(event: CallbackQuery):
    if event.from_user.id not in get_settings().super_admin_ids:
        await event.answer("Super Admin access required.", show_alert=True)
        return
    if await _system_setting("ai_generation_paused", "false") == "true":
        await event.answer("Provider locked. Resolve its error before enabling AI.", show_alert=True)
        return
    manual_paused = await _system_setting("ai_manual_paused", "false") == "true"
    await _set_system_setting("ai_manual_paused", "false" if manual_paused else "true")
    await _show_system_panel(event)


@router.callback_query(F.data == "reply_admin:ai_resume_confirm")
async def ai_resume_confirm(event: CallbackQuery):
    if event.from_user.id not in get_settings().super_admin_ids:
        await event.answer("Super Admin access required.", show_alert=True)
        return
    await event.message.edit_text(
        "Confirm that the AI provider has available credit and is operational. "
        "Unlocking permits new paid requests; it does not verify the provider balance.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔓 Confirm Provider Unlock", callback_data="reply_admin:ai_resume")],
            [InlineKeyboardButton(text="Cancel", callback_data="reply_admin:system")],
        ]),
    )
    await event.answer()


@router.callback_query(F.data == "reply_admin:ai_resume")
async def ai_resume_callback(event: CallbackQuery):
    if event.from_user.id not in get_settings().super_admin_ids:
        await event.answer("Super Admin access required.", show_alert=True)
        return
    await _set_system_setting("ai_generation_paused", "false")
    await _show_system_panel(event)

from aiogram import BaseMiddleware
from .operations import mode as _system_mode, set_setting as _set_system_setting, setting as _system_setting
from .operations import PUBLIC_STOPPED, PUBLIC_MAINTENANCE, PUBLIC_PAUSED

class OperationsMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        from aiogram.types import Message, CallbackQuery
        user = getattr(event, "from_user", None)
        user_id = user.id if user else None
        settings = get_settings()
        super_admin = user_id in settings.super_admin_ids
        if isinstance(event, Message) and super_admin:
            cmd = (event.text or "").strip().split(maxsplit=1)[0].split("@",1)[0].lower()
            if cmd in ("/system", "/maintenance", "/stop", "/turn_on", "/ai_resume"):
                current = await _system_mode()
                paused = await _system_setting("ai_generation_paused", "false")
                if cmd == "/system":
                    await _show_system_panel(event)
                elif cmd == "/maintenance":
                    await _set_system_setting("system_mode", "maintenance")
                    await event.answer("Maintenance enabled. User operations are paused.")
                elif cmd == "/stop":
                    await _set_system_setting("system_mode", "stopped")
                    await event.answer("Operations stopped. Use the independent control bot to restart after Railway shutdown.")
                    import os
                    if all(os.getenv(k) for k in ("RAILWAY_CONTROL_TOKEN", "RAILWAY_MAIN_SERVICE_ID", "RAILWAY_MAIN_ENVIRONMENT_ID")):
                        try:
                            from .railway_control import stop_main
                            await stop_main()
                        except Exception:
                            logger.exception("Railway stop failed; application STOP remains enforced")
                elif cmd == "/turn_on":
                    await _set_system_setting("system_mode", "active")
                    await event.answer("System ACTIVE. AI pause, if set, is still enforced.")
                else:
                    await _set_system_setting("ai_generation_paused", "false")
                    await event.answer("AI generation unlocked. Confirm the provider is funded and healthy before allowing requests.")
                return None
        if isinstance(event, CallbackQuery) and super_admin and (event.data or "").startswith("reply_admin:"):
            return await handler(event, data)
        current = await _system_mode()
        if current != "active":
            notice = PUBLIC_MAINTENANCE if current == "maintenance" else PUBLIC_STOPPED
            if isinstance(event, CallbackQuery):
                await event.answer(notice, show_alert=True)
            elif isinstance(event, Message):
                await event.answer(notice)
            return None
        if (await _system_setting("ai_generation_paused", "false") == "true" or await _system_setting("ai_manual_paused", "false") == "true") and not super_admin:
            if isinstance(event, CallbackQuery):
                await event.answer(PUBLIC_PAUSED, show_alert=True)
            elif isinstance(event, Message):
                await event.answer(PUBLIC_PAUSED)
            return None
        return await handler(event, data)

def build_dispatcher() -> Dispatcher:

    dispatcher = Dispatcher()
    dispatcher.message.outer_middleware(OperationsMiddleware())
    dispatcher.callback_query.outer_middleware(OperationsMiddleware())

    dispatcher.include_router(

        router

    )



    return dispatcher