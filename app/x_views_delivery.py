from __future__ import annotations

import asyncio
import html
import logging
import random
from datetime import datetime, timedelta, timezone

from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from . import repository
from .owlet import OwletError, owlet_client
from .rss import RssError, rss_client

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 300
IDLE_POLL_INTERVAL_SECONDS = 300
BATCH_INTERVAL = timedelta(minutes=90)
FINISH_BUFFER = timedelta(minutes=45)
MIN_BATCH_INTERVAL = timedelta(minutes=15)
MAX_BATCHES_PER_ORDER = 480


def _slow_drip_batch_interval_seconds(duration_seconds: int, batch_count: int) -> int:
    """Spread planned batches across the usable delivery window."""
    duration_seconds = max(7200, int(duration_seconds))
    batch_count = max(1, int(batch_count))
    finish_window = max(0, duration_seconds - int(FINISH_BUFFER.total_seconds()))
    if batch_count <= 1:
        return int(BATCH_INTERVAL.total_seconds())
    interval = finish_window // (batch_count - 1)
    return int(min(
        BATCH_INTERVAL.total_seconds(),
        max(MIN_BATCH_INTERVAL.total_seconds(), interval),
    ))


def _slow_drip_batch_plan(total_views: int, duration_seconds: int) -> list[int]:
    """Create multiple reasonably-sized batches, even for short Slow Drip orders."""
    total_views = max(100, int(total_views))
    duration_seconds = max(7200, int(duration_seconds))
    finish_window = max(0, duration_seconds - int(FINISH_BUFFER.total_seconds()))
    max_batches_by_time = max(1, int(finish_window // MIN_BATCH_INTERVAL.total_seconds()) + 1)
    desired_batches = max(1, (total_views + 249) // 250)
    batch_count = min(
        max_batches_by_time,
        MAX_BATCHES_PER_ORDER,
        desired_batches,
        max(1, total_views // 100),
    )
    if batch_count <= 1:
        return [total_views]
    average = total_views / batch_count
    remaining = total_views
    plan: list[int] = []
    for index in range(batch_count - 1):
        slots_left = batch_count - index - 1
        low = max(100, int(average * 0.75))
        high = min(remaining - slots_left * 100, max(100, int(average * 1.25)))
        amount = random.randint(low, high) if high >= low else max(100, remaining // (slots_left + 1))
        plan.append(amount)
        remaining -= amount
    plan.append(remaining)
    return plan


def _normalize_provider_status(payload: dict) -> str:
    raw = str(payload.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "complete": "completed", "success": "completed", "successful": "completed",
        "finished": "completed", "inprogress": "in_progress", "in_process": "processing",
        "awaiting": "pending", "canceled": "cancelled",
    }
    return aliases.get(raw, raw)


def _provider_remaining(payload: dict) -> int | None:
    remains = payload.get("remains", payload.get("remaining", payload.get("remaining_views")))
    try:
        return max(0, int(float(remains))) if remains is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_batch_complete(status: str, payload: dict) -> bool:
    # A provider may mark a batch completed after a partial delivery.
    # Treat that provider job as terminal, then re-queue its undelivered views.
    if status in {"completed", "complete", "success", "finished", "partial"}:
        return True
    remains = _provider_remaining(payload)
    return remains is not None and remains <= 0 and status not in {"failed", "rejected", "cancelled"}


def _completion_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
        InlineKeyboardButton(style="success", text="My Orders", callback_data="xviews:orders"),
    ]])


async def _edit_original_order_status(
    bot, order: dict, *, status: str = "Completed", refund_note: str | None = None,
) -> None:
    chat_id = int(order.get("order_chat_id") or order.get("telegram_id") or 0)
    message_id = int(order.get("order_message_id") or 0)
    order_id = str(order.get("id") or "")
    if not chat_id or not message_id or not order_id:
        return
    quantity = int(order.get("quantity") or 0)
    credits = int(order.get("credits") or 0)
    body = (
        f"<code>Your X Views order has been {html.escape(status)}.</code>\n\n"
        f"<code>Order ID: {html.escape(order_id[:8].upper())}</code>\n"
        f"<code>Quantity: {quantity:,} views</code>\n"
        f"<code>Cost: {credits:,} credits</code>\n"
        f"<code>Status: {html.escape(status)}</code>"
    )
    if refund_note:
        body += f"\n\n{html.escape(refund_note)}"
    await bot.edit_message_text(
        body, chat_id=chat_id, message_id=message_id,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
            InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
        ]]),
    )


async def _notify_completed(bot, order: dict, delivery: str) -> None:
    order_id = str(order.get("id") or "")
    telegram_id = int(order.get("telegram_id") or 0)
    if not order_id or not telegram_id:
        return
    post_url = str(order.get("post_url") or "").strip()
    linked_views = (
        f'<a href="{html.escape(post_url, quote=True)}">𝕏 Views</a>'
        if post_url else "𝕏 Views"
    )
    if delivery == "quick":
        quantity = int(order.get("quantity") or 0)
        credits = int(order.get("credits") or 0)
        body = (
            "<code>Quick Drip Order Completed.</code>\n\n"
            f"Your {linked_views} order has been successfully completed.\n\n"
            f"<code>Views: {quantity:,}</code>\n"
            f"<code>Credits used: 💳 {credits:,}</code>\n\n"
            "<code>Enjoy your boosted reach!</code>"
        )
    else:
        quantity = int(order.get("quantity") or 0)
        credits = int(order.get("credits") or 0)
        body = (
            "<code>Slow Drip Order Completed.</code>\n\n"
            f"Your {linked_views} order has been successfully completed.\n\n"
            f"<code>Views: {quantity:,}</code>\n"
            f"<code>Credits used: 💳 {credits:,}</code>\n\n"
            "<code>Enjoy your boosted reach!</code>"
        )
    try:
        try:
            await _edit_original_order_status(bot, order)
        except Exception:
            logger.warning(
                "[X_VIEWS] Could not edit original order message for %s; separate completion alert will still be sent",
                order_id[:8], exc_info=True,
            )
        # This remains a separate completion alert; editing the original order
        # status must never replace or suppress this notification.
        await bot.send_message(
            telegram_id, body, parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=_completion_keyboard(),
        )
        await repository.mark_x_views_completion_notified(order_id)
    except Exception:
        logger.warning("[X_VIEWS] Completion alert failed for order %s", order_id[:8], exc_info=True)


async def _fetch_status(provider: str, provider_order_id: str) -> dict | None:
    try:
        result = (
            await rss_client.order_status(provider_order_id)
            if provider == "rss"
            else await owlet_client.order_status(provider_order_id)
        )
        return result if isinstance(result, dict) else None
    except (RssError, OwletError):
        logger.info("[X_VIEWS] Provider status check failed for order %s", provider_order_id, exc_info=True)
        return None


async def _submit_batch(post_url: str, quantity: int, preferred_provider: str) -> tuple[str, str, dict] | None:
    providers = [preferred_provider, "owlet" if preferred_provider == "rss" else "rss"]
    for provider in providers:
        try:
            result = (
                await rss_client.add_order(6451, post_url, int(quantity))
                if provider == "rss"
                else await owlet_client.add_order(22178, post_url, int(quantity))
            )
            payload = result if isinstance(result, dict) else {"response": str(result)[:500]}
            order_id = str(payload.get("order") or payload.get("order_id") or "").strip()
            if order_id:
                return provider, order_id, payload
            logger.warning("[X_VIEWS] Provider accepted batch without returning order ID: %s", provider)
            return None
        except (RssError, OwletError) as exc:
            if bool(getattr(exc, "uncertain", False)):
                logger.error("[X_VIEWS] Uncertain provider submission; refusing fallback to prevent duplicate batch")
                return None
            logger.info("[X_VIEWS] Provider rejected batch on %s; trying alternate", provider, exc_info=True)
    return None


async def _submit_rss_batch(post_url: str, quantity: int) -> tuple[str, str, dict] | None:
    """Submit a replacement through RSS only; never fall back to Owlet."""
    try:
        result = await rss_client.add_order(6451, post_url, int(quantity))
    except RssError:
        logger.exception("[X_VIEWS] RSS-only replacement submission failed")
        raise
    payload = result if isinstance(result, dict) else {"response": str(result)[:500]}
    order_id = str(payload.get("order") or payload.get("order_id") or "").strip()
    if not order_id:
        logger.warning("[X_VIEWS] RSS accepted replacement without returning an order ID")
        return None
    return "rss", order_id, payload


def _is_legacy_slow_replacement(order: dict) -> bool:
    state = order.get("delivery_state") or {}
    if isinstance(state, str):
        import json
        try:
            state = json.loads(state)
        except Exception:
            state = {}
    return isinstance(state, dict) and bool(state.get("replacement_of_legacy_order"))


def _is_pending_legacy_replacement(order: dict) -> bool:
    state = order.get("delivery_state") or {}
    if isinstance(state, str):
        import json
        try:
            state = json.loads(state)
        except Exception:
            state = {}
    return isinstance(state, dict) and bool(state.get("replacement_pending_manual_review"))


async def _notify_failed_order(bot, order: dict, *, reason: str) -> None:
    """Refund a terminally failed or cancelled X Views order and notify its owner."""
    order_id = str(order.get("id") or "")
    telegram_id = int(order.get("telegram_id") or 0)
    if not order_id or not telegram_id:
        return
    try:
        refunded = await repository.refund_x_views_order(order_id, reason=reason)
    except Exception:
        logger.exception("[X_VIEWS] Refund failed for terminal order %s", order_id[:8])
        return

    quantity = int(order.get("quantity") or 0)
    credits = int(order.get("credits") or 0)
    reason_lower = str(reason or "").lower()
    provider_response = order.get("provider_response") or {}
    if isinstance(provider_response, str):
        import json
        try:
            provider_response = json.loads(provider_response)
        except (TypeError, ValueError):
            provider_response = {}
    provider_status = str(provider_response.get("status") or "").strip().lower().replace(" ", "_")
    is_cancelled = (
        "cancelled" in reason_lower or "canceled" in reason_lower
        or provider_status in {"cancelled", "canceled"}
    )
    display_status = "Canceled" if is_cancelled else "Failed"
    refund_note = (
        f"{credits:,} credits were refunded to your balance."
        if refunded else "Your refund is being reviewed. Please contact support."
    )
    try:
        await _edit_original_order_status(
            bot, order, status=display_status, refund_note=refund_note,
        )
    except Exception:
        logger.warning(
            "[X_VIEWS] Could not edit original order message for %s",
            order_id[:8], exc_info=True,
        )
    if refunded:
        body = (
            f"<code>X Views order {display_status.lower()}.</code>\n\n"
            f"<code>Quantity: {quantity:,} views</code>\n"
            f"<code>Cost: {credits:,} credits</code>\n\n"
            f"<code>{credits:,} credits refunded to your balance.</code>"
        )
    else:
        logger.warning("[X_VIEWS] Terminal order %s was not refunded; notifying customer for review", order_id[:8])
        body = (
            f"<code>X Views order {display_status.lower()}.</code>\n\n"
            f"<code>Quantity: {quantity:,} views</code>\n"
            f"<code>Cost: {credits:,} credits</code>\n\n"
            "Your refund is being reviewed. Please contact support."
        )
    try:
        await bot.send_message(
            telegram_id, body, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
            ]]),
        )
    except Exception:
        logger.exception("[X_VIEWS] Refund alert could not be sent for order %s", order_id[:8])


async def _process_quick_order(bot, order: dict) -> None:
    provider = str(order.get("provider") or "").lower()
    provider_order_id = str(order.get("provider_order_id") or "").strip()
    if provider not in {"rss", "owlet"} or not provider_order_id:
        return
    fresh = await _fetch_status(provider, provider_order_id)
    if not fresh:
        return
    order["provider_response"] = fresh
    status = _normalize_provider_status(fresh)
    if status not in {"completed", "partial", "processing", "pending", "cancelled", "failed", "rejected", "in_progress"}:
        return
    if status == "completed" and _is_legacy_slow_replacement(order):
        # Run through the Quick Drip provider-status path while preserving the
        # original Slow Drip identity and completion messaging for the customer.
        quantity = int(order.get("quantity") or 0)
        state = order.get("delivery_state") or {}
        if isinstance(state, str):
            import json
            try:
                state = json.loads(state)
            except Exception:
                state = {}
        if not isinstance(state, dict):
            state = {}
        state.update({
            "total_views": quantity,
            "completed_views": quantity,
            "remaining_views": 0,
            "replacement_of_legacy_order": True,
        })
        await repository.update_x_views_delivery_state(
            str(order["id"]), delivery_state=state, status="completed",
            provider_response=fresh, clear_next_batch_at=True,
        )
    else:
        await repository.update_x_views_order(
            str(order["id"]), status=status, provider_response=fresh,
        )
    if status in {"failed", "rejected", "cancelled"}:
        await _notify_failed_order(
            bot, order, reason=f"Provider reported terminal status: {status}"
        )
        return
    if status == "completed" and not order.get("completion_notified_at"):
        await _notify_completed(
            bot, order, "slow" if _is_legacy_slow_replacement(order) else "quick"
        )


async def _process_slow_order(bot, order: dict) -> None:
    order_id = str(order.get("id") or "")
    # A Super Admin may safely cancel a legacy Slow Drip order only while
    # it has no provider order ID. Route it through the existing refund and
    # cancellation alert so reserved credits are restored exactly once.
    if (
        str(order.get("status") or "").strip().lower() in {"cancelled", "canceled"}
        and not str(order.get("provider_order_id") or "").strip()
    ):
        await _notify_failed_order(
            bot, order, reason="Manually cancelled: no live provider order was found."
        )
        return
    state = order.get("delivery_state") or {}
    if isinstance(state, str):
        import json
        try:
            state = json.loads(state)
        except Exception:
            state = {}
    if not isinstance(state, dict):
        state = {}

    batches = list(state.get("batches") or [])
    if not batches:
        # The provider may have accepted the first batch immediately before a
        # process restart. Rebuild its schedule from metadata persisted before
        # submission; never place another provider order during this recovery.
        provider_order_id = str(order.get("provider_order_id") or "").strip()
        provider = str(order.get("provider") or "").lower()
        saved_plan = state.get("batch_plan") or []
        initial_quantity = int(
            state.get("initial_batch_quantity")
            or (saved_plan[0] if isinstance(saved_plan, list) and saved_plan else 0)
            or 0
        )
        if provider_order_id and provider in {"rss", "owlet"} and initial_quantity > 0:
            submitted_at = order.get("delivery_started_at") or datetime.now(timezone.utc)
            if getattr(submitted_at, "tzinfo", None) is None:
                submitted_at = submitted_at.replace(tzinfo=timezone.utc)
            total_views = int(state.get("total_views") or order.get("quantity") or 0)
            if initial_quantity > total_views:
                logger.error("[X_VIEWS] Invalid recovery quantity for order %s; refusing schedule reconstruction", order_id[:8])
                return
            batches = [{
                "number": 1,
                "quantity": initial_quantity,
                "provider": provider,
                "provider_order_id": provider_order_id,
                "status": "processing",
                "submitted_at": submitted_at.isoformat(),
                "recovered_schedule": True,
            }]
            state["total_views"] = total_views
            state["completed_views"] = max(0, int(state.get("completed_views") or 0))
            state["remaining_views"] = max(
                0, total_views - int(state["completed_views"]) - initial_quantity
            )
            state["batches"] = batches
            state["remaining_batch_plan"] = [
                int(value) for value in (state.get("remaining_batch_plan") or []) if int(value) > 0
            ]
            state["next_batch_number"] = max(2, int(state.get("next_batch_number") or 2))
            interval_seconds = int(state.get("batch_interval_seconds") or _slow_drip_batch_interval_seconds(
                int(order.get("delivery_duration_seconds") or 7200),
                len(saved_plan) if isinstance(saved_plan, list) and saved_plan else 1,
            ))
            next_at = order.get("delivery_next_batch_at") or (submitted_at + timedelta(seconds=interval_seconds))
            await repository.update_x_views_delivery_state(
                order_id, delivery_state=state, status="processing",
                next_batch_at=next_at,
            )
            logger.warning("[X_VIEWS] Rebuilt missing first-batch schedule for order %s from persisted provider ID", order_id[:8])
        else:
            # Legacy orders created before pre-submission batch metadata existed
            # cannot be safely re-submitted or assigned a guessed batch size.
            await repository.update_x_views_delivery_state(
                order_id, delivery_state=state, status="checking",
                next_batch_at=datetime.now(timezone.utc) + timedelta(minutes=15),
            )
            logger.error(
                "[X_VIEWS] Slow Drip order %s needs manual batch reconciliation; missing safe recovery metadata",
                order_id[:8],
            )
            return

    current = batches[-1]
    provider = str(current.get("provider") or order.get("provider") or "rss").lower()
    provider_order_id = str(current.get("provider_order_id") or order.get("provider_order_id") or "").strip()
    if not provider_order_id:
        return

    fresh = await _fetch_status(provider, provider_order_id)
    if not fresh and str(current.get("status") or "").lower() != "completed":
        return
    if fresh:
        order["provider_response"] = fresh
        status = _normalize_provider_status(fresh)
        current["last_response"] = fresh
        current["status"] = status
        current["last_checked_at"] = datetime.now(timezone.utc).isoformat()
        if status in {"failed", "rejected", "cancelled"}:
            await repository.update_x_views_delivery_state(
                order_id, delivery_state=state, status="failed",
                provider_response=fresh, clear_next_batch_at=True,
            )
            await _notify_failed_order(
                bot, order, reason=f"Slow Drip provider batch reported terminal status: {status}"
            )
            return
        if not _is_batch_complete(status, fresh):
            await repository.update_x_views_delivery_state(
                order_id, delivery_state=state, status=status,
                provider_response=fresh,
            )
            return
        if current.get("completed_at") is None:
            batch_quantity = max(0, int(current.get("quantity") or 0))
            provider_remaining = _provider_remaining(fresh)
            # A provider's "completed" label alone is not proof that all
            # requested views were delivered. Without an explicit remaining
            # count, keep the overall order processing and retry the status
            # check rather than incorrectly completing or resubmitting views.
            if provider_remaining is None:
                current["status"] = "awaiting_delivery_confirmation"
                await repository.update_x_views_delivery_state(
                    order_id, delivery_state=state, status="processing",
                    provider_response=fresh,
                )
                logger.warning(
                    "[X_VIEWS] Slow Drip batch %s completed without a remaining count; awaiting provider confirmation",
                    str(provider_order_id)[:24],
                )
                return
            batch_remaining = min(batch_quantity, provider_remaining)
            batch_delivered = max(0, batch_quantity - batch_remaining)
            current["completed_at"] = datetime.now(timezone.utc).isoformat()
            current["delivered_quantity"] = batch_delivered
            current["undelivered_quantity"] = batch_remaining
            current["status"] = "partial" if batch_remaining else "completed"
            state["completed_views"] = int(state.get("completed_views") or 0) + batch_delivered
            total_views = int(state.get("total_views") or order.get("quantity") or 0)
            state["remaining_views"] = max(0, total_views - int(state["completed_views"]))
            state["batches"] = batches
            if batch_remaining:
                remaining_plan = [int(x) for x in (state.get("remaining_batch_plan") or []) if int(x) > 0]
                remaining_plan.insert(0, batch_remaining)
                state["remaining_batch_plan"] = remaining_plan

    remaining_plan = [int(x) for x in (state.get("remaining_batch_plan") or []) if int(x) > 0]
    remaining_views = max(0, int(state.get("remaining_views") or 0))
    if remaining_views <= 0:
        state["remaining_views"] = 0
        state["completed_views"] = int(state.get("total_views") or order.get("quantity") or 0)
        await repository.update_x_views_delivery_state(
            order_id, delivery_state=state, status="completed",
            provider_response=fresh,
            clear_next_batch_at=True,
        )
        if not order.get("completion_notified_at"):
            await _notify_completed(bot, order, "slow")
        return

    # Never finish just because the original batch plan ran out. If a plan
    # was exhausted while views remain, schedule the outstanding quantity.
    if not remaining_plan:
        remaining_plan = [remaining_views]
        state["remaining_batch_plan"] = remaining_plan

    next_batch_at = order.get("delivery_next_batch_at")
    now = datetime.now(timezone.utc)
    if next_batch_at and getattr(next_batch_at, "tzinfo", None) is None:
        next_batch_at = next_batch_at.replace(tzinfo=timezone.utc)
    if next_batch_at and now < next_batch_at:
        await repository.update_x_views_delivery_state(
            order_id, delivery_state=state, status="processing",
            provider_response=fresh,
            next_batch_at=next_batch_at,
        )
        return

    finish_by = order.get("delivery_finish_by") or order.get("delivery_deadline_at")
    if finish_by and getattr(finish_by, "tzinfo", None) is None:
        finish_by = finish_by.replace(tzinfo=timezone.utc)
    # Submit exactly one planned segment at a time. Merging segments when a
    # provider batch finishes quickly defeats the customer's selected duration.
    batch_quantity = remaining_plan[0]
    state["remaining_batch_plan"] = remaining_plan[1:]

    submitted = await _submit_batch(str(order.get("post_url") or ""), batch_quantity, provider)
    if not submitted:
        # Leave the order reserved and retry on the next 15-minute status cycle.
        state["remaining_batch_plan"] = remaining_plan
        await repository.update_x_views_delivery_state(
            order_id, delivery_state=state, status="checking",
            next_batch_at=now + timedelta(minutes=15),
        )
        return

    next_provider, next_provider_order_id, response = submitted
    batch_number = len(batches) + 1
    batches.append({
        "number": batch_number, "quantity": batch_quantity,
        "provider": next_provider, "provider_order_id": next_provider_order_id,
        "status": "processing", "submitted_at": now.isoformat(),
    })
    state["batches"] = batches
    state["remaining_views"] = max(0, remaining_views)
    state["last_submitted_at"] = now.isoformat()
    interval_seconds = int(state.get("batch_interval_seconds") or _slow_drip_batch_interval_seconds(
        int(order.get("delivery_duration_seconds") or 7200),
        len(state.get("batch_plan") or batches),
    ))
    next_due = min(now + timedelta(seconds=interval_seconds), finish_by) if finish_by else now + timedelta(seconds=interval_seconds)
    if next_due < now:
        next_due = now
    await repository.update_x_views_delivery_state(
        order_id, delivery_state=state, status="processing",
        provider=next_provider, provider_order_id=next_provider_order_id,
        provider_response=response, next_batch_at=next_due,
    )


async def recover_stuck_owlet_quick_orders(bot, *, shard_count: int = 1, shard_index: int = 0) -> dict:
    """Resubmit Owlet-uncertain Quick Drip orders to RSS and alert Super Admins."""
    from .config import get_settings

    orders = await repository.list_owlet_quick_orders_for_rss_recovery(limit=300, shard_count=shard_count, shard_index=shard_index)
    recovered = 0
    for order in orders:
        order_id = str(order.get("id") or "")
        try:
            result = await rss_client.add_order(
                6451, str(order.get("post_url") or ""), int(order.get("quantity") or 0)
            )
            payload = result if isinstance(result, dict) else {"response": str(result)[:500]}
            rss_order_id = str(payload.get("order") or payload.get("order_id") or "").strip()
            if not rss_order_id:
                logger.error("[X_VIEWS] RSS recovery returned no provider order ID for order %s; leaving reserved", order_id[:8])
                await repository.update_x_views_order(
                    order_id, status="checking", provider="rss",
                    provider_response={
                        "recovery": "owlet_unavailable_resubmission",
                        "rss_response": payload,
                        "error": "RSS did not return a provider order ID",
                    },
                )
                continue
            await repository.update_x_views_order(
                order_id, status="processing", provider="rss",
                provider_order_id=rss_order_id,
                provider_response={
                    "recovered_from_provider": "owlet",
                    "recovery_reason": "Owlet API unavailable",
                    "rss_response": payload,
                    "previous_provider_order_id": order.get("provider_order_id"),
                },
            )
            recovered += 1
            logger.info("[X_VIEWS] Recovered stuck Quick Drip order %s through RSS", order_id[:8])
        except RssError as exc:
            logger.error("[X_VIEWS] RSS recovery failed for order %s; credits remain reserved: %s", order_id[:8], exc)
            await repository.update_x_views_order(
                order_id, status="checking", provider="rss",
                provider_response={
                    "recovery": "owlet_unavailable_resubmission",
                    "rss_error": str(exc)[:300],
                    "uncertain": bool(exc.uncertain),
                },
            )
        except Exception:
            logger.exception("[X_VIEWS] RSS recovery crashed for order %s; leaving credits reserved", order_id[:8])

    affected = len(orders)
    failed_pending = max(0, affected - recovered)
    if affected:
        notice = (
            "<b>Quick Drip Owlet Recovery Report</b>\n\n"
            f"Affected stuck orders: <b>{affected}</b>\n"
            f"Successfully recovered through RSS: <b>{recovered}</b>\n"
            f"Failed / still pending: <b>{failed_pending}</b>\n\n"
            "Orders were targeted because Owlet's API is unavailable.\n"
            "Customer-facing order screens and completion notifications remain unchanged."
        )
        for admin_id in sorted(get_settings().super_admin_ids):
            try:
                await bot.send_message(int(admin_id), notice, parse_mode=ParseMode.HTML)
            except Exception:
                logger.warning("[X_VIEWS] Could not notify Super Admin %s about RSS order recovery", admin_id, exc_info=True)
    return {"affected": affected, "recovered": recovered, "failed_pending": failed_pending}


async def x_views_delivery_worker(bot, *, shard_count: int = 1, shard_index: int = 0) -> None:
    """Refresh one deterministic X Views order shard every five minutes."""
    recovery_checked = False
    while True:
        try:
            if not recovery_checked:
                recovery = await recover_stuck_owlet_quick_orders(bot, shard_count=shard_count, shard_index=shard_index)
                logger.info("[X_VIEWS] Owlet-to-RSS stuck Quick Drip recovery complete: affected=%s recovered=%s failed_pending=%s", recovery["affected"], recovery["recovered"], recovery["failed_pending"])
                recovery_checked = True
            orders = await repository.list_x_views_orders_needing_sync(limit=300, shard_count=shard_count, shard_index=shard_index)
            has_work = bool(orders)
            for order in orders:
                try:
                    if (
                        str(order.get("delivery_type") or "quick").lower() == "slow"
                        and not _is_legacy_slow_replacement(order)
                    ):
                        continue
                    await _process_quick_order(bot, order)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("[X_VIEWS] Quick Drip sync failed for order %s", str(order.get("id"))[:8])

            slow_orders = await repository.list_active_slow_x_views_orders(limit=300, shard_count=shard_count, shard_index=shard_index)
            has_work = has_work or bool(slow_orders)
            for order in slow_orders:
                try:
                    if _is_pending_legacy_replacement(order):
                        continue
                    await _process_slow_order(bot, order)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("[X_VIEWS] Slow Drip scheduler failed for order %s", str(order.get("id"))[:8])

            pending_completion = await repository.list_x_views_orders_pending_completion(limit=300, shard_count=shard_count, shard_index=shard_index)
            has_work = has_work or bool(pending_completion)
            for order in pending_completion:
                try:
                    await _notify_completed(
                        bot, order,
                        "slow" if (
                            str(order.get("delivery_type") or "quick").lower() == "slow"
                            or _is_legacy_slow_replacement(order)
                        ) else "quick",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("[X_VIEWS] Completion alert retry failed for order %s", str(order.get("id"))[:8])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[X_VIEWS] Delivery worker cycle failed")
            has_work = True
        await asyncio.sleep(POLL_INTERVAL_SECONDS if has_work else IDLE_POLL_INTERVAL_SECONDS)
