"""Application configuration, loaded from environment variables (and `.env`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the harness.

    Environment variable names follow the assignment's sandbox contract where
    one exists (`PORT`, `SIMHOURS_WORKDIR`, ...). Secrets are kept as
    ``SecretStr`` and registered with the redaction registry on load.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Front door
    port: int = Field(default=8000, validation_alias="PORT")
    host: str = Field(default="0.0.0.0", validation_alias="HOST")

    # Authentication: Standard Webhooks secret (`whsec_<base64>`) Sim Hours shows
    # once at harness registration; used to verify webhook signatures.
    # `SIMHOURS_SIGNING_SECRET` is accepted as an alias (current Sim Hours endpoint
    # UI wording); `SIMHOURS_REGISTRATION_SECRET` wins if both are set. Generic
    # lowercase `signing_secret` is an app run-scoped webhook secret, not front-door auth.
    registration_secret: SecretStr = Field(
        validation_alias=AliasChoices(
            "SIMHOURS_REGISTRATION_SECRET",
            "SIMHOURS_SIGNING_SECRET",
        )
    )
    signature_max_age_seconds: int = Field(default=300, validation_alias="SIGNATURE_MAX_AGE_SECONDS")

    # Identity advertised by `describe`
    harness_name: str = Field(default="forge", validation_alias="HARNESS_NAME")
    harness_version: str = Field(default="0.1.0", validation_alias="HARNESS_VERSION")
    repo_url: str = Field(
        default="https://github.com/yordi68/verified-delivery-harness",
        validation_alias="HARNESS_REPO_URL",
    )
    harness_models: str = Field(default="", validation_alias="HARNESS_MODELS")
    # Public HTTPS base URL where Sim Hours reaches this harness, used to build
    # per-product inbound webhook URLs (`<public_url>/hooks/<product_id>`).
    public_url: str = Field(
        default="https://forge.yautomations.com",
        validation_alias=AliasChoices("HARNESS_PUBLIC_URL", "PUBLIC_URL"),
    )

    # Writable workspace (sandbox contract: SIMHOURS_WORKDIR)
    workdir: Path = Field(default=Path("./var"), validation_alias="SIMHOURS_WORKDIR")

    # Runtime tuning
    delivery_timeout_seconds: float = Field(default=50.0, validation_alias="DELIVERY_TIMEOUT_SECONDS")
    product_startup_timeout_seconds: float = Field(
        default=15.0, validation_alias="PRODUCT_STARTUP_TIMEOUT_SECONDS"
    )
    product_health_timeout_seconds: float = Field(default=2.0, validation_alias="PRODUCT_HEALTH_TIMEOUT_SECONDS")
    world_call_timeout_seconds: float = Field(default=15.0, validation_alias="WORLD_CALL_TIMEOUT_SECONDS")
    world_retries: int = Field(default=12, validation_alias="WORLD_RETRIES")
    worker_poll_seconds: float = Field(default=0.25, validation_alias="WORKER_POLL_SECONDS")
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")

    # Placeholder product deployment
    product_host: str = Field(default="127.0.0.1", validation_alias="PRODUCT_HOST")
    product_port_min: int = Field(default=9200, validation_alias="PRODUCT_PORT_MIN")
    product_port_max: int = Field(default=9800, validation_alias="PRODUCT_PORT_MAX")

    # Model gateway (reserved for later sprints; read now so sandbox env is understood)
    model_openai_base_url: str | None = Field(
        default=None, validation_alias="SIMHOURS_MODEL_OPENAI_BASE_URL"
    )
    model_anthropic_base_url: str | None = Field(
        default=None, validation_alias="SIMHOURS_MODEL_ANTHROPIC_BASE_URL"
    )
    model_api_key: SecretStr | None = Field(default=None, validation_alias="SIMHOURS_MODEL_API_KEY")
    model_budget_usd: float | None = Field(default=None, validation_alias="SIMHOURS_BUDGET_USD")
    git_remote: str | None = Field(default=None, validation_alias="SIMHOURS_GIT_REMOTE")
    git_token: SecretStr | None = Field(default=None, validation_alias="SIMHOURS_GIT_TOKEN")
    git_auto_create: bool = Field(default=True, validation_alias="SIMHOURS_GIT_AUTO_CREATE")
    github_app_id: str | None = Field(default=None, validation_alias="SIMHOURS_GITHUB_APP_ID")
    github_app_installation_id: str | None = Field(
        default=None, validation_alias="SIMHOURS_GITHUB_APP_INSTALLATION_ID"
    )
    github_app_private_key_b64: SecretStr | None = Field(
        default=None, validation_alias="SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64"
    )
    github_app_private_key: SecretStr | None = Field(
        default=None, validation_alias="SIMHOURS_GITHUB_APP_PRIVATE_KEY"
    )
    github_app_private_key_path: str | None = Field(
        default=None, validation_alias="SIMHOURS_GITHUB_APP_PRIVATE_KEY_PATH"
    )

    @property
    def github_app_configured(self) -> bool:
        if not (self.github_app_id or "").strip():
            return False
        for field in (
            self.github_app_private_key_b64,
            self.github_app_private_key,
            self.github_app_private_key_path,
        ):
            if field is None:
                continue
            value = (
                field.get_secret_value()
                if isinstance(field, SecretStr)
                else str(field)
            )
            if value and value.strip():
                return True
        return False

    @property
    def models_list(self) -> list[str]:
        """Return model ids from ``HARNESS_MODELS`` (comma-separated or JSON array)."""
        raw = self.harness_models.strip()
        if not raw:
            return []
        items: Any = None
        if raw.startswith("["):
            try:
                items = json.loads(raw)
            except ValueError:
                items = None
        if not isinstance(items, list):
            items = raw.split(",")
        models: list[str] = []
        for item in items:
            if isinstance(item, str):
                name = item.strip()
                if name:
                    models.append(name)
        return models

    @property
    def data_dir(self) -> Path:
        return self.workdir.expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "harness.db"

    @property
    def ledger_dir(self) -> Path:
        return self.data_dir / "ledger"

    def webhook_url_for(self, product_id: str) -> str:
        """Return the public inbound webhook URL for ``product_id`` (or '')."""
        base = str(self.public_url or "").strip().rstrip("/")
        if not base.startswith("https://"):
            return ""
        return f"{base}/hooks/{product_id}"

    @property
    def conversations_dir(self) -> Path:
        return self.data_dir / "conversations"

    @property
    def deliveries_dir(self) -> Path:
        return self.data_dir / "deliveries"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def products_dir(self) -> Path:
        return self.data_dir / "products"

    @property
    def examiner_dir(self) -> Path:
        return self.data_dir / "examiner"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.ledger_dir,
            self.conversations_dir,
            self.deliveries_dir,
            self.reports_dir,
            self.logs_dir,
            self.products_dir,
            self.examiner_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
