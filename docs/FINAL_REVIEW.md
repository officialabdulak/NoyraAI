# Korvex Reply Bot - Final Consistency Review

Review date: 2026-09-13

## Fixed in this final package

- Production quest identifier is now `quest_code` (`#1`, `#52`, etc.) end-to-end.
- Existing Reply DBs can migrate old `quest_number` values into `quest_code` at startup.
- Production bridge payload now sends `quest_code` instead of `quest_number`.
- Stream events no longer create or reactivate clients. `/internal/sync-client` is authoritative.
- Creator requests against cached tweets still re-check the client's current active/reply-bot-enabled state.
- Creator X-link fallback checks the active client before calling TwitterAPI.io and verifies the fetched author afterward.
- Admins/Super Admins may use external X tweet links.
- TwitterAPI.io fallback remains isolated from the official X API.
- Generated and rejected candidate history is used for future repetition avoidance.
- Generator and judge providers remain independently switchable.
- DeepSeek V4 Flash non-thinking mode remains the default configuration.
- Reply result remains manual: clickable `Reply on X` plus copyable reply text; the bot does not post on behalf of creators.
- Bridge HTTP failures are non-critical to Korvex Production.
- All Python source files pass static syntax compilation.
- Local relative-import paths were checked and resolved.

## Required before the first live stream test

The production bridge hooks synchronize future changes, but they do not automatically backfill rows that already existed before the bridge was installed.

Before testing a real stream tweet, make sure existing active Production clients and existing creator/admin access are synchronized to Korvex Reply at least once. Otherwise `/internal/stream-tweet` correctly returns HTTP 409 for an unknown client.

Super Admins listed in `SUPER_ADMIN_IDS` do not need DB access sync to use the Telegram bot.

## Runtime-test note

The review environment could not download Python packages from PyPI, so dependency-backed pytest/runtime startup tests could not be executed here. Static compilation of every Python source file completed with zero syntax errors. Run `pip install -r requirements.txt` in Railway/build CI and execute the included test/smoke files there before enabling live traffic.

## Expected deployment order

1. Deploy Korvex Reply and its separate PostgreSQL database.
2. Configure Reply Bot environment variables.
3. Confirm `GET /health` returns OK.
4. Configure the Production bridge URL/secret.
5. Backfill/sync existing clients and user access once.
6. Test `/internal/sync-client`, `/internal/sync-user`, then one stream tweet.
7. Test creator input with `#quest_code` and the X link.
8. Confirm the stream-cached request does not use TwitterAPI.io.
9. Test an uncached active-client link and confirm TwitterAPI.io fallback.
10. Test random non-client creator link and confirm it is rejected.
