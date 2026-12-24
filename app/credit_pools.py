from __future__ import annotations

PURCHASED_CREDIT_SOURCES = frozenset({
    "admin_purchase", "x_views_refund", "x_bookmarks_refund",
    "x_repost_refund", "x_likes_refund",
})


def is_purchased_credit_source(reference: str, source: str) -> bool:
    """Return whether a wallet credit must increase the P•C pool."""
    return str(reference or "").startswith(("payment:", "gift-claim:", "gift-reverse:")) or str(source or "").strip().lower() in PURCHASED_CREDIT_SOURCES



def calculate_purchase_bonus(purchased_credits: int, percent: int = 50) -> int:
    """Return whole reply-only bonus credits, rounding down."""
    return max(0, int(purchased_credits)) * max(0, int(percent)) // 100


def allocate_reply_spend(
    amount: int,
    daily_remaining: int,
    wallet_balance: int,
    paid_balance: int,
    giftable_balance: int,
) -> dict[str, int] | None:
    """Allocate a reply debit in order: daily allowance, G•C, then P•C.

    giftable_balance is a subset of P•C. When P•C must be spent, locked
    (non-giftable) P•C is consumed before transferable P•C.
    """
    amount = int(amount)
    if amount <= 0:
        raise ValueError("Reply credit cost must be positive.")

    wallet = max(0, int(wallet_balance))
    paid = min(wallet, max(0, int(paid_balance)))
    daily = min(max(0, int(daily_remaining)), amount)
    persistent_needed = amount - daily
    if persistent_needed > wallet:
        return None

    bonus = max(0, wallet - paid)
    bonus_used = min(bonus, persistent_needed)
    paid_used = persistent_needed - bonus_used
    if paid_used > paid:
        return None

    giftable = min(paid, max(0, int(giftable_balance)))
    non_giftable_paid = max(0, paid - giftable)
    giftable_used = max(0, paid_used - non_giftable_paid)

    return {
        "daily_credits_used": daily,
        "bonus_credits_used": bonus_used,
        "purchased_credits_used": paid_used,
        "giftable_credits_used": giftable_used,
        "wallet_credits_used": persistent_needed,
    }
