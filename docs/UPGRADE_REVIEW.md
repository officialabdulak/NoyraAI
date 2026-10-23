# Korvex Reply Bot — safety upgrade review

## Implemented
- Removed delivery of rejected fallback candidates and all hard-coded emergency replies.
- AI judge failure no longer silently accepts the candidate.
- Generation pauses persistently on recognized provider billing/quota/auth failures, with first-incident super-admin Telegram notice.
- User-facing pause notices hide provider billing details.
- `/system`, `/maintenance`, `/stop`, `/turn_on`, `/ai_resume` are super-admin-only commands checked via `SUPER_ADMIN_IDS`.
- Persisted application-level operating mode survives Railway restarts.
- Generation checks operational mode before making a model request.
- Prompt and judge strengthened to require whole-message relevance and value-add.

## Important limitations / release gates
- `/stop` is an **application-level stop**, NOT a Railway shutdown: HTTP health and Telegram polling remain alive; Railway usage does not fall to zero. True Railway service stop/restart needs a separate controller and Railway API credentials, not included or falsely claimed here.
- In-flight batches may complete before the mode transition propagates; test maintenance during a batch before production deployment.
- Image understanding and external-article retrieval are NOT implemented. It is unsafe to reply to posts whose core meaning resides only in missing media.
- No live API/Telegram/Railway integration tests were possible in this environment. Verify on a staging Railway service first.
- `/ai_resume` is manual recovery, does not independently verify funded balances.
- The bot still has strict short campaign word limits; expanding them needs policy approval.
- Change `SUPER_ADMIN_IDS` and rotate any live credentials that were embedded in the original ZIP or its `.env.example`.
