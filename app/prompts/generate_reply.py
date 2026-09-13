from __future__ import annotations

import json

from .system import SYSTEM_RULES


def _compact_json(
    value: dict,
) -> str:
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
        value = (
            item
            or ""
        ).strip()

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
    target_words: int,
    failure_note: str | None = None,
) -> tuple[str, str]:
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

RANDOMIZED LENGTH TARGET
Aim for about {target_words} words.
The target changes from reply to reply, so vary reply length naturally.
It is okay to be one or two words away from the target when that sounds more natural.
The HARD rule is 4 to 10 words total.
Count normal space-separated words.
Never use fewer than 4 words or more than 10 words.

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

SOURCE-WORDING RULE
- React to the meaning of the target post, not its wording.
- Do not quote the target post.
- Do not copy any 3 consecutive words from the target post.
- Avoid copying distinctive 2-word phrases from the target post.
- Do not lift slogans, headlines, product phrases, or sentence fragments.
- Do not lightly rewrite a sentence from the target post.
- Use your own fresh wording while staying factual.

GENERATION REQUIREMENTS
- Aim for about {target_words} words, but any natural reply from 4 to 10 words is valid.
- Respond to something concrete in the target post.
- Use the assigned angle only when supported by the post.
- If the angle requires inventing facts, use a factual observation instead.
- Sound like a real person replying naturally on X.
- Prefer one specific reaction, observation, implication, question, or concise opinion.
- Do not summarize or explain the post back to its author.
- Do not invent numbers, partnerships, results, guarantees, motives, timelines, or technical claims.
- Do not claim personal experience unless explicitly supported.
- Do not write promotional calls to action unless client policy explicitly requires one.
- Avoid empty phrases like "great project", "this is huge", "bullish", or "game changer".
- Avoid formulaic AI phrasing such as "what stands out", "the real value", "the key here", "not just X but Y", or "the bigger picture".
- Do not start the same way as replies in the history.
- Do not reuse distinctive phrases or sentence shapes from history.
- Keep it to one short sentence whenever possible.
- No quotation marks around the reply.
- No labels, explanations, analysis, bullets, or alternatives.
- Return only the reply text.

DIVERSITY REQUIREMENT
Be meaningfully different from previous replies in wording, opening,
rhythm, conversational move, and length.

Write the reply now.
""".strip()

    return SYSTEM_RULES, user
