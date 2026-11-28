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

## Non-goals

This service does not absorb responsibilities owned by another CareerOS service. Cross-service workflows are coordinated through explicit contracts rather than shared databases.

## Security and privacy

Persist the minimum data required, record provenance, define retention, redact logs and use synthetic examples in this public repository.