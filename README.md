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

Raid Reader uses a separately authorized personal Telegram account to watch groups/channels the account belongs to. It detects X/Twitter links in message text and URL buttons, sends each link to the Noyra bot DM for the existing reply-generation flow, and leaves the generated reply in the user's Noyra DM. It never posts to X automatically.

Railway variables (initially safe placeholders):

- `TELEGRAM_API_ID=0`
- `TELEGRAM_API_HASH=0`
- `TELEGRAM_SESSION=0`

To configure it, replace API ID and API hash with credentials from `my.telegram.org`. On a trusted local machine, set those two environment variables and run `python scripts/generate_raid_reader_session.py`. Complete Telegram's login prompts locally, then place the printed session string into Railway's `TELEGRAM_SESSION` variable. Treat the session string as a password: do not share it, send it in chat, or commit it.

In Noyra, open **System / Bot Status** and use **Reader Management** to enable or disable the listener. The control is Super Admin-only. Keep it disabled until all three Railway variables are configured. Use this feature only for chats you are a member of and in compliance with Telegram's terms; avoid automated mass-reply or spam behavior.
