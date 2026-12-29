from __future__ import annotations

from typing import Annotated

from annotated_types import Ge, Gt
from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Seconds = Annotated[float, Gt(0)]


class Settings(BaseSettings):
    """Read from environment variables that start with HOOKLINE_."""

    model_config = SettingsConfigDict(env_prefix="HOOKLINE_", env_file=".env", extra="ignore")

    database_url: SecretStr
    #: Encrypts signing secrets in the database. Make one with `hookline new-key`.
    encryption_key: SecretStr
    #: Seconds to wait before attempts 2, 3, 4 and so on. After the last one the delivery is dead.
    retry_delays: list[Seconds] = [5, 30, 120, 600, 3600, 10_800, 28_800, 86_400]
    #: How long a receiver has to answer.
    timeout: Seconds = 15
    #: Deliveries one worker sends at the same time.
    concurrency: Annotated[int, Ge(1)] = 20
    #: Turn an endpoint off when it has failed for this long without one success.
    disable_after: Seconds = 5 * 86_400
    #: Events and other API calls each customer may make in a minute.
    requests_per_minute: Annotated[int, Ge(1)] = 600
    #: Only for local development. Lets endpoints point at your own network and use plain HTTP.
    allow_private_urls: bool = False
    max_payload_bytes: Annotated[int, Field(ge=1_024)] = 262_144

    @field_validator("encryption_key")
    @classmethod
    def _usable_key(cls, key: SecretStr) -> SecretStr:
        try:
            Fernet(key.get_secret_value())
        except ValueError as error:
            raise ValueError("not a valid key. Make one with: hookline new-key") from error
        return key
