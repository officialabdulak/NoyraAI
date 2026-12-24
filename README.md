# Noyra AI

Noyra AI is a Telegram-based AI reply assistant. It helps users draft natural replies to public X posts; users review and publish replies themselves.

## Free beta

- Anyone can start the Telegram bot and receive an account automatically.
- No creator approval, client authorization, or external account connection is required.
- Free beta accounts receive 20 successful generations per day by default.
- Failed generations do not consume the successful-generation allowance.
- Administrators can review user activity and suspend or restore ordinary accounts.

## Setup

Noyra AI core startup keeps only three user-managed Railway environment variables:

- `BOT_TOKEN`: keep this as the harmless placeholder `0`. The active Telegram bot token is read from encrypted Neon runtime configuration first. A real Railway token is used only as a recovery fallback if the Neon token cannot be validated.
- `NOYRA_MASTER_KEY`: the stable encryption key used to decrypt runtime settings stored in Neon. Keep the exact same value across all five Noyra services and back it up securely.
- `DATABASE_URL`: the connection URL used to connect to Neon before encrypted settings can be loaded.

Other application settings are imported from each service's existing Railway environment into encrypted Neon rows when **Neon Config Import** is ON in System / Bot Status. Replica-specific worker assignments and Gas worker flags are stored under each Railway service identity so their assignments remain isolated. Once every service has been verified, turn the import switch OFF; the app will continue reading the saved Neon values.

Railway-provided `RAILWAY_*` metadata is not part of the user-managed secret migration. Never remove `NOYRA_MASTER_KEY` or `DATABASE_URL`. Do not store real secrets in GitHub.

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
