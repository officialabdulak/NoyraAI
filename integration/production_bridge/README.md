# Korvex Production Bridge

Copy the `korvex_reply_bridge` folder into the live Korvex Production repository.

The bridge is intentionally tiny and non-critical. A Korvex Reply outage must never stop the Production bot.

## Production environment

```env
KORVEX_REPLY_BRIDGE_ENABLED=true
KORVEX_REPLY_BRIDGE_URL=https://your-reply-service.up.railway.app
KORVEX_REPLY_BRIDGE_SECRET=the-same-secret-as-INTERNAL_BRIDGE_SECRET
KORVEX_REPLY_BRIDGE_TIMEOUT=4
```

## Tweet sync

```python
from korvex_reply_bridge.publisher import ReplyBridgePublisher

reply_bridge = ReplyBridgePublisher()

await reply_bridge.publish_stream_tweet(
    tweet_id="123",
    tweet_url="https://x.com/client/status/123",
    tweet_text="...",
    client_id="7",
    client_x_user_id="999",
    client_username="client",
    quest_code="#41",
)
```

`quest_code` is the real Korvex Production quest identifier (`#1`, `#52`, etc.).

## Important first-deployment rule

Korvex Reply's `/internal/stream-tweet` endpoint does **not** create or activate clients. This is deliberate safety behavior. Existing Production clients and creators must therefore be synchronized once before the first live stream test. After that, the normal Production create/update/suspend flows keep state synchronized.
