# Credit Ledger Python Signer & RPC Client (Stage 3C.1.2C.3)

Matches Alembic migration `f9a0b1c2d3e8` (`billing_ledger.*` RPCs & HMAC verifier) byte-for-byte.

## A. Token Payload Structure & Canonical Serialization
Envelope: `v1.<key_id>.<payload_b64u>.<mac_b64u>` (no whitespace, unpadded RFC 4648 Base64URL, UTF-8 without NUL bytes).

- **Runtime (`aptlyst-billing-runtime`, 15 pipe-delimited fields):**
  `v1|<key_id>|aptlyst-billing-runtime|<op>|<org_uuid>|<acct_uuid>|<period_uuid>|<pool_b64u>|<amount_int>|<idem_b64u>|<exp_epoch>|<opt_task>|<provider_b64u>|<model_b64u>|<conv_ver_b64u>`
- **Admin (`aptlyst-billing-admin`, 14 fields):**
  `v1|<key_id>|aptlyst-billing-admin|<op>|<org_uuid>|<opt_acct_uuid>|<period_uuid>|<pool_b64u>|<opt_amount_int>|<idem_b64u>|<exp_epoch>|<opt_reverses_uuid>|<opt_reason_sha256>|<actor_user_uuid>`
- **Read (`aptlyst-billing-read`, 11 fields):**
  `v1|<key_id>|aptlyst-billing-read|<op>|<org_uuid>|<acct_uuid>|<period_uuid>|<pool_b64u>|<limit_int>|<offset_int>|<exp_epoch>`

SQL `NULL` encodes strictly as `-`. UUIDs are lowercase hyphenated strings. `reason_sha256` is lowercase hex SHA-256 of the exact UTF-8 reason.

## B. HMAC Algorithm & Key Handling
- HMAC-SHA256 over the UTF-8 pipe-delimited payload bytes (`hmac.new(secret_bytes, payload_bytes, hashlib.sha256).digest()`).
- Constant-time comparison via `hmac.compare_digest`.
- Three independent audience secrets (enforced by `HMACKeyring`).
- Keys mirror `billing_ledger.hmac_keys` (`active`, `rotating`, `revoked`; `not_before`, `expires_at`, `revoked_at`; min 32 bytes).
- Signing selects `active` keys only; verification accepts `active` or `rotating`.
- Fails closed when keyring configuration is missing or malformed; never logs secrets or complete tokens (`redact_token()`).

## C. Audiences & RPCs
- `aptlyst-billing-runtime` (`aptlyst_app`): `reserve_credits`, `consume_credits`, `release_credits`, `record_overrun`.
- `aptlyst-billing-admin` (`aptlyst_billing`): `provision_credit_account`, `grant_trial_credits`, `grant_renewal_credits`, `expire_credit_account`, `reverse_ledger_entry`.
- `aptlyst-billing-read` (`aptlyst_app` or `aptlyst_billing`): `list_credit_ledger_entries`, `list_credit_lifecycle_events`.

## D. Expiry Rules
- Matches PostgreSQL `clock_timestamp()` check: accept `(now - 5s) <= exp <= (now + 65s)`.
- Default signer TTL is `30s` (configurable `1..65s`). Fresh token minted on every retry attempt.

## E. Tenant Identity
- Every signing and RPC method requires `VerifiedTenantContext` (`membership_verified`, `system_billing`, or `chatbot_owner_verified`). Raw client-supplied organization UUIDs are rejected.

## F. Request & Response Schemas
- Strict frozen Pydantic v2 models: `CreditAccountRecord`, `CreditLedgerEntryRecord`, `CreditLifecycleEventRecord`.
- Malformed or missing RPC columns raise `CreditLedgerResponseError`.

## G. Error Classification & Retry Policy (A.15)
- Retryable: `40001`, `40P01`, and `IDEMPOTENCY_SNAPSHOT_RETRY` (full transaction rollback + retry, max 4 attempts).
- Full jitter backoff outside transactions/locks: `random(0, min(400, 25 * 2^(attempt-1)))` ms.
- Exhaustion raises `CreditLedgerTransientContentionError` (`TRANSIENT_DB_CONTENTION_EXHAUSTED`).
- Non-retryable mappings: `42501` → `CreditLedgerPermissionError`, `23514` → `CreditLedgerInvariantError`, `23505` → `CreditLedgerIdempotencyConflictError` **only** for exact approved idempotency constraints (otherwise `CreditLedgerUniqueViolationError`).

## H. Idempotency & Replay
- Every mutation requires an explicit `idempotency_key`; replays are resolved authoritatively in PostgreSQL.
- Public chatbot runtime integration is intentionally deferred to Stage 3C.1.2D.
