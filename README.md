# Korvex Reply Bot v1

A separate Korvex service for creator reply assistance.

## Core rules

- The bot NEVER posts replies for creators.
- Creators only receive suggestions for active Korvex clients.
- Stream-captured tweet text is always used first.
- If a creator pastes a client tweet that is not in the stream cache, TwitterAPI.io is used as the fallback fetcher.
- Random non-client tweets are rejected for creators.
- Admins / Super Admins can generate for external tweets; TwitterAPI.io is used when the tweet is not already stored.
- The Reply Bot has its own PostgreSQL database and deployment.
- The live Korvex production bot only needs the tiny bridge sender package in `integration/production_bridge/`.
- If Reply Bot sync fails, the production bot must continue working normally.
- AI generation is provider-agnostic. DeepSeek V4 Flash is the default first provider.
- Every generated candidate is stored, including rejected candidates, so repetition can be measured and improved.
- Delivered replies pass deterministic similarity checks and, when enabled, an AI quality judge.

## Architecture

```text
Korvex Production Bot
    |
    |  tiny HTTP bridge
    v
Reply Bot internal API
    |
    +--> separate PostgreSQL
    |
    +--> Telegram Reply Bot
    |
    +--> AI Provider (DeepSeek first)
    |
    +--> TwitterAPI.io fallback
```

## Quick start

1. Create a fresh PostgreSQL database for the Reply Bot.
2. Copy `.env.example` to `.env`.
3. Fill:
   - `BOT_TOKEN`
   - `DATABASE_URL`
   - `INTERNAL_BRIDGE_SECRET`
   - `DEEPSEEK_API_KEY`
   - `TWITTERAPI_IO_API_KEY`
   - `SUPER_ADMIN_IDS`
4. Install:
   ```bash
   pip install -r requirements.txt
   ```
5. Run:
   ```bash
   python -m app.main
   ```

The service exposes:
- `GET /health`
- `POST /internal/stream-tweet`
- `POST /internal/sync-client`
- `POST /internal/sync-user`

The Telegram bot runs in polling mode in the same Railway service.

## Production bot integration

Copy only:

```text
integration/production_bridge/korvex_reply_bridge/
```

into your live Korvex repository.

Set:

```env
KORVEX_REPLY_BRIDGE_URL=https://YOUR-REPLY-BOT.up.railway.app
KORVEX_REPLY_BRIDGE_SECRET=SAME_LONG_SECRET
KORVEX_REPLY_BRIDGE_ENABLED=true
KORVEX_REPLY_BRIDGE_TIMEOUT=4
```

Then, after your existing stream logic has successfully processed a client tweet:

```python
from korvex_reply_bridge.publisher import ReplyBridgePublisher

reply_bridge = ReplyBridgePublisher()

await reply_bridge.publish_stream_tweet(
    tweet_id=tweet_id,
    tweet_url=tweet_url,
    tweet_text=tweet_text,
    client_id=str(project.id),
    client_x_user_id=str(project.x_user_id) if project.x_user_id else None,
    client_username=project.x_handle,
    quest_code=quest.quest_code,
)
```

Do not make Reply Bot success a requirement for production success.

**First deployment:** sync existing clients and creator/admin access before testing the stream. The Reply service intentionally refuses to auto-create clients from stream events, so old clients cannot be accidentally reactivated by stale stream traffic.

When client state changes:

```python
await reply_bridge.sync_client(
    client_id=str(project.id),
    x_user_id=str(project.x_user_id) if project.x_user_id else None,
    username=project.x_handle,
    active=True,
    reply_bot_enabled=True,
)
```

When creator/admin access changes:

```python
await reply_bridge.sync_user(
    telegram_id=creator.telegram_id,
    role="creator",     # creator | admin | super_admin
    active=True,
    creator_id=str(creator.creator_id),
)
```

## Creator usage

Creators can send:

```text
#41
41
https://x.com/client/status/123456789
```

The bot:
1. Resolves the tweet.
2. Verifies it belongs to an active Reply-Bot-enabled Korvex client.
3. Uses stream text when available.
4. Uses TwitterAPI.io only when needed.
5. Generates multiple internal candidates until one passes quality.
6. Sends a clickable `Reply on X` link above the reply.
7. The creator manually copies/posts the reply.

## Admin usage

Admins may paste any valid X tweet URL. If it is not already stored, TwitterAPI.io fetches it.


### DeepSeek default

The default model is now:

```env
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_THINKING_ENABLED=false
```

`deepseek-v4-flash` is the current API model name. Thinking mode is disabled by default for Korvex reply generation because this workflow benefits from fast, concise generation and temperature-based diversity. You can enable thinking later for experiments without changing code.

## AI providers

Implemented adapters:
- DeepSeek V4 Flash / V4 Pro
- OpenAI
- xAI / Grok
- Anthropic Claude
- Google Gemini

The app is configured by provider name, so switching does not require Telegram handler changes.

Example:

```env
REPLY_GENERATOR_PROVIDER=deepseek
REPLY_JUDGE_PROVIDER=deepseek
```

Later:

```env
REPLY_GENERATOR_PROVIDER=anthropic
REPLY_JUDGE_PROVIDER=gemini
```

## Quality system

A candidate is rejected before delivery when it:
- matches an already delivered reply,
- has excessive character similarity,
- has excessive 3-gram overlap,
- repeats an overused opening,
- contains banned/generic low-value phrases,
- violates client policy,
- fails AI judge thresholds.

The system stores rejection reasons.

No system can honestly guarantee that text will *never* look AI-generated. This project instead minimizes repeated/model-like patterns with diversity controls, quality checks, client policy controls, creator style variation, and measurable feedback.
