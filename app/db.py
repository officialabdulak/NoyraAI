from __future__ import annotations

from typing import Optional

import asyncpg


_pool: Optional[asyncpg.Pool] = None


SCHEMA = r"""
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY,
    x_user_id TEXT,
    username TEXT NOT NULL,
    username_norm TEXT NOT NULL UNIQUE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    reply_bot_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    policy_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS access_users (
    telegram_id BIGINT PRIMARY KEY,
    creator_id TEXT,
    role TEXT NOT NULL CHECK (
        role IN ('creator', 'admin', 'super_admin')
    ),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS credit_purchase_whitelist (
    telegram_id BIGINT PRIMARY KEY,
    added_by BIGINT NOT NULL,
    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_credit_purchase_whitelist_added
ON credit_purchase_whitelist(added_at DESC);

CREATE TABLE IF NOT EXISTS stream_tweets (
    tweet_id TEXT PRIMARY KEY,
    tweet_url TEXT NOT NULL,
    tweet_text TEXT NOT NULL,
    client_id TEXT REFERENCES clients(client_id) ON DELETE SET NULL,
    client_x_user_id TEXT,
    client_username TEXT NOT NULL,
    quest_code TEXT,
    source TEXT NOT NULL DEFAULT 'stream',
    created_at TIMESTAMPTZ,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_stream_tweets_quest_code
ON stream_tweets(quest_code)
WHERE quest_code IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_stream_tweets_client_id
ON stream_tweets(client_id);

CREATE INDEX IF NOT EXISTS ix_stream_tweets_client_username
ON stream_tweets(client_username);

CREATE TABLE IF NOT EXISTS quest_tweet_mappings (
    quest_code TEXT PRIMARY KEY,
    tweet_id TEXT NOT NULL REFERENCES stream_tweets(tweet_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_quest_tweet_mappings_tweet_id
ON quest_tweet_mappings(tweet_id);


CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Start the 72-hour purchased-credit bonus once, at the first production migration.
INSERT INTO bot_settings(key,value)
VALUES('credit_purchase_bonus_50_started_at',NOW()::text)
ON CONFLICT(key) DO NOTHING;

INSERT INTO bot_settings(key, value)
VALUES('creator_external_replies', 'false')
ON CONFLICT(key) DO NOTHING;

INSERT INTO bot_settings(key, value)
VALUES('creator_external_daily_limit', '100')
ON CONFLICT(key) DO NOTHING;


CREATE TABLE IF NOT EXISTS telegram_profiles (
    telegram_id BIGINT PRIMARY KEY,
    display_name TEXT,
    username TEXT,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS reply_admins (
    telegram_id BIGINT PRIMARY KEY,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    added_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_reply_admins_active
ON reply_admins(active);

CREATE TABLE IF NOT EXISTS creator_profiles (
    telegram_id BIGINT PRIMARY KEY,
    style_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS generation_attempts (
    id BIGSERIAL PRIMARY KEY,
    request_id TEXT NOT NULL,
    telegram_id BIGINT NOT NULL,
    tweet_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT,
    angle TEXT,
    candidate_text TEXT NOT NULL,
    normalized_hash TEXT NOT NULL,
    accepted BOOLEAN NOT NULL DEFAULT FALSE,
    reject_reason TEXT,
    judge_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_generation_attempts_tweet_id
ON generation_attempts(tweet_id);

CREATE INDEX IF NOT EXISTS ix_generation_attempts_creator
ON generation_attempts(telegram_id, created_at DESC);

CREATE TABLE IF NOT EXISTS delivered_replies (
    id BIGSERIAL PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    telegram_id BIGINT NOT NULL,
    tweet_id TEXT NOT NULL,
    reply_text TEXT NOT NULL,
    normalized_hash TEXT NOT NULL,
    angle TEXT,
    provider TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_delivered_replies_tweet_id
ON delivered_replies(tweet_id);


CREATE INDEX IF NOT EXISTS ix_delivered_replies_creator_created
ON delivered_replies(telegram_id, created_at DESC);

CREATE TABLE IF NOT EXISTS client_feedback (
    id BIGSERIAL PRIMARY KEY,
    client_id TEXT,
    tweet_id TEXT,
    reply_id BIGINT,
    rating TEXT,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


MIGRATIONS = r"""

-- Noyra administrative controls.
CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO bot_settings(key, value)
VALUES('creator_external_replies', 'false')
ON CONFLICT(key) DO NOTHING;

INSERT INTO bot_settings(key, value)
VALUES('creator_external_daily_limit', '100')
ON CONFLICT(key) DO NOTHING;


CREATE TABLE IF NOT EXISTS telegram_profiles (
    telegram_id BIGINT PRIMARY KEY,
    display_name TEXT,
    username TEXT,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE telegram_profiles
ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ;

ALTER TABLE telegram_profiles
ADD COLUMN IF NOT EXISTS last_active_at TIMESTAMPTZ;

UPDATE telegram_profiles
SET first_seen_at = COALESCE(
    first_seen_at,
    updated_at,
    NOW()
)
WHERE first_seen_at IS NULL;

UPDATE telegram_profiles
SET last_active_at = COALESCE(
    last_active_at,
    updated_at,
    NOW()
)
WHERE last_active_at IS NULL;

ALTER TABLE telegram_profiles
ALTER COLUMN first_seen_at SET DEFAULT NOW();

ALTER TABLE telegram_profiles
ALTER COLUMN first_seen_at SET NOT NULL;

ALTER TABLE telegram_profiles
ALTER COLUMN last_active_at SET DEFAULT NOW();

ALTER TABLE telegram_profiles
ALTER COLUMN last_active_at SET NOT NULL;

CREATE INDEX IF NOT EXISTS ix_telegram_profiles_last_active
ON telegram_profiles(last_active_at DESC);

CREATE INDEX IF NOT EXISTS ix_telegram_profiles_first_seen
ON telegram_profiles(first_seen_at DESC);


CREATE TABLE IF NOT EXISTS reply_admins (
    telegram_id BIGINT PRIMARY KEY,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    added_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_reply_admins_active
ON reply_admins(active);

-- Keep existing databases compatible with the current stream payload.
--
-- CREATE TABLE IF NOT EXISTS only creates a missing table. It does NOT add
-- newly introduced columns to a table that already exists, so every stream
-- column used by repository.save_stream_tweet() is explicitly guaranteed here.

ALTER TABLE stream_tweets
ADD COLUMN IF NOT EXISTS client_x_user_id TEXT;

ALTER TABLE stream_tweets
ADD COLUMN IF NOT EXISTS client_username TEXT;

ALTER TABLE stream_tweets
ADD COLUMN IF NOT EXISTS quest_code TEXT;

ALTER TABLE stream_tweets
ADD COLUMN IF NOT EXISTS source TEXT;

ALTER TABLE stream_tweets
ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ;

ALTER TABLE stream_tweets
ADD COLUMN IF NOT EXISTS received_at TIMESTAMPTZ;


-- Backfill safe defaults for legacy rows before enforcing defaults/not-null.
UPDATE stream_tweets
SET source = 'stream'
WHERE source IS NULL;

UPDATE stream_tweets
SET received_at = NOW()
WHERE received_at IS NULL;

ALTER TABLE stream_tweets
ALTER COLUMN source SET DEFAULT 'stream';

ALTER TABLE stream_tweets
ALTER COLUMN source SET NOT NULL;

ALTER TABLE stream_tweets
ALTER COLUMN received_at SET DEFAULT NOW();

ALTER TABLE stream_tweets
ALTER COLUMN received_at SET NOT NULL;


-- Legacy quest_number -> current #<number> quest_code migration.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'stream_tweets'
          AND column_name = 'quest_number'
    ) THEN
        EXECUTE '
            UPDATE stream_tweets
            SET quest_code = ''#'' || quest_number::text
            WHERE quest_code IS NULL
              AND quest_number IS NOT NULL
        ';
    END IF;
END
$$;


DROP INDEX IF EXISTS uq_stream_tweets_quest_number;

CREATE UNIQUE INDEX IF NOT EXISTS uq_stream_tweets_quest_code
ON stream_tweets(quest_code)
WHERE quest_code IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_stream_tweets_client_id
ON stream_tweets(client_id);

CREATE INDEX IF NOT EXISTS ix_stream_tweets_client_username
ON stream_tweets(client_username);

CREATE INDEX IF NOT EXISTS ix_delivered_replies_creator_created
ON delivered_replies(telegram_id, created_at DESC);


-- Dedicated many-quests-to-one-tweet lookup table.
--
-- stream_tweets intentionally remains one row per X tweet. A separate mapping
-- allows #21, #37, #52, etc. to all resolve to the same tweet without one
-- quest code overwriting another.
CREATE TABLE IF NOT EXISTS quest_tweet_mappings (
    quest_code TEXT PRIMARY KEY,
    tweet_id TEXT NOT NULL REFERENCES stream_tweets(tweet_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_quest_tweet_mappings_tweet_id
ON quest_tweet_mappings(tweet_id);


-- Seed the mapping table from whatever legacy quest_code values are already
-- present in stream_tweets. Production's startup backfill will then repopulate
-- every historical quest mapping, including multiple quests sharing one tweet.
INSERT INTO quest_tweet_mappings(
    quest_code,
    tweet_id,
    created_at,
    updated_at
)
SELECT
    quest_code,
    tweet_id,
    NOW(),
    NOW()
FROM stream_tweets
WHERE quest_code IS NOT NULL
ON CONFLICT(quest_code) DO UPDATE SET
    tweet_id=EXCLUDED.tweet_id,
    updated_at=NOW();

-- Independent open-beta accounts. Preserve existing administrator roles and inactive states.
CREATE TABLE IF NOT EXISTS user_accounts (
 telegram_id BIGINT PRIMARY KEY,
 role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin','super_admin')),
 account_status TEXT NOT NULL DEFAULT 'active' CHECK (account_status IN ('active','suspended')),
 access_verified BOOLEAN NOT NULL DEFAULT FALSE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE user_accounts
ADD COLUMN IF NOT EXISTS access_verified BOOLEAN NOT NULL DEFAULT FALSE;

CREATE OR REPLACE FUNCTION invalidate_user_access_verification()
RETURNS trigger
LANGUAGE plpgsql
AS $access_verify$
BEGIN
    IF TG_OP = 'DELETE' THEN
        UPDATE user_accounts SET access_verified=FALSE
        WHERE telegram_id=OLD.telegram_id;
        RETURN OLD;
    END IF;
    UPDATE user_accounts SET access_verified=FALSE
    WHERE telegram_id=NEW.telegram_id;
    RETURN NEW;
END;
$access_verify$;

CREATE OR REPLACE FUNCTION invalidate_user_access_verification_on_account_change()
RETURNS trigger
LANGUAGE plpgsql
AS $access_verify_account$
BEGIN
    IF NEW.role IS DISTINCT FROM OLD.role
       OR NEW.account_status IS DISTINCT FROM OLD.account_status THEN
        NEW.access_verified := FALSE;
    END IF;
    RETURN NEW;
END;
$access_verify_account$;

DROP TRIGGER IF EXISTS trg_user_access_verification_account ON user_accounts;
CREATE TRIGGER trg_user_access_verification_account
BEFORE UPDATE OF role,account_status ON user_accounts
FOR EACH ROW EXECUTE FUNCTION invalidate_user_access_verification_on_account_change();

DROP TRIGGER IF EXISTS trg_user_access_verification_reply_admins ON reply_admins;
CREATE TRIGGER trg_user_access_verification_reply_admins
AFTER INSERT OR UPDATE OR DELETE ON reply_admins
FOR EACH ROW EXECUTE FUNCTION invalidate_user_access_verification();

DROP TRIGGER IF EXISTS trg_user_access_verification_legacy_access ON access_users;
CREATE TRIGGER trg_user_access_verification_legacy_access
AFTER INSERT OR UPDATE OR DELETE ON access_users
FOR EACH ROW EXECUTE FUNCTION invalidate_user_access_verification();

INSERT INTO user_accounts(telegram_id,role,account_status,created_at,updated_at)
SELECT telegram_id,
 CASE WHEN role IN ('admin','super_admin') THEN role ELSE 'user' END,
 CASE WHEN active THEN 'active' ELSE 'suspended' END,
 COALESCE(updated_at,NOW()), COALESCE(updated_at,NOW())
FROM access_users
ON CONFLICT(telegram_id) DO NOTHING;

-- Preserve accounts that were previously granted administrator access through
-- the dedicated admin table, even when they have no legacy access_users row.
INSERT INTO user_accounts(telegram_id, role, account_status)
SELECT telegram_id, 'admin', 'active'
FROM reply_admins
WHERE active=TRUE
ON CONFLICT (telegram_id) DO UPDATE SET
    role=CASE
        WHEN user_accounts.role='super_admin' THEN 'super_admin'
        ELSE 'admin'
    END;

INSERT INTO bot_settings(key,value)
VALUES('beta_daily_generation_limit','20')
ON CONFLICT(key) DO NOTHING;


-- Stable opaque Noyra User IDs; existing rows are safely backfilled.
ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS user_id TEXT;
UPDATE user_accounts
SET user_id = 'N-' || upper(substr(md5(
    random()::text || clock_timestamp()::text || telegram_id::text
), 1, 8))
WHERE user_id IS NULL OR user_id LIKE 'NYR-%';
ALTER TABLE user_accounts
ALTER COLUMN user_id SET DEFAULT (
    'N-' || upper(substr(md5(random()::text || clock_timestamp()::text), 1, 8))
);
ALTER TABLE user_accounts ALTER COLUMN user_id SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_accounts_user_id ON user_accounts(user_id);


-- Noyra credit wallet. Append-only ledger with globally unique references.
CREATE TABLE IF NOT EXISTS credit_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    amount BIGINT NOT NULL CHECK (amount <> 0),
    entry_type TEXT NOT NULL CHECK (entry_type IN ('credit','debit','adjustment')),
    reference TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_credit_ledger_user_created
ON credit_ledger(telegram_id, created_at DESC);
INSERT INTO bot_settings(key,value) VALUES('payment_mode_enabled','false') ON CONFLICT(key) DO NOTHING;
INSERT INTO bot_settings(key,value) VALUES('credits_per_reply','1') ON CONFLICT(key) DO NOTHING;
INSERT INTO bot_settings(key,value) VALUES('credits_per_usd','1000') ON CONFLICT(key) DO NOTHING;

-- EVM payment infrastructure. Private keys are encrypted before persistence.
CREATE TABLE IF NOT EXISTS payment_methods (
    id BIGSERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    network_name TEXT NOT NULL,
    chain_id BIGINT NOT NULL,
    rpc_url TEXT NOT NULL,
    explorer_url TEXT NOT NULL,
    token_symbol TEXT NOT NULL,
    token_address TEXT NOT NULL,
    token_decimals SMALLINT NOT NULL CHECK (token_decimals BETWEEN 0 AND 36),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    is_custom BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(chain_id, token_address)
);
CREATE TABLE IF NOT EXISTS user_payment_wallets (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    address TEXT NOT NULL UNIQUE,
    encrypted_private_key TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- New permanent wallet generations. The original table remains the legacy
-- archive so old payment intents can always resolve their exact address.
CREATE TABLE IF NOT EXISTS user_payment_wallet_generations (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK (generation > 0),
    address TEXT NOT NULL UNIQUE,
    encrypted_private_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','retired')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(telegram_id,generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_payment_wallet_generation_active
ON user_payment_wallet_generations(telegram_id)
WHERE status='active';

-- Idempotency marker for the one-time, transactional Fernet key rotation.
CREATE TABLE IF NOT EXISTS wallet_encryption_rotation (
    id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    completed_at TIMESTAMPTZ,
    reencrypted_wallets INTEGER NOT NULL DEFAULT 0,
    locked_wallets INTEGER NOT NULL DEFAULT 0,
    key_fingerprint TEXT
);
ALTER TABLE wallet_encryption_rotation
ADD COLUMN IF NOT EXISTS key_fingerprint TEXT;
-- One-time Super Admin wallet-key audit and encrypted-backup delivery marker.
CREATE TABLE IF NOT EXISTS wallet_key_audit_once (
    id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    completed_at TIMESTAMPTZ,
    executed_by BIGINT,
    result JSONB
);
INSERT INTO wallet_key_audit_once(id) VALUES(TRUE) ON CONFLICT(id) DO NOTHING;
CREATE TABLE IF NOT EXISTS payment_intents (
    id UUID PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    payment_method_id BIGINT NOT NULL REFERENCES payment_methods(id),
    deposit_address TEXT NOT NULL,
    credits BIGINT NOT NULL CHECK (credits > 0),
    expected_amount NUMERIC(38,18) NOT NULL CHECK (expected_amount > 0),
    token_symbol TEXT NOT NULL,
    token_decimals SMALLINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending','verifying','paid','sweeping','completed','expired','failed')),
    checkout_active BOOLEAN NOT NULL DEFAULT TRUE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_payment_intents_user_created
ON payment_intents(telegram_id, created_at DESC);
ALTER TABLE payment_intents
ADD COLUMN IF NOT EXISTS checkout_active BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE payment_intents
ADD COLUMN IF NOT EXISTS credit_price_usd NUMERIC(20,10),
ADD COLUMN IF NOT EXISTS credit_purchase_whitelisted BOOLEAN NOT NULL DEFAULT FALSE;
-- Verified payments may finish sweeping while the user starts a fresh checkout.
-- Serialize this one-time index migration across simultaneous app startups.
DO $wallet_index$
DECLARE current_index_definition TEXT;
BEGIN
    PERFORM pg_advisory_xact_lock(781204612);
    IF to_regclass('uq_active_payment_intent_user_method') IS NOT NULL THEN
        SELECT pg_get_indexdef(to_regclass('uq_active_payment_intent_user_method'))
        INTO current_index_definition;
        IF current_index_definition NOT ILIKE '%checkout_active%' THEN
            DROP INDEX uq_active_payment_intent_user_method;
        END IF;
    END IF;
    IF to_regclass('uq_active_payment_intent_user_method') IS NULL THEN
        EXECUTE 'CREATE UNIQUE INDEX uq_active_payment_intent_user_method
                 ON payment_intents(telegram_id,payment_method_id)
                 WHERE status IN (''pending'',''verifying'') AND checkout_active=TRUE';
    END IF;
END $wallet_index$;
CREATE TABLE IF NOT EXISTS payments (
    id BIGSERIAL PRIMARY KEY,
    intent_id UUID NOT NULL UNIQUE REFERENCES payment_intents(id),
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id),
    payment_method_id BIGINT NOT NULL REFERENCES payment_methods(id),
    tx_hash TEXT NOT NULL UNIQUE,
    sender_address TEXT NOT NULL,
    recipient_address TEXT NOT NULL,
    amount NUMERIC(38,18) NOT NULL,
    block_number BIGINT NOT NULL,
    confirmations INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'verified'
      CHECK (status IN ('verified','sweep_pending','swept','sweep_failed')),
    sweep_tx_hash TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_payments_user_created
ON payments(telegram_id, created_at DESC);

ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_status_check;
ALTER TABLE payments ADD CONSTRAINT payments_status_check
CHECK (status IN ('verified','sweep_pending','sweeping','swept','sweep_failed'));
ALTER TABLE payment_intents ADD COLUMN IF NOT EXISTS credits_per_usd BIGINT NOT NULL DEFAULT 1000;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS credited_credits BIGINT NOT NULL DEFAULT 0;
INSERT INTO bot_settings(key,value) VALUES('payment_checkout_ready','false') ON CONFLICT(key) DO NOTHING;

-- Launch cohort and referral attribution. Existing accounts are pre-seeded so
-- only accounts created after this migration can claim launch rewards.
CREATE TABLE IF NOT EXISTS user_onboarding (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    referred_by BIGINT REFERENCES user_accounts(telegram_id) ON DELETE SET NULL,
    signup_bonus BIGINT NOT NULL DEFAULT 0 CHECK (signup_bonus >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (referred_by IS NULL OR referred_by <> telegram_id)
);
INSERT INTO user_onboarding(telegram_id)
SELECT telegram_id FROM user_accounts
ON CONFLICT(telegram_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS launch_reward_state (
    id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    next_position BIGINT NOT NULL DEFAULT 1 CHECK (next_position >= 1)
);
INSERT INTO launch_reward_state(id,next_position) VALUES(TRUE,1)
ON CONFLICT(id) DO NOTHING;

CREATE TABLE IF NOT EXISTS launch_reward_claims (
    position BIGINT PRIMARY KEY,
    telegram_id BIGINT NOT NULL UNIQUE REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_user_onboarding_referrer
ON user_onboarding(referred_by);

-- Accumulate fractional referral commissions across purchases so the lifetime
-- credited amount remains exactly 5% rounded down, rather than rounding each
-- small purchase independently.
CREATE TABLE IF NOT EXISTS referral_commission_state (
    referrer_telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    referred_telegram_id BIGINT NOT NULL UNIQUE REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    purchased_credits BIGINT NOT NULL DEFAULT 0 CHECK (purchased_credits >= 0),
    credited_commission BIGINT NOT NULL DEFAULT 0 CHECK (credited_commission >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(referrer_telegram_id,referred_telegram_id)
);
ALTER TABLE referral_commission_state
ADD COLUMN IF NOT EXISTS commission_percent INTEGER NOT NULL DEFAULT 5
CHECK (commission_percent IN (0,5,15));

-- Normalize legacy elevated-role referral rates to 5%.
-- Super-admin referrals remain at 0%.
ALTER TABLE referral_commission_state
DROP CONSTRAINT IF EXISTS referral_commission_state_commission_percent_check;

-- Normalize legacy 25% rows before enforcing the new allowed rates.
UPDATE referral_commission_state
SET commission_percent=5,updated_at=NOW()
WHERE commission_percent=25;

ALTER TABLE referral_commission_state
ADD CONSTRAINT referral_commission_state_commission_percent_check
CHECK (commission_percent IN (0,5,15));

-- Correct Emkay's previously credited 25% commission to the new 15% rate.
-- Use a single idempotent CTE so the wallet debit and ledger record happen together.
WITH correction AS (
    INSERT INTO credit_ledger(
        telegram_id,amount,entry_type,reference,description,metadata
    )
    SELECT
        6720634884,-500,'adjustment',
        'referral-commission-rate-correction:6720634884:7005253210:2026-12-06',
        'Correct referral commission from 25% to 15%',
        '{"referred_telegram_id":7005253210,"purchase_credits":5000,"old_commission":1250,"correct_commission":750,"reversed_credits":500}'::jsonb
    WHERE EXISTS (
        SELECT 1 FROM referral_commission_state
        WHERE referrer_telegram_id=6720634884
          AND referred_telegram_id=7005253210
          AND purchased_credits=5000
          AND credited_commission=1250
          AND commission_percent=15
    )
    AND EXISTS (
        SELECT 1 FROM credit_ledger
        WHERE telegram_id=6720634884
          AND amount=1250
          AND entry_type='credit'
          AND reference='referral-purchase:admin-purchase:8740738306:7005253210:663b9922d8e548e99ec09d37579f8de6'
    )
    AND NOT EXISTS (
        SELECT 1 FROM credit_ledger
        WHERE reference='referral-commission-rate-correction:6720634884:7005253210:2026-12-06'
    )
    RETURNING telegram_id,amount
)
UPDATE credit_accounts ca
SET balance=ca.balance+correction.amount,updated_at=NOW()
FROM correction
WHERE ca.telegram_id=correction.telegram_id;

UPDATE referral_commission_state
SET credited_commission=750,commission_percent=15,updated_at=NOW()
WHERE referrer_telegram_id=6720634884
  AND referred_telegram_id=7005253210
  AND purchased_credits=5000
  AND credited_commission=1250
  AND commission_percent=15
  AND EXISTS (
      SELECT 1 FROM credit_ledger
      WHERE reference='referral-commission-rate-correction:6720634884:7005253210:2026-12-06'
  );

-- All non-owner referral commission rates are now 5%, including legacy admin rates.
-- Existing credited wallet rewards are preserved; only future accrual uses the new rate.
UPDATE referral_commission_state
SET commission_percent=5,updated_at=NOW()
WHERE commission_percent=15;

-- Daily free credits are separate from the permanent purchased / gifted wallet.
CREATE TABLE IF NOT EXISTS daily_credit_allowances (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    allowance_date DATE NOT NULL,
    remaining BIGINT NOT NULL DEFAULT 5 CHECK (remaining BETWEEN 0 AND 5),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE daily_credit_allowances DROP CONSTRAINT IF EXISTS daily_credit_allowances_remaining_check;
-- Regular users use 5, Admins use 200, and active subscribers use their plan allowance.
-- Keep this startup migration aligned with subscriptions.ensure_schema(), which also
-- enforces the 1,000-credit ceiling. A lower limit makes existing subscriber rows
-- violate the constraint before subscriptions.ensure_schema() can run.
ALTER TABLE daily_credit_allowances ADD CONSTRAINT daily_credit_allowances_remaining_check CHECK (remaining BETWEEN 0 AND 1000);
UPDATE daily_credit_allowances d SET remaining=200
WHERE d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
AND EXISTS (SELECT 1 FROM user_accounts u WHERE u.telegram_id=d.telegram_id AND u.role='admin');
ALTER TABLE creator_profiles ADD COLUMN IF NOT EXISTS reply_mode TEXT NOT NULL DEFAULT 'basic'
CHECK (reply_mode IN ('basic','custom','plus','ultra'));
ALTER TABLE creator_profiles ADD COLUMN IF NOT EXISTS reply_mode_selected BOOLEAN NOT NULL DEFAULT FALSE;

-- UTC is the canonical application/database timezone.
ALTER TABLE credit_accounts
ADD COLUMN IF NOT EXISTS giftable_balance BIGINT NOT NULL DEFAULT 0
CHECK (giftable_balance >= 0);

-- Dedicated spendable balance for genuine Purchased Credits (P•C).
-- Only bot-verified payments and Super Admin P•C grants qualify.
ALTER TABLE credit_accounts
ADD COLUMN IF NOT EXISTS purchased_balance BIGINT NOT NULL DEFAULT 0
CHECK (purchased_balance >= 0);

CREATE OR REPLACE FUNCTION maintain_purchased_credit_balance()
RETURNS trigger
LANGUAGE plpgsql
AS $pc$
DECLARE
    source_name TEXT;
    delta BIGINT := 0;
    wallet_used BIGINT := 0;
BEGIN
    source_name := COALESCE(NEW.metadata->>'source','');
    IF NEW.entry_type = 'credit' AND NEW.amount > 0 THEN
        -- P•C sources: verified payments, Super Admin P•C grants,
        -- and P•C returned by an X Views refund or a user-gift claim/reversal.
        -- Campaign/referral/admin G•C bonuses are intentionally excluded.
        IF NEW.reference LIKE 'payment:%' OR source_name = 'admin_purchase'
           OR source_name IN ('x_views_refund','x_likes_refund','x_repost_refund','x_bookmarks_refund')
           OR NEW.reference LIKE 'gift-claim:%' THEN
            delta := NEW.amount;
        ELSIF NEW.reference LIKE 'gift-reverse:%' THEN
            delta := GREATEST(0, COALESCE((NEW.metadata->>'purchased_credits_restored')::BIGINT,0));
        END IF;
    ELSIF NEW.entry_type = 'debit' AND NEW.amount < 0 THEN
        IF source_name IN ('admin_transferability_adjustment','signup_trial_expiry','legacy_bonus_expiry') THEN
            delta := 0;
        ELSIF NEW.metadata ? 'purchased_credits_used' THEN
            delta := -GREATEST(0, COALESCE((NEW.metadata->>'purchased_credits_used')::BIGINT,0));
        ELSIF source_name IN ('x_views_order','admin_adjustment')
              OR NEW.reference LIKE 'admin-credit-deduct:%'
              OR NEW.reference LIKE 'gift-send:%' THEN
            delta := NEW.amount;
        ELSIF NEW.metadata ? 'daily_credits_used' OR NEW.metadata ? 'trial_credits_used' THEN
            wallet_used := GREATEST(
                0,
                -NEW.amount
                - COALESCE((NEW.metadata->>'daily_credits_used')::BIGINT,0)
                - COALESCE((NEW.metadata->>'trial_credits_used')::BIGINT,0)
            );
            delta := -wallet_used;
        ELSE
            -- Unknown legacy wallet debits are treated conservatively.
            delta := NEW.amount;
        END IF;
    END IF;

    IF delta <> 0 THEN
        INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,updated_at)
        VALUES(NEW.telegram_id,0,GREATEST(0,delta),NOW())
        ON CONFLICT(telegram_id) DO UPDATE
        SET purchased_balance=GREATEST(0,credit_accounts.purchased_balance+delta),
            updated_at=NOW();
    END IF;
    RETURN NEW;
END;
$pc$;

DROP TRIGGER IF EXISTS trg_credit_ledger_purchased_balance ON credit_ledger;
CREATE TRIGGER trg_credit_ledger_purchased_balance
AFTER INSERT ON credit_ledger
FOR EACH ROW EXECUTE FUNCTION maintain_purchased_credit_balance();

-- Record the one-time reclassification without changing total wallet balances.
CREATE TABLE IF NOT EXISTS credit_pool_migration_audit (
    telegram_id BIGINT PRIMARY KEY,
    balance_before BIGINT NOT NULL,
    paid_before BIGINT NOT NULL,
    paid_after BIGINT NOT NULL,
    bonus_after BIGINT NOT NULL,
    migrated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

WITH derived AS (
    SELECT ca.telegram_id,
           LEAST(
               GREATEST(COALESCE(ca.balance,0),0),
               GREATEST(0,COALESCE(SUM(
                   CASE
                       WHEN cl.entry_type='credit' AND cl.amount>0
                            AND (cl.reference LIKE 'payment:%'
                                 OR cl.metadata->>'source'='admin_purchase'
                                 OR cl.reference LIKE 'gift-claim:%')
                           THEN cl.amount
                       WHEN cl.entry_type='credit' AND cl.amount>0
                            AND cl.metadata->>'source'='x_views_refund'
                           THEN cl.amount
                       WHEN cl.entry_type='credit' AND cl.amount>0
                            AND cl.reference LIKE 'gift-reverse:%'
                           THEN GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_restored')::BIGINT,0))
                       WHEN cl.entry_type='debit' AND cl.amount<0
                            AND cl.metadata->>'source' IN ('admin_transferability_adjustment','signup_trial_expiry','legacy_bonus_expiry')
                           THEN 0
                       WHEN cl.entry_type='debit' AND cl.amount<0
                            AND cl.metadata ? 'purchased_credits_used'
                           THEN -GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_used')::BIGINT,0))
                       WHEN cl.entry_type='debit' AND cl.amount<0
                            AND (cl.metadata->>'source' IN ('x_views_order','admin_adjustment')
                                 OR cl.reference LIKE 'admin-credit-deduct:%'
                                 OR cl.reference LIKE 'gift-send:%')
                           THEN cl.amount
                       WHEN cl.entry_type='debit' AND cl.amount<0
                            AND (cl.metadata ? 'daily_credits_used' OR cl.metadata ? 'trial_credits_used')
                           THEN -GREATEST(
                               0,
                               -cl.amount
                               -COALESCE((cl.metadata->>'daily_credits_used')::BIGINT,0)
                               -COALESCE((cl.metadata->>'trial_credits_used')::BIGINT,0)
                           )
                       WHEN cl.entry_type='debit' AND cl.amount<0
                           THEN cl.amount
                       ELSE 0
                   END
               ),0))
           ) AS paid_after
    FROM credit_accounts ca
    LEFT JOIN credit_ledger cl ON cl.telegram_id=ca.telegram_id
    GROUP BY ca.telegram_id,ca.balance
)
INSERT INTO credit_pool_migration_audit(
    telegram_id,balance_before,paid_before,paid_after,bonus_after
)
SELECT ca.telegram_id,COALESCE(ca.balance,0),COALESCE(ca.purchased_balance,0),
       derived.paid_after,GREATEST(0,COALESCE(ca.balance,0)-derived.paid_after)
FROM credit_accounts ca
JOIN derived ON derived.telegram_id=ca.telegram_id
ON CONFLICT(telegram_id) DO NOTHING;

-- P•C is reconstructed from verified payment/admin-P•C credits, gift claims,
-- refunds and the paid portion of debits. All other credit sources remain G•C.
-- The total balance is deliberately not modified.
UPDATE credit_accounts ca
SET purchased_balance = LEAST(
    GREATEST(COALESCE(ca.balance,0),0),
    GREATEST(0, COALESCE(ca.purchased_balance,0), COALESCE((SELECT paid_after FROM credit_pool_migration_audit WHERE telegram_id=ca.telegram_id),0), COALESCE((
        SELECT SUM(
            CASE
                WHEN cl.entry_type='credit' AND cl.amount>0
                     AND (cl.reference LIKE 'payment:%'
                          OR cl.metadata->>'source'='admin_purchase'
                          OR cl.reference LIKE 'gift-claim:%')
                    THEN cl.amount
                WHEN cl.entry_type='credit' AND cl.amount>0
                     AND cl.metadata->>'source'='x_views_refund'
                    THEN cl.amount
                WHEN cl.entry_type='credit' AND cl.amount>0
                     AND cl.reference LIKE 'gift-reverse:%'
                    THEN GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_restored')::BIGINT,0))
                WHEN cl.entry_type='debit' AND cl.amount<0
                     AND cl.metadata->>'source' IN ('admin_transferability_adjustment','signup_trial_expiry','legacy_bonus_expiry')
                    THEN 0
                WHEN cl.entry_type='debit' AND cl.amount<0
                     AND cl.metadata ? 'purchased_credits_used'
                    THEN -GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_used')::BIGINT,0))
                WHEN cl.entry_type='debit' AND cl.amount<0
                     AND (cl.metadata->>'source' IN ('x_views_order','admin_adjustment')
                          OR cl.reference LIKE 'admin-credit-deduct:%'
                          OR cl.reference LIKE 'gift-send:%')
                    THEN cl.amount
                WHEN cl.entry_type='debit' AND cl.amount<0
                     AND (cl.metadata ? 'daily_credits_used' OR cl.metadata ? 'trial_credits_used')
                    THEN -GREATEST(
                        0,
                        -cl.amount
                        -COALESCE((cl.metadata->>'daily_credits_used')::BIGINT,0)
                        -COALESCE((cl.metadata->>'trial_credits_used')::BIGINT,0)
                    )
                WHEN cl.entry_type='debit' AND cl.amount<0
                    THEN cl.amount
                ELSE 0
            END
        )
        FROM credit_ledger cl
        WHERE cl.telegram_id=ca.telegram_id
    ),0))
);

-- Cohort-wide paid-credit recovery. Rebuild remaining P•C from the
-- migration baseline + paid inflows - P•C debits. Never use the stored
-- purchased_balance as evidence: it is the derived value being repaired.
-- Payment tables are fallback evidence for paid inflows whose ledger row is
-- missing; GREATEST compares mirrored payment evidence instead of adding it.
-- This changes classification only; total wallet balances and ledger stay intact.
-- Run once under a transaction-scoped advisory lock so parallel app replicas
-- cannot apply an old startup snapshot after a concurrent purchase.
DO $credit_pool_recovery$
BEGIN
    PERFORM pg_advisory_xact_lock(88210420261221);
    IF NOT EXISTS (SELECT 1 FROM bot_settings WHERE key='credit_pool_net_recovery_v2') THEN
        WITH paid_evidence AS (
    SELECT
        ca.telegram_id,
        COALESCE(a.paid_after,0) AS paid_baseline,
        COALESCE((
            SELECT SUM(
                CASE
                    WHEN cl.reference LIKE 'gift-reverse:%'
                        THEN GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_restored')::BIGINT,0))
                    ELSE cl.amount
                END
            )
            FROM credit_ledger cl
            WHERE cl.telegram_id=ca.telegram_id
              AND cl.created_at > COALESCE(a.migrated_at,'-infinity'::timestamptz)
              AND cl.entry_type='credit' AND cl.amount>0
              AND (
                  cl.metadata->>'source'='admin_purchase'
                  OR cl.reference LIKE 'gift-claim:%'
                  OR cl.reference LIKE 'gift-reverse:%'
                  OR cl.metadata->>'source' IN (
                      'x_views_refund','x_bookmarks_refund',
                      'x_repost_refund','x_likes_refund'
                  )
              )
        ),0) AS other_paid_credits,
        COALESCE((
            SELECT SUM(cl.amount)
            FROM credit_ledger cl
            WHERE cl.telegram_id=ca.telegram_id
              AND cl.created_at > COALESCE(a.migrated_at,'-infinity'::timestamptz)
              AND cl.entry_type='credit' AND cl.amount>0
              AND cl.reference LIKE 'payment:%'
        ),0) AS ledger_payment_credits,
        COALESCE((
            SELECT SUM(GREATEST(0,p.credited_credits))
            FROM payments p
            WHERE p.telegram_id=ca.telegram_id
              AND p.status IN ('verified','sweep_pending','sweeping','swept')
              AND p.created_at > COALESCE(a.migrated_at,'-infinity'::timestamptz)
        ),0)
        + COALESCE((
            SELECT SUM(GREATEST(0,pt.credits))
            FROM paystack_transactions pt
            WHERE pt.telegram_id=ca.telegram_id
              AND pt.purpose='credits' AND pt.status='paid'
              AND COALESCE(pt.paid_at,pt.created_at) > COALESCE(a.migrated_at,'-infinity'::timestamptz)
        ),0)
        + COALESCE((
            SELECT SUM(GREATEST(0,ve.credited_credits))
            FROM volboo_payment_events ve
            WHERE ve.telegram_id=ca.telegram_id
              AND ve.status='processed'
              AND COALESCE(ve.processed_at,ve.received_at) > COALESCE(a.migrated_at,'-infinity'::timestamptz)
        ),0) AS external_payment_credits,
        COALESCE((
            SELECT SUM(
                CASE
                    WHEN cl.entry_type<>'debit' OR cl.amount>=0 THEN 0
                    WHEN cl.metadata->>'source' IN (
                        'admin_transferability_adjustment',
                        'signup_trial_expiry',
                        'legacy_bonus_expiry'
                    ) THEN 0
                    WHEN cl.metadata ? 'purchased_credits_used'
                        THEN -GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_used')::BIGINT,0))
                    WHEN cl.metadata ? 'daily_credits_used'
                         OR cl.metadata ? 'trial_credits_used'
                        THEN LEAST(
                            0,
                            cl.amount
                            + COALESCE((cl.metadata->>'daily_credits_used')::BIGINT,0)
                            + COALESCE((cl.metadata->>'trial_credits_used')::BIGINT,0)
                        )
                    ELSE cl.amount
                END
            )
            FROM credit_ledger cl
            WHERE cl.telegram_id=ca.telegram_id
              AND cl.created_at > COALESCE(a.migrated_at,'-infinity'::timestamptz)
        ),0) AS paid_debit_delta
    FROM credit_accounts ca
    LEFT JOIN credit_pool_migration_audit a ON a.telegram_id=ca.telegram_id
)
UPDATE credit_accounts ca
SET purchased_balance = LEAST(
    GREATEST(COALESCE(ca.balance,0),0),
    GREATEST(
        0,
        pe.paid_baseline
        + pe.other_paid_credits
        + GREATEST(pe.ledger_payment_credits,pe.external_payment_credits)
        + pe.paid_debit_delta
    )
)
FROM paid_evidence pe
WHERE ca.telegram_id=pe.telegram_id;

        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('credit_pool_net_recovery_v2','done',NOW())
        ON CONFLICT(key) DO UPDATE SET value='done',updated_at=NOW();
    END IF;
END
$credit_pool_recovery$;

-- giftable_balance is a subset of P•C, never G•C. Rebuild it from the
-- append-only ledger on every startup so historical campaign bonuses cannot
-- remain giftable after this migration. Existing manual lock/unlock entries
-- are represented by admin_transferability_adjustment ledger rows.
UPDATE credit_accounts ca
SET giftable_balance = LEAST(
    GREATEST(0,COALESCE(ca.purchased_balance,0)),
    GREATEST(0,COALESCE((
        SELECT SUM(
            CASE
                WHEN cl.amount > 0 AND (
                    (cl.reference LIKE 'payment:%'
                     AND COALESCE((cl.metadata->>'credit_purchase_whitelisted')::BOOLEAN,FALSE)=FALSE)
                    OR cl.metadata->>'source' IN ('admin_purchase','user_gift')
                    OR cl.reference LIKE 'gift-claim:%'
                    OR cl.reference LIKE 'gift-reverse:%'
                ) THEN cl.amount
                WHEN cl.amount > 0 AND cl.metadata->>'source'='x_views_refund' THEN
                    COALESCE(
                        (cl.metadata->>'giftable_credits_restored')::BIGINT,
                        (SELECT (debit.metadata->>'giftable_credits_used')::BIGINT
                         FROM credit_ledger debit
                         WHERE debit.reference='xviews:' || COALESCE(cl.metadata->>'order_id','')
                         LIMIT 1),
                        0
                    )
                WHEN cl.metadata->>'source'='admin_transferability_adjustment' THEN cl.amount
                WHEN cl.amount < 0 THEN
                    -COALESCE(
                        (cl.metadata->>'giftable_credits_used')::BIGINT,
                        (cl.metadata->>'giftable_credits_removed')::BIGINT,
                        0
                    )
                ELSE 0
            END
        )
        FROM credit_ledger cl
        WHERE cl.telegram_id=ca.telegram_id
    ),0))
)
WHERE ca.telegram_id IS NOT NULL;

-- Restore the pre-migration paid-credit snapshot when legacy ledger rows are
-- incomplete. The audit snapshot was captured before the first reclassification
-- and is a trusted source of existing P•C; current wallet balance remains the cap.
UPDATE credit_accounts ca
SET giftable_balance=LEAST(
    GREATEST(0,COALESCE(ca.purchased_balance,0)),
    GREATEST(
        GREATEST(0,COALESCE(ca.giftable_balance,0)),
        COALESCE((
            SELECT GREATEST(0,a.paid_before + COALESCE((
                SELECT SUM(cl.amount)
                FROM credit_ledger cl
                WHERE cl.telegram_id=ca.telegram_id
                  AND cl.metadata->>'source'='admin_transferability_adjustment'
            ),0))
            FROM credit_pool_migration_audit a
            WHERE a.telegram_id=ca.telegram_id
        ),0)
    )
)
WHERE ca.telegram_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM credit_ledger special
      WHERE special.telegram_id=ca.telegram_id
        AND special.metadata->>'credit_purchase_whitelisted'='true'
  );

-- P•C is giftable by default. Earlier reconciliation could recover a user's
-- remaining P•C from verified Paystack/Volboo payment records even when the
-- corresponding legacy purchase ledger rows were missing. In that case the
-- purchased_balance was correct but giftable_balance stayed at zero.
-- Reconcile the giftable subset from the already-classified remaining P•C,
-- preserving explicit admin lock/unlock adjustments. This does not touch the
-- total wallet balance, does not restore spent credits, and cannot make G•C
-- giftable because purchased_balance is the upper bound.
UPDATE credit_accounts ca
SET giftable_balance = LEAST(
    GREATEST(0,COALESCE(ca.purchased_balance,0)),
    GREATEST(
        GREATEST(0,COALESCE(ca.giftable_balance,0)),
        GREATEST(
            0,
            COALESCE(ca.purchased_balance,0) + COALESCE((
                SELECT SUM(cl.amount)
                FROM credit_ledger cl
                WHERE cl.telegram_id=ca.telegram_id
                  AND cl.metadata->>'source'='admin_transferability_adjustment'
            ),0)
        )
    )
)
WHERE ca.telegram_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM credit_ledger special
      WHERE special.telegram_id=ca.telegram_id
        AND special.metadata->>'credit_purchase_whitelisted'='true'
  );

-- The wallet migration is balance-preserving: legacy signup/referral/admin
-- bonuses remain as G•C instead of being expired during this deployment.
INSERT INTO bot_settings(key,value,updated_at)
VALUES('signup_trial_legacy_expiry_v1','done',NOW())
ON CONFLICT(key) DO UPDATE SET value='done',updated_at=NOW();
INSERT INTO bot_settings(key,value,updated_at)
VALUES('legacy_referral_admin_gift_expiry_v1','done',NOW())
ON CONFLICT(key) DO UPDATE SET value='done',updated_at=NOW();

-- Provider incident controls persist across workers and Railway restarts.
INSERT INTO bot_settings(key,value) VALUES('provider_generation_paused','false')
ON CONFLICT(key) DO NOTHING;
INSERT INTO bot_settings(key,value) VALUES('provider_generation_pause_reason','')
ON CONFLICT(key) DO NOTHING;

CREATE TABLE IF NOT EXISTS credit_gifts (
    id UUID PRIMARY KEY,
    sender_telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id),
    recipient_telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id),
    amount BIGINT NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending','claimed','reversed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ,
    CHECK (sender_telegram_id <> recipient_telegram_id)
);
CREATE INDEX IF NOT EXISTS ix_credit_gifts_sender_created
ON credit_gifts(sender_telegram_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_credit_gifts_recipient_created
ON credit_gifts(recipient_telegram_id, created_at DESC);

-- Per-call provider usage, including candidates rejected by quality checks.
CREATE TABLE IF NOT EXISTS provider_usage_events (
    id BIGSERIAL PRIMARY KEY,
    request_id TEXT NOT NULL,
    telegram_id BIGINT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    request_type TEXT NOT NULL CHECK (request_type IN ('generation','judge')),
    mode TEXT NOT NULL DEFAULT 'basic',
    input_tokens BIGINT,
    output_tokens BIGINT,
    total_tokens BIGINT,
    estimated_cost_usd NUMERIC(20,10),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE provider_usage_events ADD COLUMN IF NOT EXISTS cache_hit_input_tokens BIGINT;
ALTER TABLE provider_usage_events ADD COLUMN IF NOT EXISTS cache_miss_input_tokens BIGINT;
CREATE INDEX IF NOT EXISTS ix_provider_usage_created ON provider_usage_events(created_at DESC);
CREATE INDEX IF NOT EXISTS ix_provider_usage_model_created ON provider_usage_events(provider,model,created_at DESC);
CREATE INDEX IF NOT EXISTS ix_provider_usage_user_created ON provider_usage_events(telegram_id,created_at DESC);

-- Persistent Noyra support tickets; Telegram notification history is not authoritative.
CREATE TABLE IF NOT EXISTS support_tickets (
    id BIGSERIAL PRIMARY KEY,
    ticket_code TEXT UNIQUE,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT,
    issue TEXT NOT NULL,
    close_reason TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','replied','closed')),
    last_replied_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Existing databases need the expanded status constraint too.
ALTER TABLE support_tickets DROP CONSTRAINT IF EXISTS support_tickets_status_check;
ALTER TABLE support_tickets ADD CONSTRAINT support_tickets_status_check
CHECK (status IN ('open','replied','closed'));
ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS close_reason TEXT;

CREATE INDEX IF NOT EXISTS ix_support_tickets_user_created ON support_tickets(telegram_id,created_at DESC);
CREATE INDEX IF NOT EXISTS ix_support_tickets_status_created ON support_tickets(status,created_at DESC);

CREATE TABLE IF NOT EXISTS support_ticket_replies (
    id BIGSERIAL PRIMARY KEY,
    ticket_id BIGINT NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
    admin_telegram_id BIGINT NOT NULL,
    reply_text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_support_ticket_replies_ticket ON support_ticket_replies(ticket_id,created_at ASC);

-- Per-user randomized notification schedules and idempotent broadcast deliveries.
CREATE TABLE IF NOT EXISTS notification_schedules (
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    notification_type TEXT NOT NULL CHECK (notification_type IN ('daily_recap','comeback','mode_discovery','views_total_recap','views_daily_recap')),
    period_key TEXT NOT NULL,
    scheduled_at TIMESTAMPTZ NOT NULL,
    sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(telegram_id,notification_type,period_key)
);
CREATE INDEX IF NOT EXISTS ix_notification_schedules_due
ON notification_schedules(scheduled_at) WHERE sent_at IS NULL;

-- Extend randomized schedules for independent X Views recap notifications.
-- This runs after CREATE TABLE so fresh and existing databases both migrate safely.
ALTER TABLE notification_schedules DROP CONSTRAINT IF EXISTS notification_schedules_notification_type_check;
ALTER TABLE notification_schedules ADD CONSTRAINT notification_schedules_notification_type_check
    CHECK (notification_type IN ('daily_recap','comeback','mode_discovery','views_total_recap','views_daily_recap'));

CREATE TABLE IF NOT EXISTS notification_deliveries (
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    notification_type TEXT NOT NULL,
    period_key TEXT NOT NULL,
    sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(telegram_id,notification_type,period_key)
);

-- Keep a durable mapping of each manual broadcast copy so Super Admins can
-- inspect and delete the most recent broadcast from recipient chats.
CREATE TABLE IF NOT EXISTS admin_broadcast_runs (
    id BIGSERIAL PRIMARY KEY,
    initiated_by BIGINT NOT NULL,
    source_chat_id BIGINT NOT NULL,
    source_message_id BIGINT NOT NULL,
    recipient_count INTEGER NOT NULL DEFAULT 0,
    delivered_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_admin_broadcast_runs_created
ON admin_broadcast_runs(created_at DESC);

CREATE TABLE IF NOT EXISTS admin_broadcast_deliveries (
    broadcast_id BIGINT NOT NULL REFERENCES admin_broadcast_runs(id) ON DELETE CASCADE,
    recipient_telegram_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    deleted_at TIMESTAMPTZ,
    delete_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(broadcast_id,recipient_telegram_id)
);
CREATE INDEX IF NOT EXISTS ix_admin_broadcast_deliveries_pending
ON admin_broadcast_deliveries(broadcast_id,deleted_at);


-- Blocked-user privacy cleanup. Store only a one-way fingerprint so the same
-- Telegram account cannot be reintroduced into future broadcast cohorts.
CREATE TABLE IF NOT EXISTS blocked_user_fingerprints (
    fingerprint TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    blocked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Recovery requests keep only the identity details voluntarily resubmitted by
-- a blocked user. Approval removes the fingerprint but never restores old data.
CREATE TABLE IF NOT EXISTS blocked_user_recovery_requests (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT 'Unknown',
    username TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected')),
    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reviewed_at TIMESTAMPTZ,
    reviewed_by BIGINT
);
CREATE INDEX IF NOT EXISTS ix_blocked_user_recovery_pending
    ON blocked_user_recovery_requests(status, requested_at DESC);


-- Preserve accounting evidence while severing the deleted account identity.
ALTER TABLE credit_ledger ALTER COLUMN telegram_id DROP NOT NULL;
ALTER TABLE credit_ledger DROP CONSTRAINT IF EXISTS credit_ledger_telegram_id_fkey;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_telegram_id_fkey
    FOREIGN KEY (telegram_id) REFERENCES user_accounts(telegram_id) ON DELETE SET NULL;

ALTER TABLE payment_intents ALTER COLUMN telegram_id DROP NOT NULL;
ALTER TABLE payment_intents DROP CONSTRAINT IF EXISTS payment_intents_telegram_id_fkey;
ALTER TABLE payment_intents ADD CONSTRAINT payment_intents_telegram_id_fkey
    FOREIGN KEY (telegram_id) REFERENCES user_accounts(telegram_id) ON DELETE SET NULL;

ALTER TABLE payments ALTER COLUMN telegram_id DROP NOT NULL;
ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_telegram_id_fkey;
ALTER TABLE payments ADD CONSTRAINT payments_telegram_id_fkey
    FOREIGN KEY (telegram_id) REFERENCES user_accounts(telegram_id) ON DELETE SET NULL;

-- Keep credit-gift accounting rows while removing both account identities.
ALTER TABLE credit_gifts ALTER COLUMN sender_telegram_id DROP NOT NULL;
ALTER TABLE credit_gifts ALTER COLUMN recipient_telegram_id DROP NOT NULL;
ALTER TABLE credit_gifts DROP CONSTRAINT IF EXISTS credit_gifts_sender_telegram_id_fkey;
ALTER TABLE credit_gifts DROP CONSTRAINT IF EXISTS credit_gifts_recipient_telegram_id_fkey;
ALTER TABLE credit_gifts ADD CONSTRAINT credit_gifts_sender_telegram_id_fkey
    FOREIGN KEY (sender_telegram_id) REFERENCES user_accounts(telegram_id) ON DELETE SET NULL;
ALTER TABLE credit_gifts ADD CONSTRAINT credit_gifts_recipient_telegram_id_fkey
    FOREIGN KEY (recipient_telegram_id) REFERENCES user_accounts(telegram_id) ON DELETE SET NULL;

-- Signup trial credits are isolated from permanent purchases, referrals and gifts.
CREATE TABLE IF NOT EXISTS trial_credit_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
    expires_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_trial_credit_accounts_expiry
ON trial_credit_accounts(expires_at) WHERE balance > 0;


-- Encrypted multi-account Telegram Raid Reader credentials and sessions.
CREATE TABLE IF NOT EXISTS raid_reader_accounts (
    id BIGSERIAL PRIMARY KEY,
    label TEXT NOT NULL,
    phone TEXT NOT NULL,
    encrypted_api_id TEXT NOT NULL,
    encrypted_api_hash TEXT NOT NULL,
    encrypted_session TEXT NOT NULL,
    reader_telegram_id BIGINT,
    owner_telegram_id BIGINT,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    status TEXT NOT NULL DEFAULT 'disconnected'
        CHECK (status IN ('disconnected','connecting','connected','error','unauthorized')),
    last_error TEXT,
    last_seen_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_raid_reader_accounts_enabled
ON raid_reader_accounts(enabled, id);

ALTER TABLE raid_reader_accounts
    ADD COLUMN IF NOT EXISTS reader_telegram_id BIGINT;
ALTER TABLE raid_reader_accounts
    ADD COLUMN IF NOT EXISTS owner_telegram_id BIGINT;


-- One-time, user-bound invitations for self-service Raid Reader linking.
CREATE TABLE IF NOT EXISTS raid_reader_invites (
    token TEXT PRIMARY KEY,
    invited_telegram_id BIGINT NOT NULL,
    invited_by BIGINT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_raid_reader_invites_target
ON raid_reader_invites(invited_telegram_id, expires_at DESC);

-- POI image pool populated from historical and live Telegram group photos.
CREATE TABLE IF NOT EXISTS raid_reader_poi_images (
    id BIGSERIAL PRIMARY KEY,
    source_chat_id BIGINT NOT NULL,
    source_message_id BIGINT NOT NULL,
    image_bytes BYTEA NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'image/jpeg',
    reserved_at TIMESTAMPTZ,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(source_chat_id, source_message_id)
);
CREATE INDEX IF NOT EXISTS ix_raid_reader_poi_images_available
ON raid_reader_poi_images(id) WHERE consumed_at IS NULL;

CREATE TABLE IF NOT EXISTS raid_reader_poi_backfill (
    chat_id BIGINT PRIMARY KEY,
    backfill_complete BOOLEAN NOT NULL DEFAULT FALSE,
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- Volboo permanent Naira accounts and idempotent verified collections.
-- Customer X Views orders and provider reconciliation.
CREATE TABLE IF NOT EXISTS x_views_orders (
    id UUID PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    post_url TEXT NOT NULL,
    quantity BIGINT NOT NULL CHECK (quantity >= 100),
    credits BIGINT NOT NULL CHECK (credits > 0),
    x_views_bonus_credits_used BIGINT NOT NULL DEFAULT 0 CHECK (x_views_bonus_credits_used >= 0),
    provider TEXT,
    provider_order_id TEXT,
    status TEXT NOT NULL DEFAULT 'submitting',
    provider_response JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE x_views_orders
ADD COLUMN IF NOT EXISTS x_views_bonus_credits_used BIGINT NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS x_views_bonus_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    bonus_credits BIGINT NOT NULL DEFAULT 20 CHECK (bonus_credits >= 0),
    remaining_credits BIGINT NOT NULL DEFAULT 20 CHECK (remaining_credits >= 0),
    awarded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '14 days'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (remaining_credits <= bonus_credits)
);
CREATE TABLE IF NOT EXISTS x_views_bonus_campaigns (
    campaign_id TEXT PRIMARY KEY,
    campaign_name TEXT NOT NULL,
    credits_per_user BIGINT NOT NULL CHECK (credits_per_user > 0),
    duration_days INTEGER NOT NULL CHECK (duration_days BETWEEN 1 AND 90),
    awarded_by BIGINT,
    recipients_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS x_views_bonus_grants (
    campaign_id TEXT NOT NULL REFERENCES x_views_bonus_campaigns(campaign_id) ON DELETE CASCADE,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    bonus_credits BIGINT NOT NULL CHECK (bonus_credits > 0),
    remaining_credits BIGINT NOT NULL CHECK (remaining_credits >= 0),
    awarded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(campaign_id,telegram_id),
    CHECK (remaining_credits <= bonus_credits)
);
CREATE INDEX IF NOT EXISTS ix_x_views_bonus_grants_user_expiry
ON x_views_bonus_grants(telegram_id,expires_at) WHERE remaining_credits > 0;
ALTER TABLE x_views_orders
ADD COLUMN IF NOT EXISTS x_views_bonus_allocation JSONB NOT NULL DEFAULT '[]'::jsonb;

-- Slow Drip delivery is one customer order with a durable hidden batch schedule.
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_type TEXT NOT NULL DEFAULT 'quick';
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_duration_seconds BIGINT;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_started_at TIMESTAMPTZ;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_deadline_at TIMESTAMPTZ;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_finish_by TIMESTAMPTZ;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_next_batch_at TIMESTAMPTZ;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS delivery_state JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS completion_notified_at TIMESTAMPTZ;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS order_chat_id BIGINT;
ALTER TABLE x_views_orders ADD COLUMN IF NOT EXISTS order_message_id BIGINT;
CREATE INDEX IF NOT EXISTS ix_x_views_orders_slow_delivery
ON x_views_orders(status,delivery_next_batch_at)
WHERE delivery_type='slow' AND status IN ('pending','processing','in_progress','checking');


-- Preserve each user's existing launch bonus as its own 14-day grant.
INSERT INTO x_views_bonus_campaigns(campaign_id,campaign_name,credits_per_user,duration_days,recipients_count)
VALUES('launch_20261207','Launch X Views Bonus',20,14,
       (SELECT COUNT(*) FROM x_views_bonus_accounts))
ON CONFLICT(campaign_id) DO NOTHING;
INSERT INTO x_views_bonus_grants(campaign_id,telegram_id,bonus_credits,remaining_credits,awarded_at,expires_at)
SELECT 'launch_20261207',telegram_id,bonus_credits,remaining_credits,awarded_at,expires_at
FROM x_views_bonus_accounts
ON CONFLICT(campaign_id,telegram_id) DO NOTHING;

CREATE INDEX IF NOT EXISTS ix_x_views_bonus_expiry
ON x_views_bonus_accounts(expires_at) WHERE remaining_credits > 0;

CREATE INDEX IF NOT EXISTS ix_x_views_orders_user_created
ON x_views_orders(telegram_id, created_at DESC);

CREATE TABLE IF NOT EXISTS volboo_config (
    id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    encrypted_config TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS volboo_virtual_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    client_reference TEXT NOT NULL UNIQUE,
    vol_reference TEXT NOT NULL UNIQUE,
    account_name TEXT NOT NULL,
    account_number TEXT NOT NULL UNIQUE,
    bank_name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS volboo_payment_events (
    transaction_reference TEXT PRIMARY KEY,
    account_reference TEXT NOT NULL,
    payload JSONB NOT NULL,
    verified_payload JSONB,
    telegram_id BIGINT REFERENCES user_accounts(telegram_id) ON DELETE SET NULL,
    amount_ngn NUMERIC(20,2),
    credited_credits BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending','processing','processed','failed')),
    error_message TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_volboo_events_status_received
ON volboo_payment_events(status,received_at);
ALTER TABLE volboo_payment_events ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE volboo_payment_events
ADD COLUMN IF NOT EXISTS credit_purchase_whitelisted BOOLEAN;



-- One-time Noyra feedback campaign. Existing accounts are eligible immediately;
-- accounts created after rollout become eligible after ten days.
INSERT INTO bot_settings(key,value,updated_at)
VALUES('feedback_campaign_started_at',NOW()::text,NOW())
ON CONFLICT(key) DO NOTHING;

CREATE TABLE IF NOT EXISTS feedback_prompt_state (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    last_prompt_at TIMESTAMPTZ,
    remind_at TIMESTAMPTZ,
    submitted_at TIMESTAMPTZ,
    opted_out_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE feedback_prompt_state
ADD COLUMN IF NOT EXISTS opted_out_at TIMESTAMPTZ;

-- Move outstanding legacy seven-day reminders onto the daily 10:00 UTC schedule.
UPDATE feedback_prompt_state
SET remind_at=(
    CASE
        WHEN (date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '10 hours') AT TIME ZONE 'UTC' > NOW()
        THEN (date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '10 hours') AT TIME ZONE 'UTC'
        ELSE (date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day' + INTERVAL '10 hours') AT TIME ZONE 'UTC'
    END
),updated_at=NOW()
WHERE submitted_at IS NULL AND opted_out_at IS NULL
  AND (remind_at IS NULL OR remind_at > NOW()+INTERVAL '1 day');

CREATE INDEX IF NOT EXISTS ix_feedback_prompt_due
ON feedback_prompt_state(remind_at) WHERE submitted_at IS NULL AND opted_out_at IS NULL;

CREATE TABLE IF NOT EXISTS feedback_campaign_existing_users (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO feedback_campaign_existing_users(telegram_id)
SELECT ua.telegram_id
FROM user_accounts ua
CROSS JOIN (
    SELECT value::timestamptz AS started_at
    FROM bot_settings WHERE key='feedback_campaign_started_at'
) campaign
WHERE ua.role='user' AND ua.account_status='active'
  AND ua.created_at < campaign.started_at
ON CONFLICT(telegram_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS user_feedback_submissions (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL UNIQUE REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    display_name TEXT,
    username TEXT,
    feedback_text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rewarded_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_feedback_submissions_created
ON user_feedback_submissions(created_at DESC);

-- One-time checkout reset is durable and notifications retry until delivered.
-- Historical payment intents remain pending/checkable; only their active slot is closed.
CREATE TABLE IF NOT EXISTS crypto_wallet_checkout_reset_state (
    reset_key TEXT PRIMARY KEY,
    completed_at TIMESTAMPTZ,
    deactivated_orders INTEGER NOT NULL DEFAULT 0,
    processing_orders INTEGER NOT NULL DEFAULT 0,
    unlinked_orders INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS crypto_wallet_reset_user_notices (
    telegram_id BIGINT PRIMARY KEY,
    sent_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS crypto_wallet_reset_admin_notices (
    telegram_id BIGINT PRIMARY KEY,
    sent_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One-time cleanup of the explicitly approved alt-account crypto test order.
CREATE TABLE IF NOT EXISTS crypto_test_order_cleanup_state (
    reset_key TEXT PRIMARY KEY,
    order_id UUID NOT NULL,
    telegram_id BIGINT NOT NULL,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS crypto_test_order_cleanup_user_notices (
    telegram_id BIGINT PRIMARY KEY,
    sent_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS crypto_test_order_cleanup_admin_notices (
    telegram_id BIGINT PRIMARY KEY,
    sent_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Feedback rewards are non-expiring X Views-only credits.
INSERT INTO x_views_bonus_campaigns(
    campaign_id,campaign_name,credits_per_user,duration_days,recipients_count
)
VALUES('feedback_reward_202612','Noyra Feedback Reward',50,90,0)
ON CONFLICT(campaign_id) DO NOTHING;


-- Gas deposit wallets are distinct from the wallets used for Credits Crypto Pay.
CREATE TABLE IF NOT EXISTS gas_payment_wallet_generations (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL,
    address TEXT NOT NULL UNIQUE,
    encrypted_private_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','retired')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(telegram_id,generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_gas_payment_wallet_active_user
ON gas_payment_wallet_generations(telegram_id) WHERE status='active';

ALTER TABLE payment_intents ADD COLUMN IF NOT EXISTS gas_amount_usd NUMERIC(20,8);
ALTER TABLE payment_intents ADD COLUMN IF NOT EXISTS gas_scan_from_block BIGINT;

-- Noyra Gas uses its own USD balance and immutable ledger. It never touches credits.
CREATE TABLE IF NOT EXISTS gas_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    balance_usd NUMERIC(20,8) NOT NULL DEFAULT 0 CHECK (balance_usd >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS gas_ledger (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    amount_usd NUMERIC(20,8) NOT NULL CHECK (amount_usd <> 0),
    balance_after_usd NUMERIC(20,8) NOT NULL CHECK (balance_after_usd >= 0),
    entry_type TEXT NOT NULL CHECK (entry_type IN ('crypto_deposit','naira_deposit','gas_purchase','refund','adjustment')),
    reference TEXT NOT NULL UNIQUE,
    source_payment_id BIGINT UNIQUE REFERENCES payments(id) ON DELETE RESTRICT,
    description TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_gas_ledger_user_created
ON gas_ledger(telegram_id, created_at DESC);

-- Testnet USD Gas is permanently isolated from live balances and ledger entries.
CREATE TABLE IF NOT EXISTS gas_test_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    balance_usd NUMERIC(20,8) NOT NULL DEFAULT 0 CHECK (balance_usd >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS gas_test_ledger (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    amount_usd NUMERIC(20,8) NOT NULL CHECK (amount_usd <> 0),
    balance_after_usd NUMERIC(20,8) NOT NULL CHECK (balance_after_usd >= 0),
    entry_type TEXT NOT NULL CHECK (entry_type IN ('gas_purchase','refund','adjustment')),
    reference TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_gas_test_ledger_user_created
ON gas_test_ledger(telegram_id, created_at DESC);


CREATE TABLE IF NOT EXISTS gas_purchase_quotes (
    id UUID PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    asset TEXT NOT NULL CHECK (asset IN ('ETH','BNB','POL','AVAX','CELO','XDAI','MNT','S','SOL','TON','TRX','SUI','APT','NEAR')),
    network TEXT NOT NULL,
    chain_id BIGINT,
    destination_address TEXT NOT NULL,
    wallet_address TEXT,
    explorer_url TEXT,
    requested_usd NUMERIC(20,8) NOT NULL CHECK (requested_usd > 0),
    service_fee_usd NUMERIC(20,8) NOT NULL CHECK (service_fee_usd >= 0),
    network_fee_usd NUMERIC(20,8) NOT NULL CHECK (network_fee_usd >= 0),
    total_debit_usd NUMERIC(20,8) NOT NULL CHECK (total_debit_usd > 0),
    market_price_usd NUMERIC(30,12) NOT NULL CHECK (market_price_usd > 0),
    native_amount NUMERIC(36,18) NOT NULL CHECK (native_amount > 0),
    native_network_fee NUMERIC(36,18) NOT NULL DEFAULT 0 CHECK (native_network_fee >= 0),
    gas_limit BIGINT,
    max_fee_per_gas NUMERIC(78,0),
    session_id UUID NOT NULL,
    session_expires_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'quoted'
        CHECK (status IN ('quoted','reserved','broadcast','completed','refunded','expired','failed')),
    tx_hash TEXT UNIQUE,
    encrypted_signed_tx TEXT,
    actual_network_fee_native NUMERIC(36,18),
    actual_network_fee_usd NUMERIC(20,8),
    actual_total_debit_usd NUMERIC(20,8),
    test_only BOOLEAN NOT NULL DEFAULT FALSE,
    reconcile_claimed_at TIMESTAMPTZ,
    buyer_notification_claimed_at TIMESTAMPTZ,
    buyer_notification_sent_at TIMESTAMPTZ,
    admin_notification_claimed_at TIMESTAMPTZ,
    admin_notification_sent_at TIMESTAMPTZ,
    failure_reason TEXT,
    quoted_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Keep quote assets aligned with every supported native EVM asset plus SOL and TON.
CREATE TABLE IF NOT EXISTS gas_network_readiness_audit (
    id BIGSERIAL PRIMARY KEY,
    network_key TEXT NOT NULL,
    environment TEXT NOT NULL CHECK (environment IN ('mainnet','testnet')),
    action TEXT NOT NULL,
    actor_id BIGINT,
    outcome TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_gas_network_readiness_audit_network
ON gas_network_readiness_audit(network_key, environment, created_at DESC);
ALTER TABLE gas_purchase_quotes DROP CONSTRAINT IF EXISTS gas_purchase_quotes_asset_check;
ALTER TABLE gas_purchase_quotes ADD CONSTRAINT gas_purchase_quotes_asset_check CHECK (asset IN ('ETH','BNB','POL','AVAX','CELO','XDAI','MNT','S','SOL','TON','TRX','SUI','APT','NEAR'));
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS wallet_address TEXT;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS actual_network_fee_native NUMERIC(36,18);
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS actual_network_fee_usd NUMERIC(20,8);
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS actual_total_debit_usd NUMERIC(20,8);
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS test_only BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS reconcile_claimed_at TIMESTAMPTZ;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS buyer_notification_claimed_at TIMESTAMPTZ;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS buyer_notification_sent_at TIMESTAMPTZ;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS admin_notification_claimed_at TIMESTAMPTZ;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS admin_notification_sent_at TIMESTAMPTZ;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS explorer_url TEXT;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS telegram_chat_id BIGINT;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS session_id UUID;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS session_expires_at TIMESTAMPTZ;
ALTER TABLE gas_purchase_quotes ADD COLUMN IF NOT EXISTS payment_reference TEXT;
ALTER TABLE gas_purchase_quotes DROP CONSTRAINT IF EXISTS gas_purchase_quotes_status_check;
ALTER TABLE gas_purchase_quotes ADD CONSTRAINT gas_purchase_quotes_status_check CHECK (status IN ('quoted','payment_pending','paid_reserved','reserved','broadcast','completed','refunded','expired','failed'));
UPDATE gas_purchase_quotes SET session_id=id WHERE session_id IS NULL;
UPDATE gas_purchase_quotes SET session_expires_at=expires_at WHERE session_expires_at IS NULL;
ALTER TABLE gas_purchase_quotes ALTER COLUMN session_id SET NOT NULL;
ALTER TABLE gas_purchase_quotes ALTER COLUMN session_expires_at SET NOT NULL;
CREATE INDEX IF NOT EXISTS ix_gas_purchase_quotes_session ON gas_purchase_quotes(session_id, status);
CREATE INDEX IF NOT EXISTS ix_gas_purchase_quotes_user_created
ON gas_purchase_quotes(telegram_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_gas_purchase_quotes_reconcile
ON gas_purchase_quotes(status, updated_at)
WHERE status IN ('reserved','broadcast');


-- Read-only wallet reconciliation. Daily/trial allowances are consumed before
-- wallet credits, but their debit amounts are recorded in credit_ledger.amount.
-- Add those allowance portions back when comparing the persistent wallet.
-- Keep allowance usage visible as separate audit metrics.
CREATE OR REPLACE VIEW credit_wallet_reconciliation AS
WITH ledger_totals AS (
    SELECT
        telegram_id,
        SUM(
            amount
            + CASE WHEN entry_type = 'debit' THEN
                COALESCE((metadata->>'daily_credits_used')::BIGINT, 0)
                + COALESCE((metadata->>'trial_credits_used')::BIGINT, 0)
              ELSE 0 END
        )::BIGINT AS wallet_ledger_net,
        SUM(COALESCE((metadata->>'daily_credits_used')::BIGINT, 0))::BIGINT
            AS daily_credits_used,
        SUM(COALESCE((metadata->>'trial_credits_used')::BIGINT, 0))::BIGINT
            AS trial_credits_used
    FROM credit_ledger
    GROUP BY telegram_id
)
SELECT
    ca.telegram_id,
    ca.balance AS wallet_balance,
    COALESCE(lt.wallet_ledger_net, 0)::BIGINT AS wallet_ledger_net,
    (ca.balance - COALESCE(lt.wallet_ledger_net, 0))::BIGINT AS difference,
    COALESCE(lt.daily_credits_used, 0)::BIGINT AS daily_credits_used,
    COALESCE(lt.trial_credits_used, 0)::BIGINT AS trial_credits_used,
    (ca.balance = COALESCE(lt.wallet_ledger_net, 0)) AS reconciled
FROM credit_accounts ca
LEFT JOIN ledger_totals lt ON lt.telegram_id = ca.telegram_id;


"""


async def connect(
    database_url: str,
    initialize_schema: bool = True,
    *,
    max_size: int = 10,
) -> asyncpg.Pool:
    global _pool

    if _pool is None:
        _pool = await asyncpg.create_pool(
            database_url,
            min_size=1,
            max_size=max(1, int(max_size)),
            command_timeout=30,
            # Avoid stale prepared-statement plans after Neon/Postgres schema
            # changes invalidate cached result descriptions on pooled sessions.
            statement_cache_size=0,
            server_settings={"timezone": "UTC"},
        )

        if initialize_schema:
            async with _pool.acquire() as conn:
                await conn.execute(SCHEMA)
                # The full idempotent migration batch has grown beyond the
                # normal 30-second query budget on the production Neon branch.
                # Give this startup-only operation more time without relaxing
                # command timeouts for ordinary application queries.
                await conn.execute(MIGRATIONS, timeout=180)

    return _pool


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError(
            "Database pool not initialized"
        )

    return _pool


async def close() -> None:
    global _pool

    if _pool is not None:
        await _pool.close()
        _pool = None