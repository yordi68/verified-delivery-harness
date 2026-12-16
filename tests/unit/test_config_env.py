from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from harness.config import Settings

REGISTRATION_SECRET = "whsec_cHJpbWFyeS10ZXN0LXNlY3JldA=="
SIGNING_SECRET = "whsec_YWxpYXMtdGVzdC1zZWNyZXQ="

SECRET_ENV_VARS = (
    "SIMHOURS_REGISTRATION_SECRET",
    "SIMHOURS_SIGNING_SECRET",
    "signing_secret",
    "registration_secret",
)


@pytest.fixture
def clean_secret_env(monkeypatch):
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_signing_secret_alias_satisfies_registration_secret(clean_secret_env):
    clean_secret_env.setenv("SIMHOURS_SIGNING_SECRET", SIGNING_SECRET)
    settings = Settings(_env_file=None)
    assert isinstance(settings.registration_secret, SecretStr)
    assert settings.registration_secret.get_secret_value() == SIGNING_SECRET
    assert SIGNING_SECRET not in repr(settings.registration_secret)


def test_registration_secret_env_still_works(clean_secret_env):
    clean_secret_env.setenv("SIMHOURS_REGISTRATION_SECRET", REGISTRATION_SECRET)
    settings = Settings(_env_file=None)
    assert settings.registration_secret.get_secret_value() == REGISTRATION_SECRET


def test_registration_secret_wins_when_both_env_vars_set(clean_secret_env):
    clean_secret_env.setenv("SIMHOURS_REGISTRATION_SECRET", REGISTRATION_SECRET)
    clean_secret_env.setenv("SIMHOURS_SIGNING_SECRET", SIGNING_SECRET)
    settings = Settings(_env_file=None)
    assert settings.registration_secret.get_secret_value() == REGISTRATION_SECRET


def test_registration_secret_required_when_neither_env_var_set(clean_secret_env):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert any(
        "SIMHOURS_REGISTRATION_SECRET" in ".".join(str(part) for part in error["loc"])
        for error in exc.value.errors()
    )


def test_lowercase_signing_secret_does_not_satisfy_front_door_auth(clean_secret_env):
    clean_secret_env.setenv("signing_secret", SIGNING_SECRET)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_dotenv_accepts_both_secret_names(clean_secret_env, tmp_path):
    alias_file = tmp_path / "alias.env"
    alias_file.write_text(f"SIMHOURS_SIGNING_SECRET={SIGNING_SECRET}\n", encoding="utf-8")
    assert Settings(_env_file=alias_file).registration_secret.get_secret_value() == SIGNING_SECRET

    registration_file = tmp_path / "registration.env"
    registration_file.write_text(f"SIMHOURS_REGISTRATION_SECRET={REGISTRATION_SECRET}\n", encoding="utf-8")
    assert (
        Settings(_env_file=registration_file).registration_secret.get_secret_value() == REGISTRATION_SECRET
    )

    both_file = tmp_path / "both.env"
    both_file.write_text(
        f"SIMHOURS_REGISTRATION_SECRET={REGISTRATION_SECRET}\n"
        f"SIMHOURS_SIGNING_SECRET={SIGNING_SECRET}\n",
        encoding="utf-8",
    )
    assert Settings(_env_file=both_file).registration_secret.get_secret_value() == REGISTRATION_SECRET
