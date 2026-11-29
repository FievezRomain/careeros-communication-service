import logging
from datetime import UTC, datetime
from typing import Literal

import httpx2
import jwt
from fastapi import FastAPI
from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from sqlalchemy import create_engine

from careeros_communication.adapters.http import create_app
from careeros_communication.adapters.in_app import InAppDelivery
from careeros_communication.adapters.matching_events import HttpRecommendationEvents
from careeros_communication.adapters.oidc import OidcVerifier
from careeros_communication.adapters.postgresql.migrations.runner import (
    DatabaseSettings,
    SqlMigrations,
)
from careeros_communication.adapters.postgresql.store import SqlDrafts
from careeros_communication.application.delivery import Deliveries
from careeros_communication.application.drafts import Drafts
from careeros_communication.application.notification_sync import RecommendationNotifications
from careeros_communication.application.notifications import Notifications
from careeros_communication.application.startup import StartCommunication
from careeros_communication.application.telegram import TelegramLinks


class Settings(DatabaseSettings):
    oidc_issuer: AnyHttpUrl
    oidc_audience: str = Field(min_length=1)
    oidc_jwks_url: AnyHttpUrl
    matching_api_base_url: AnyHttpUrl | None = None
    telegram_link_signing_key: SecretStr | None = Field(default=None, min_length=32)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("oidc_issuer", "oidc_jwks_url", "matching_api_base_url")
    @classmethod
    def trusted_address(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is None:
            return None
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("service URLs cannot contain credentials, queries or fragments")
        if url.scheme != "https" and url.host not in {"localhost", "127.0.0.1", "[::1]"}:
            raise ValueError("service URLs require HTTPS outside local development")
        return url


def create() -> FastAPI:
    config = Settings()
    logger = logging.getLogger("careeros.communication")
    logger.setLevel(config.log_level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.propagate = False

    engine = create_engine(
        config.communication_database_url.get_secret_value(),
        pool_pre_ping=True,
        isolation_level="READ COMMITTED",
        hide_parameters=True,
    )
    identity = OidcVerifier(
        jwt.PyJWKClient(str(config.oidc_jwks_url), timeout=5),
        str(config.oidc_issuer).rstrip("/"),
        config.oidc_audience,
    )
    registry = SqlDrafts(engine)
    client = httpx2.Client(timeout=5, trust_env=False)
    matching = HttpRecommendationEvents(
        client, str(config.matching_api_base_url) if config.matching_api_base_url else None
    )

    def now() -> datetime:
        return datetime.now(UTC)

    def close() -> None:
        try:
            client.close()
        finally:
            engine.dispose()

    return create_app(
        Drafts(registry, now),
        StartCommunication(SqlMigrations(engine)),
        identity,
        close,
        deliveries=Deliveries(registry, InAppDelivery(), now),
        notifications=Notifications(registry, now),
        recommendation_notifications=RecommendationNotifications(registry, matching, now),
        telegram_links=TelegramLinks(registry, now, config.telegram_link_signing_key),
    )
