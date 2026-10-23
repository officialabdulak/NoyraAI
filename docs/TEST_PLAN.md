# Korvex Reply Bot v1 test plan

## Access
- Synced active creator can use the bot.
- Unsynced user is rejected.
- Disabled creator is rejected.
- SUPER_ADMIN_IDS works even before database sync.

## Stream-first logic
- Sync an active client.
- Publish stream tweet.
- Creator sends its quest code (`52` or `#52`).
- No TwitterAPI.io request should be needed.
- Creator pastes that same tweet URL.
- Local copy should be used.

## Creator fallback
- Sync active client but do not publish a target tweet.
- Creator pastes a tweet URL from that client.
- TwitterAPI.io should fetch it.
- The fetched tweet is cached locally.
- Second request should use local cache.
- Creator pastes random non-client tweet.
- Request must be rejected before TwitterAPI.io fetch.

## Admin fallback
- Admin pastes external X tweet.
- If not cached, TwitterAPI.io fetches.
- Reply can be generated.

## Generation
- DeepSeek key configured.
- Candidate is generated.
- Exact duplicates are rejected.
- Highly similar replies are rejected.
- Overused opening is rejected.
- Generic phrases are rejected.
- AI judge rejects weak/generic/unsupported candidates.
- Failed candidate is stored with reason.
- Accepted candidate is stored.
- User receives only accepted candidate.

## Telegram UX
- Message shows `Reply on X` link first.
- Reply text appears below.
- Link opens X reply composer for the exact tweet.
- Bot never posts on behalf of creator.

## Client controls
- active=false blocks creators.
- reply_bot_enabled=false blocks creators.
- Existing cached tweets must still be blocked when client is disabled.
- Admin still has admin behavior.

## Bridge resilience
- Reply Bot online => stream sync succeeds.
- Reply Bot offline => production publisher returns false and production continues.
- Wrong secret => 401 from Reply Bot.
- Missing bridge env => publisher safely skips.

## Load / diversity
For one tweet:
- Generate 20 replies across different creator Telegram IDs.
- Check openings, length, sentence form, semantic focus.
- Generate 100+ in staging before real client testing.
- Record deterministic rejection rate.
- Record judge rejection rate.
- Review accepted replies manually.

Suggested launch metrics:
- exact duplicate delivered: 0
- high-similarity delivered: 0
- unsupported claims: 0
- creator/client complaint rate: track from day one
- first-attempt pass rate: informational, not a target to optimize blindly
