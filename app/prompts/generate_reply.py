from __future__ import annotations

import json

from .system import SYSTEM_RULES


def _compact_json(value: dict) -> str:
    """
    Render style/policy data predictably for the model.

    Stable formatting also helps provider-side prompt caching because
    the fixed instruction structure stays consistent between requests.
    """
    return json.dumps(
        value or {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _reply_history(
    items: list[str],
    *,
    limit: int,
) -> str:
    clean = []

    for item in items[-limit:]:
        value = (item or "").strip()

        if value:
            clean.append(
                f"- {value}"
            )

    return (
        "\n".join(clean)
        if clean
        else "(none)"
    )


def build_generation_prompt(
    *,
    tweet_text: str,
    author_username: str,
    angle: str,
    creator_style: dict,
    client_policy: dict,
    previous_replies: list[str],
    recent_creator_replies: list[str],
    failure_note: str | None = None,
) -> tuple[str, str]:
    """
    Build the generation prompt for one reply.

    The stable philosophy/rules remain in SYSTEM_RULES while this prompt
    contains only request-specific context. This keeps the generation
    instructions easier to maintain and improves cache friendliness for
    providers that support prompt caching.
    """
    target_text = (
        tweet_text
        or ""
    ).strip()

    target_author = (
        author_username
        or ""
    ).strip().lstrip("@")

    assigned_angle = (
        angle
        or "direct_observation"
    ).strip()

    prior = _reply_history(
        previous_replies,
        limit=35,
    )

    own_recent = _reply_history(
        recent_creator_replies,
        limit=8,
    )

    policy = _compact_json(
        client_policy
    )

    style = _compact_json(
        creator_style
    )

    retry_feedback = (
        (failure_note or "").strip()
        or "(none)"
    )

    user = f"""
TASK
Write exactly one natural X reply to the target post below.

TARGET AUTHOR
@{target_author}

TARGET POST
{target_text}

ASSIGNED ANGLE
{assigned_angle}

CREATOR STYLE PROFILE
{style}

CLIENT POLICY
{policy}

REPLIES ALREADY DELIVERED FOR THIS SAME POST
{prior}

THIS CREATOR'S RECENT REPLIES
{own_recent}

PREVIOUS-ATTEMPT FEEDBACK
{retry_feedback}

GENERATION REQUIREMENTS
- Respond to something concrete in the target post.
- Use the assigned angle when it is genuinely supported by the post.
- If that angle would require inventing facts, use the closest factual observation instead.
- Sound like a real person replying naturally on X, not a campaign template or summary.
- Prefer a specific reaction, observation, implication, question, or concise opinion over generic praise.
- Do not restate the whole post.
- Do not explain the post back to its author.
- Do not invent numbers, partnerships, results, guarantees, motives, timelines, or technical claims.
- Do not claim personal experience unless it is explicitly present in the creator style profile.
- Do not write promotional calls to action unless the client policy explicitly requires one.
- Do not use empty engagement phrases such as "great project", "this is huge", "bullish", or "game changer".
- Avoid formulaic AI constructions such as "what stands out", "the real value", "the key here", "not just X but Y", or "the bigger picture".
- Do not start the same way as replies in the history.
- Do not reuse distinctive phrases, sentence shapes, punchlines, or conclusions from the history.
- Vary rhythm and structure naturally. A reply may be one sentence or a couple of short sentences when appropriate.
- Keep it concise enough to feel native to X.
- Do not use quotation marks around the final reply.
- Do not add labels, explanations, analysis, bullets, or alternatives.
- Return only the reply text.

DIVERSITY REQUIREMENT
The reply must be meaningfully different from previous replies for this post and from this creator's recent replies. Changing only a few words is not enough. Change the conversational move, wording, opening, rhythm, and sentence structure where possible.

Write the reply now.
""".strip()

    return SYSTEM_RULES, user
