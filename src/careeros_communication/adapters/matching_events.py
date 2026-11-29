from uuid import UUID

import httpx2
from pydantic import SecretStr, ValidationError

from careeros_communication.application.drafts import Denied, DependencyUnavailable
from careeros_communication.application.notification_sync import PAGE_SIZE, RecommendationPage


class HttpRecommendationEvents:
    def __init__(self, client: httpx2.Client, origin: str | None) -> None:
        self._client = client
        self._origin = origin

    def page(self, bearer: SecretStr, correlation_id: UUID, offset: int) -> RecommendationPage:
        if self._origin is None:
            raise DependencyUnavailable
        try:
            response = self._client.get(
                f"{self._origin.rstrip('/')}/v1/internal/recommendation-events",
                params={"offset": offset, "limit": PAGE_SIZE},
                headers={
                    "Authorization": f"Bearer {bearer.get_secret_value()}",
                    "X-Correlation-ID": str(correlation_id),
                },
                follow_redirects=False,
            )
            if response.status_code in {401, 403}:
                raise Denied
            response.raise_for_status()
            return RecommendationPage.model_validate_json(response.content)
        except (httpx2.HTTPError, ValidationError):
            raise DependencyUnavailable from None
