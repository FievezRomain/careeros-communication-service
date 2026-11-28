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

## Non-goals

This service does not absorb responsibilities owned by another CareerOS service. Cross-service workflows are coordinated through explicit contracts rather than shared databases.

## Security and privacy

Persist the minimum data required, record provenance, define retention, redact logs and use synthetic examples in this public repository.