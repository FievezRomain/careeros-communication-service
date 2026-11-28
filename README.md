# CareerOS Communication Service

Create and preview versioned message drafts.

## Scope

- **Owns:** Message drafts, delivery attempts and provider references.
- **Inputs:** Authenticated draft commands.
- **Outputs:** Owned, immutable previews.
- **Dependencies:** identity and the Communication PostgreSQL database.

## Safety baseline

This public repository must never contain secrets, real resumes, real applications or personal data. External communication and application submission always require explicit user approval.

## Documentation

See [docs/overview.md](docs/overview.md) and the central [CareerOS workspace](https://github.com/FievezRomain/careeros-workspace).

## Local development

```powershell
uv sync --locked --all-groups
Copy-Item .env.example .env
uv run uvicorn careeros_communication.bootstrap:create --factory --no-access-log
```

Configure the dedicated PostgreSQL database and trusted OIDC issuer.
Run `uv run pytest` for local tests or set
`TEST_COMMUNICATION_DATABASE_URL` to an isolated PostgreSQL database
ending in `_test` to exercise the production storage adapter.

## License

Apache-2.0.