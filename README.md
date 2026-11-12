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
