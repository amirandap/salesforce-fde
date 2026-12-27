import os
from collections.abc import Mapping
from dataclasses import dataclass, field


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    domain: str
    client_id: str
    client_secret: str = field(repr=False)
    api_version: str = "66.0"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        required = ("SF_DOMAIN", "SF_CLIENT_ID", "SF_CLIENT_SECRET")
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise ConfigError(f"Missing environment variables: {', '.join(missing)}")
        domain = env["SF_DOMAIN"].rstrip("/")
        if not domain.startswith("https://"):
            raise ConfigError("SF_DOMAIN must start with https://")
        return cls(
            domain=domain,
            client_id=env["SF_CLIENT_ID"],
            client_secret=env["SF_CLIENT_SECRET"],
            api_version=env.get("SF_API_VERSION") or "66.0",
        )
