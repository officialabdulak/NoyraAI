from __future__ import annotations

import json

from .system import SYSTEM_RULES
from ..quality import used_content_vocabulary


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


def _used_vocabulary_text(
    previous_replies: list[str],
    *,
    tweet_text: str,
) -> str:
    vocabulary = used_content_vocabulary(
        previous_replies,
        source_text=tweet_text,
        limit=260,
    )

    if not vocabulary:
        return "(none yet)"

    return ", ".join(
        vocabulary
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
    min_words: int,
    max_words: int,
    reply_style: str,
    is_client_tweet: bool,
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
        limit=45,
    )

    own_recent = _reply_history(
        recent_creator_replies,
        limit=8,
    )

    used_vocabulary = (
        _used_vocabulary_text(
            previous_replies,
            tweet_text=target_text,
        )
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

    context_label = (
        "KORVEX CLIENT TWEET"
        if is_client_tweet
        else "EXTERNAL X TWEET"
    )

    style_label = (
        "Korvex campaign rules"
        if is_client_tweet
        else reply_style.title()
    )

    user = f"""
TASK
Write exactly one natural X reply to the target post below.

REPLY CONTEXT
{context_label}

REPLY STYLE
{style_label}

LENGTH
Aim for about {target_words} words.
The HARD allowed range for this request is {min_words} to {max_words} words.
Never use fewer than {min_words} words.
Never use more than {max_words} words.
The target changes from reply to reply, so do not make every reply the same length.
A natural sentence inside the allowed range is more important than hitting the exact target.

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

REPLIES ALREADY DELIVERED OR SEEN FOR THIS SAME POST
{prior}

MEANINGFUL VOCABULARY ALREADY USED FOR THIS POST
{used_vocabulary}

THIS CREATOR'S RECENT REPLIES
{own_recent}

PREVIOUS-ATTEMPT FEEDBACK
{retry_feedback}

WHOLE-POST REASONING — REQUIRED
- Interpret the entire target post, its central thesis, intent, and supporting context before choosing an angle.
- Never build a reply around an incidental clause that misses the author's real point.
- Add ONE concrete, supported new implication, observation, comparison, practical consideration or example, not merely a shortened restatement.
- If no meaningful supported addition fits the word limit, do not manufacture an insight.
- Avoid filler questions: a question alone is not valuable unless it adds a specific perspective.
- If the post refers to a necessary image, chart, attached article, or unavailable context, do not pretend you have seen it.

HUMAN REPLY BEHAVIOR
- Write as a normal X user reacting after actually reading the post.
- Pick ONE conversational move that fits naturally.
- Possible moves include a quick reaction, direct opinion, useful addition, observation, implication, relevant question, comparison, mild disagreement, or light humor.
- Do not force every reply to sound insightful.
- Do not force every reply to be a complete polished statement.
- Natural casual phrasing is allowed.
- Small contractions and everyday wording are preferred when they fit.
- Do not manufacture slang or typos just to look human.
- A question should only be used when there is something real to ask.
- Agreement should add a reason or angle instead of merely saying yes.
- Disagreement should stay grounded in the post and not become hostile.
- Avoid sounding like customer support, a press release, a marketer, or an AI assistant.

CROSS-CREATOR VOCABULARY RULE
- The meaningful vocabulary listed above is already occupied by earlier replies.
- Do NOT reuse those meaningful words.
- Do NOT reuse simple forms of those words either, such as singular/plural or basic tense changes.
- Express the idea with a natural synonym, a different noun/verb/adjective, or a different conversational angle.
- Normal grammar words such as "the", "this", "and", "could", "is", "to" may repeat.
- Necessary project names, handles, tickers, and unavoidable named entities may repeat.
- Do not force awkward thesaurus language. If a synonym sounds unnatural, choose another supported angle instead.
- The goal is for different creators to sound independently written, not like variations of one prompt.

SOURCE-WORDING RULE
- React to the meaning of the target post, not its wording.
- Do not quote the target post.
- Do not copy any 3 consecutive words from the target post.
- Avoid copying distinctive 2-word phrases from the target post.
- Do not lift slogans, headlines, product phrases, or sentence fragments.
- Do not lightly rewrite a sentence from the target post.
- Use your own fresh wording while staying factual.

GENERATION REQUIREMENTS
- Stay strictly between {min_words} and {max_words} words.
- Respond to something concrete in the target post.
- Use the assigned angle only when supported by the post.
- If the angle requires inventing facts, use a factual observation instead.
- Prefer plain spoken English over polished copywriting.
- Do not summarize or explain the post back to its author.
- Do not invent numbers, partnerships, results, guarantees, motives, timelines, or technical claims.
- Do not claim personal experience unless explicitly supported.
- Do not write promotional calls to action unless client policy explicitly requires one.
- Avoid empty phrases like "great project", "this is huge", "bullish", or "game changer".
- Avoid formulaic phrasing such as "what stands out", "the real value", "the key here", "not just X but Y", "the bigger picture", "it feels like", or "looks like".
- Avoid defaulting to "This is...", "That is...", or "The..." openings repeatedly.
- Do not start the same way as replies in the history.
- Do not reuse distinctive phrases or sentence shapes from history.
- Keep it to one sentence whenever possible.
- No quotation marks around the reply.
- No labels, explanations, analysis, bullets, or alternatives.
- Return only the reply text.

DIVERSITY REQUIREMENT
Be meaningfully different from previous replies in vocabulary, wording, opening,
rhythm, conversational move, sentence shape, certainty, and length.

Write the reply now.
""".strip()

    return SYSTEM_RULES, user
