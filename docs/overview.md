# CareerOS Communication Service â€” service overview

## Responsibility

Own message drafts and enforce explicit approval for external delivery.

## Data ownership

Message drafts, delivery attempts and provider references.

## Interfaces

- Inputs: Authenticated draft commands.
- Outputs: Owned draft versions and previews.
- Dependencies: identity and the Communication PostgreSQL database.

## Contract rules

- APIs and events are versioned.
- Consumers must be idempotent where retries are possible.
- Correlation identifiers are propagated without logging sensitive payloads.
- Authorization and ownership are checked at the service boundary.

## V1 draft creation and preview

Send `POST /v1/message-drafts` with the `message` object and an
`Idempotency-Key`. The message contains `channel`, `recipients` and
`body`. Choose `in_app` or `telegram` as the intended channel.
Recipient references are distinct and visible in the preview.
The message text preserves line breaks and whitespace. The digest
covers the validated message JSON with compact separators, sorted
keys, UTF-8 encoding and the original recipient order.

Revise with `POST /v1/message-drafts/{draftId}/versions` and the
last `baseVersion`. A stale base returns `DRAFT_VERSION_CONFLICT`.
A repeated key with the same effective request returns its original
version and location. A changed request with the same key returns
`IDEMPOTENCY_KEY_REUSED`. Keys are retained with the corresponding
version and scoped by account, tenant and operation.

Both commands require `messages:drafts:write`. Read an exact version
at its returned `Location` with `messages:drafts:read`. The same
404 response covers absent and differently owned drafts. Previews
use `Cache-Control: no-store`. Logs carry only correlation and status.

Configure a service-owned `COMMUNICATION_DATABASE_URL` and the
`OIDC_ISSUER`, `OIDC_AUDIENCE` and `OIDC_JWKS_URL`. Startup applies
and verifies the PostgreSQL schema before readiness.

## V1 approval and in-app delivery

Approve the latest preview at
`POST /v1/message-drafts/{draftId}/versions/{version}/approval`.
Send `approved: true` and the exact `contentSha256`. This requires
`messages:drafts:approve` and an `Idempotency-Key`. The receipt identifies
the actor, digest and timestamp. Read it from the returned location.

Deliver at `POST /v1/message-drafts/{draftId}/versions/{version}/deliveries`
with `confirmed: true`, the `approvalId` and a delivery idempotency key.
This requires `messages:drafts:deliver`. The service checks the latest
version, owner and exact approval in the same transaction that records
the outcome. A repeated key returns the original receipt. A different
key cannot record a second delivery for the version.

The in-app adapter delivers to the authenticated owner's inbox when the
draft has channel `in_app` and exactly one recipient whose reference
equals the owner's account UUID. A delivered receipt gives an
`inAppMessageId`, readable at `/v1/in-app-messages/{messageId}`. Both
the receipt and the inbox item retain the exact message reference.

An unavailable channel or recipient yields a failed receipt with
`retrySafe: false`. An unavailable database returns 503 and can be
retried with the same key. Reads require `messages:drafts:read`.
Migration 0002 adds approvals and delivery records to the owned schema.
The `downgrade --to-drafts` command preserves draft versions and removes
approval and delivery records.

## V1 notification preferences and planning

`GET /v1/notification-preferences` uses `notifications:preferences:read`.
The defaults enable all three categories and in-app routing. Telegram
starts disabled. Default scheduling is immediate in UTC with no quiet hours.
`PUT` uses `notifications:preferences:write` and takes a full settings object
and `expectedRevision`. Enabling Telegram requires explicit
`confirmTelegramOptIn: true` and records the opt-in time.
An unchanged settings request preserves the current revision and receipt.
A stale request that would change settings returns 409.

Trusted internal consumers call `POST /v1/internal/notification-plans` with
`notifications:plans:write` on an owner-bound token. Supply the source event
UUID and occurrence time, category, related resource UUID and a stable
equivalence UUID. Equivalent events share the category, subject and
equivalence UUID. Events within fifteen minutes of a scheduled equivalent
are grouped, even when received out of order. The identical event ID and
candidate replay the original plan. A changed candidate for that ID is rejected.

Quiet hours follow the selected IANA time zone, including windows across
midnight. Scheduling uses the next valid local minute for a clock gap
and the later instant for a repeated minute. Daily digests share a stable
group ID for an owner and allowed delivery time. The planner returns only
scheduling metadata, which V1-052 uses to introduce notification delivery.

Before dispatch the consumer reads
`GET /v1/internal/notification-plans/{eventId}` with
`notifications:plans:read`. It returns the original plan and the current
allowed channels and time. Option changes suppress or defer pending plans.
Telegram additionally needs an active account link. Renewed Telegram consent
does not restore a plan created before that consent.

Migration 0003 adds preferences and opaque event receipts. These stay with
the owned Communication records for durable replay. The planner stores
no source documents, message text or contact details. Use
`downgrade --to-delivery` to remove the preference and plan tables while
preserving drafts, approvals and delivery receipts.

## Non-goals

This service does not absorb responsibilities owned by another CareerOS service. Cross-service workflows are coordinated through explicit contracts rather than shared databases.

## Security and privacy

Persist the minimum data required, record provenance, define retention, redact logs and use synthetic examples in this public repository.