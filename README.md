# Noyra AI

Noyra AI is a Telegram-based AI reply assistant. It helps users draft natural replies to public X posts; users review and publish replies themselves.

## Free beta

- Anyone can start the Telegram bot and receive an account automatically.
- No creator approval, client authorization, or external account connection is required.
- Free beta accounts receive 20 successful generations per day by default.
- Failed generations do not consume the successful-generation allowance.
- Administrators can review user activity and suspend or restore ordinary accounts.

## Setup

1. Create a Telegram bot with BotFather.
2. Create a PostgreSQL database.
3. Copy `.env.example` to `.env`.
4. Add the Telegram bot token, database URL, AI provider key, TwitterAPI.io key, and Super Admin Telegram IDs.
5. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

6. Start the service:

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

The server requires one Railway secret: `RAID_READER_ENCRYPTION_KEY`. It is a Fernet encryption key used to encrypt each account's API credentials, phone number, and Telethon session before database storage. Keep this key backed up securely; losing it makes saved sessions and credentials unreadable. Never put it in GitHub or send it in chat.

To add an account, open the private Noyra bot chat as Super Admin and choose **Add Telegram Account**. Enter an account label, Telegram API ID, API Hash, and phone number. Complete the Telegram login code and, if requested, the account's two-step verification password in the private bot chat. Sensitive incoming messages are deleted on a best-effort basis after processing. Telegram login codes, 2FA passwords, API hashes, and session strings must never be logged or shared.

Use this feature only for chats you are a member of and in compliance with Telegram's terms. Avoid automated mass-reply or spam behavior.
