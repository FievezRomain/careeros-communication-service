import argparse

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import (
    Column,
    Engine,
    ForeignKeyConstraint,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    inspect,
    select,
    text,
)

BASE = "0001_message_drafts"
HEAD = "0002_approved_delivery"
metadata = MetaData()
ledger = Table("communication_schema", MetaData(), Column("revision", String(80), primary_key=True))
message_versions = Table(
    "message_versions",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("draft_id", Uuid(), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("operation", String(12), nullable=False),
    Column("idempotency_key", String(128), nullable=False),
    Column("payload", Text(), nullable=False),
    UniqueConstraint("tenant_id", "account_id", "operation", "idempotency_key"),
)


message_approvals = Table(
    "message_approvals",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("draft_id", Uuid(), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("idempotency_key", String(128), nullable=False),
    Column("payload", Text(), nullable=False),
    ForeignKeyConstraint(
        ("tenant_id", "account_id", "draft_id", "version"),
        (
            "message_versions.tenant_id",
            "message_versions.account_id",
            "message_versions.draft_id",
            "message_versions.version",
        ),
    ),
    UniqueConstraint("tenant_id", "account_id", "idempotency_key"),
)
message_deliveries = Table(
    "message_deliveries",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("delivery_id", Uuid(), primary_key=True),
    Column("draft_id", Uuid(), nullable=False),
    Column("version", Integer, nullable=False),
    Column("in_app_message_id", Uuid(), nullable=True),
    Column("idempotency_key", String(128), nullable=False),
    Column("payload", Text(), nullable=False),
    ForeignKeyConstraint(
        ("tenant_id", "account_id", "draft_id", "version"),
        (
            "message_approvals.tenant_id",
            "message_approvals.account_id",
            "message_approvals.draft_id",
            "message_approvals.version",
        ),
    ),
    UniqueConstraint("tenant_id", "account_id", "draft_id", "version"),
    UniqueConstraint("tenant_id", "account_id", "idempotency_key"),
    UniqueConstraint("tenant_id", "account_id", "in_app_message_id"),
)


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", frozen=True, hide_input_in_errors=True
    )
    communication_database_url: SecretStr

    @field_validator("communication_database_url")
    @classmethod
    def postgres_url(cls, url: SecretStr) -> SecretStr:
        if not url.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("COMMUNICATION_DATABASE_URL must use PostgreSQL psycopg")
        return url


class SqlMigrations:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def apply_pending(self) -> None:
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(851290001)"))
            else:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            ledger.create(connection, checkfirst=True)
            revisions: tuple[str, ...] = tuple(connection.scalars(select(ledger.c.revision)))
            if not revisions:
                metadata.create_all(connection, checkfirst=False)
                connection.execute(ledger.insert().values(revision=HEAD))
            elif revisions == (BASE,):
                message_approvals.create(connection)
                message_deliveries.create(connection)
                connection.execute(ledger.update().values(revision=HEAD))
            elif revisions != (HEAD,):
                raise RuntimeError("unexpected communication schema revision")

    def verify(self) -> bool:
        with self._engine.connect() as connection:
            inspector = inspect(connection)
            return (
                inspector.has_table(ledger.name)
                and tuple(connection.scalars(select(ledger.c.revision))) == (HEAD,)
                and all(
                    inspector.has_table(table.name)
                    and {column["name"] for column in inspector.get_columns(table.name)}
                    == set(table.c.keys())
                    for table in metadata.tables.values()
                )
            )

    def downgrade(self, *, to_drafts: bool = False) -> None:
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(851290001)"))
            else:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            if not inspect(connection).has_table(ledger.name):
                return
            revisions: tuple[str, ...] = tuple(connection.scalars(select(ledger.c.revision)))
            if revisions == (HEAD,):
                message_deliveries.drop(connection)
                message_approvals.drop(connection)
                connection.execute(ledger.update().values(revision=BASE))
            elif revisions != (BASE,):
                raise RuntimeError("unexpected communication schema revision")
            if not to_drafts:
                message_versions.drop(connection)
                ledger.drop(connection)


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate the owned communication database")
    parser.add_argument("operation", choices=("upgrade", "downgrade"))
    parser.add_argument("--to-drafts", action="store_true")
    args = parser.parse_args()
    if args.to_drafts and args.operation != "downgrade":
        parser.error("--to-drafts requires downgrade")
    engine = create_engine(DatabaseSettings().communication_database_url.get_secret_value())
    try:
        migrations = SqlMigrations(engine)
        if args.operation == "upgrade":
            migrations.apply_pending()
            return int(not migrations.verify())
        migrations.downgrade(to_drafts=args.to_drafts)
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
