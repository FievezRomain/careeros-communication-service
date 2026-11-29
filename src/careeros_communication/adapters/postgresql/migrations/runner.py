import argparse

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Engine,
    ForeignKeyConstraint,
    Index,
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
DELIVERY = "0002_approved_delivery"
PREFERENCES = "0003_notification_preferences"
HISTORY = "0004_notification_history"
HEAD = "0005_notification_delivery_attempts"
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


notification_preferences = Table(
    "notification_preferences",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("payload", Text(), nullable=False),
)
notification_plans = Table(
    "notification_plans",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("event_id", Uuid(), primary_key=True),
    Column("category", String(32), nullable=False),
    Column("subject_id", Uuid(), nullable=False),
    Column("equivalence_id", Uuid(), nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("scheduled", Boolean(), nullable=False),
    Column("payload", Text(), nullable=False),
    Index(
        "ix_notification_plans_equivalence",
        "tenant_id",
        "account_id",
        "category",
        "subject_id",
        "equivalence_id",
        "occurred_at",
    ),
)


telegram_link_challenges = Table(
    "telegram_link_challenges",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("update_id", BigInteger(), primary_key=True),
    Column("code_sha256", String(64), unique=True, nullable=False),
    Column("chat_id", BigInteger(), nullable=True),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("consumed", Boolean(), nullable=False),
    Index("ix_telegram_link_challenges_expiry", "expires_at"),
)
telegram_links = Table(
    "telegram_links",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("chat_id", BigInteger(), unique=True, nullable=False),
    Column("payload", Text(), nullable=False),
)
notification_history = Table(
    "notification_history",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("notification_id", Uuid(), primary_key=True),
    Column("available_at", DateTime(timezone=True), nullable=False),
    Column("request_id", Uuid(), nullable=True),
    Column("payload", Text(), nullable=False),
    Index(
        "ix_notification_history_available",
        "tenant_id",
        "account_id",
        "available_at",
        "notification_id",
    ),
    Index("ix_notification_history_request", "tenant_id", "account_id", "request_id"),
)
notification_sync_offsets = Table(
    "notification_sync_offsets",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("next_offset", BigInteger(), nullable=False),
)
notification_delivery_attempts = Table(
    "notification_delivery_attempts",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("request_id", Uuid(), primary_key=True),
    Column("attempt_number", Integer(), primary_key=True),
    Column("claim_id", Uuid(), nullable=False, unique=True),
    Column("payload", Text(), nullable=False),
)

CHANNEL_TABLES = (
    telegram_link_challenges,
    telegram_links,
    notification_history,
    notification_sync_offsets,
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
            elif revisions in {(BASE,), (DELIVERY,), (PREFERENCES,), (HISTORY,)}:
                if revisions == (BASE,):
                    message_approvals.create(connection)
                    message_deliveries.create(connection)
                if revisions in {(BASE,), (DELIVERY,)}:
                    notification_preferences.create(connection)
                    notification_plans.create(connection)
                if revisions != (HISTORY,):
                    for table in CHANNEL_TABLES:
                        table.create(connection)
                notification_delivery_attempts.create(connection)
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

    def downgrade(
        self,
        *,
        to_drafts: bool = False,
        to_delivery: bool = False,
        to_preferences: bool = False,
        to_history: bool = False,
    ) -> None:
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(851290001)"))
            else:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            if not inspect(connection).has_table(ledger.name):
                return
            revisions: tuple[str, ...] = tuple(connection.scalars(select(ledger.c.revision)))
            if revisions == (HEAD,):
                notification_delivery_attempts.drop(connection)
                connection.execute(ledger.update().values(revision=HISTORY))
                revisions = (HISTORY,)
            if to_history:
                if revisions != (HISTORY,):
                    raise RuntimeError("unexpected communication schema revision")
                return
            if revisions == (HISTORY,):
                for table in reversed(CHANNEL_TABLES):
                    table.drop(connection)
                connection.execute(ledger.update().values(revision=PREFERENCES))
                revisions = (PREFERENCES,)
            if to_preferences:
                if revisions != (PREFERENCES,):
                    raise RuntimeError("unexpected communication schema revision")
                return
            if revisions == (PREFERENCES,):
                notification_plans.drop(connection)
                notification_preferences.drop(connection)
                connection.execute(ledger.update().values(revision=DELIVERY))
                revisions = (DELIVERY,)
            if to_delivery and revisions == (DELIVERY,):
                return
            if revisions == (DELIVERY,):
                message_deliveries.drop(connection)
                message_approvals.drop(connection)
                connection.execute(ledger.update().values(revision=BASE))
            elif revisions != (BASE,) or to_delivery:
                raise RuntimeError("unexpected communication schema revision")
            if not to_drafts:
                message_versions.drop(connection)
                ledger.drop(connection)


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate the owned communication database")
    parser.add_argument("operation", choices=("upgrade", "downgrade"))
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--to-drafts", action="store_true")
    targets.add_argument("--to-delivery", action="store_true")
    targets.add_argument("--to-preferences", action="store_true")
    targets.add_argument("--to-history", action="store_true")
    args = parser.parse_args()
    if (
        args.to_drafts or args.to_delivery or args.to_preferences or args.to_history
    ) and args.operation != "downgrade":
        parser.error("a rollback target requires downgrade")
    engine = create_engine(DatabaseSettings().communication_database_url.get_secret_value())
    try:
        migrations = SqlMigrations(engine)
        if args.operation == "upgrade":
            migrations.apply_pending()
            return int(not migrations.verify())
        migrations.downgrade(
            to_drafts=args.to_drafts,
            to_delivery=args.to_delivery,
            to_preferences=args.to_preferences,
            to_history=args.to_history,
        )
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
