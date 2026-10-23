# Korvex Reply Bot — October safety build

## Changes
- Full source preserved (no real secrets or git internals).
- Existing super-admin panel now includes System Controls inline keyboard and status, Maintenance, STOP, TURN ON, AI resume. Legacy slash commands still work.
- Durable system state in `bot_settings`; failed AI generation uses fail-closed behavior, no prewritten filler fallback.
- AI failure alerting; reply generation checked after user entry and before each attempt.
- Refresh X tweet during generation to avoid ignoring cached tweet images. Extract text and media URLs, read up to four images via OpenAI-compatible vision, and fetch readable public linked HTML article content with response-size limits. Unavailable mandatory context causes a declined reply rather than invention. Uses extra API reads / usage fees.
- Railway stop API integration is enabled only when its three credentials are configured. The separate `controller/` Railway service and a SEPARATE Telegram bot are mandatory to start the main service after actual shutdown.

## Critical limitations and staging verification
- This package has **not** been tested against live Telegram, Railway, X API, AI model endpoints or PostgreSQL; compile-only checks do not establish production readiness.
- Provider formats differ. Inspect real TwitterAPI.io media / URL entity payloads (including photo, quote tweets, threads and link redirects) and adapt the parser where needed. Video content is not analyzed.
- The main service requires TwitterAPI.io access for each generated reply to verify media, including cached stream tweets. This costs money; confirm quotas before deploying. When the provider cannot be reached, safety policy blocks replies.
- Vision relies on OPENAI_API_KEY / OPENAI_BASE_URL and a vision-capable KORVEX_VISION_MODEL; API images must be reachable by that model provider. Linked article parsing only works for directly retrievable HTML (not paywalls, JS-rendered pages or PDF). No article content is invented.
- The controller must be deployed independently, with a dedicated control bot token, database and Railway access. A stopped main Railway service cannot receive TURN ON through its original Telegram bot. The controller does not shut down other separate Railway services.
- Physical stop action is non-atomic. Application mode is set before Railway mutation. On failure, use independent controller/dashboard to reconcile state.
- Deployment against the old live database should first be tested in staging. Existing integrations may assume stream cache avoids external X requests; this build changes that assumption.
- Reply relevance cannot be perfectly validated programmatically; manually review real-world replies and retain human final approval.

## Staging checklist
1. Back up production DB and branch.
2. Deploy main with environment from .env.example and configure vision model.
3. Deploy separate controller as described in controller/README.md.
4. Test sample plain text, short text + image, infographic, article link and unavailable image.
5. Test provider 401/402/429/quota exhaustion; no fake reply should appear; super admins notified on terminal outages.
6. Test client, admin and super-admin permissions; try both slash commands and inline controls.
7. Verify controller STOP actually stops main Railway deployment and TURN ON starts it; pending jobs must not resume unexpectedly.
8. Observe at least a dozen real reply outputs, including rejected tweets; review repetition and factual quality manually.
