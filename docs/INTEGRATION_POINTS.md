# Minimal live Korvex changes

Do not refactor the production quest bot around this service.

Add only these integration points:

1. **When a client is created/updated**
   - call `sync_client(...)`

2. **When creator/admin access is created/updated**
   - call `sync_user(...)`

3. **After your existing X stream successfully processes a client tweet**
   - call `publish_stream_tweet(...)`

Nothing in the production quest flow should wait on Reply Bot success.

## Recommended placement

If the existing stream service currently does:

```python
await save_tweet(...)
await create_or_match_quest(...)
```

add:

```python
await reply_bridge.publish_stream_tweet(...)
```

after the tweet has already passed your existing client/stream validation.

## Important

Do not send arbitrary X stream tweets to Reply Bot.
Only send tweets already recognized by production as belonging to Korvex clients.

## First deployment / existing rows

The normal bridge hooks synchronize future changes. Before the first live stream test, synchronize existing Production clients and existing creator/admin access once. `/internal/stream-tweet` deliberately refuses unknown clients instead of creating them as active.
