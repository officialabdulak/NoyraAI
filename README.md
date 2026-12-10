# Noyra AI

Noyra AI is a Telegram-based AI reply assistant. It helps users draft natural replies to public X posts; users review and publish replies themselves.

## Free beta

- Anyone can start the Telegram bot and receive an account automatically.
- No creator approval, client authorization, or external account connection is required.
- Free beta accounts receive 20 successful generations per day by default.
- Failed generations do not consume the successful-generation allowance.
- Administrators can review user activity and suspend or restore ordinary accounts.

## Setup

Noyra AI core startup requires these three Railway environment variables:

- `BOT_TOKEN`: the current Telegram bot token. This is read directly from the environment at every startup and is never overridden by encrypted database configuration.
- `NOYRA_MASTER_KEY`: the stable encryption key used to decrypt the remaining application settings stored in PostgreSQL. Keep it backed up securely and do not rotate it casually.
- `DATABASE_URL`: the PostgreSQL connection URL.

Copy `.env.example` as a template, replace all three `0` placeholders with the real values, and configure the same three variables in Railway. Never commit real values.

If the Telegram bot token is revoked or replaced, obtain a new token from BotFather, update only `BOT_TOKEN` in Railway, and restart/redeploy the service. A real environment token always takes priority over the encrypted database value. For a safe rollout, if `BOT_TOKEN` is temporarily unset or set to `0`, Noyra can continue using the legacy encrypted token; once a real environment token is supplied, the old encrypted `BOT_TOKEN` row is deleted. All other encrypted settings remain untouched. Do not change `NOYRA_MASTER_KEY` or `DATABASE_URL` when rotating the Telegram token.

Install dependencies:

```bash
pip install -r requirements.txt
```

Start the service:

```bash
python -m app.main
```

The service exposes `GET /health`. The Telegram bot runs in polling mode in the same service.

## AI providers

The generator and quality judge can use DeepSeek, OpenAI, xAI, Anthropic, or Gemini. Configure the provider names and corresponding API keys in the environment.

## Data and usage

Noyra stores user profiles, account status, generation attempts, and successfully delivered suggestions in PostgreSQL. Startup migrations are additive and preserve existing records. Do not reset the database when deploying updates.

## Safety

Noyra never publishes replies to X automatically. Users receive suggestions and decide what to post.


## Raid Reader (Super Admin)

Raid Reader uses separately authorized personal Telegram accounts to watch groups/channels those accounts belong to. It detects X/Twitter links in message text and URL buttons, sends each link to the Noyra bot DM for the existing reply-generation flow, and leaves generated replies in the Noyra DM. It never posts to X automatically.

The Super Admin-only **System / Bot Status → Reader Management** screen supports up to 10 accounts. Accounts can run simultaneously and can be enabled, disabled, or removed independently.

Raid Reader has one additional optional feature-specific secret: `RAID_READER_ENCRYPTION_KEY`. It is a Fernet encryption key used to encrypt each account's API credentials, phone number, and Telethon session before database storage. This is separate from the three core startup variables; without it, Raid Reader remains disabled while the main Noyra bot continues working. Keep this key backed up securely; losing it makes saved sessions and credentials unreadable. Never put it in GitHub or send it in chat.

To add an account, open the private Noyra bot chat as Super Admin and choose **Add Telegram Account**. Enter an account label, Telegram API ID, API Hash, and phone number. Complete the Telegram login code and, if requested, the account's two-step verification password in the private bot chat. Sensitive incoming messages are deleted on a best-effort basis after processing. Telegram login codes, 2FA passwords, API hashes, and session strings must never be logged or shared.

Use this feature only for chats you are a member of and in compliance with Telegram's terms. Avoid automated mass-reply or spam behavior.
