from __future__ import annotations

from pathlib import Path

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


def test_repo_url_default_is_actual_harness_repo_and_override_works(
    clean_secret_env, monkeypatch
):
    clean_secret_env.setenv("SIMHOURS_REGISTRATION_SECRET", REGISTRATION_SECRET)
    monkeypatch.delenv("HARNESS_REPO_URL", raising=False)
    assert (
        Settings(_env_file=None).repo_url
        == "https://github.com/yordi68/verified-delivery-harness"
    )
    monkeypatch.setenv(
        "HARNESS_REPO_URL", "https://github.com/example/custom-harness"
    )
    assert (
        Settings(_env_file=None).repo_url
        == "https://github.com/example/custom-harness"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        (" , , ", []),
        (
            "gpt-4o-mini, claude-3-5-haiku, ",
            ["gpt-4o-mini", "claude-3-5-haiku"],
        ),
        (
            '["model-a", " model-b ", "", "model-a"]',
            ["model-a", "model-b", "model-a"],
        ),
        ("single-model", ["single-model"]),
    ],
)
def test_models_list_parses_comma_json_and_empty(
    clean_secret_env, monkeypatch, raw, expected
):
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", REGISTRATION_SECRET)
    monkeypatch.setenv("HARNESS_MODELS", raw)
    settings = Settings(_env_file=None)
    assert settings.models_list == expected


def test_git_settings_token_is_repr_hidden_and_auto_create_defaults_true(
    clean_secret_env, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", REGISTRATION_SECRET)
    token = "ghp_test_secret_token_not_real"
    monkeypatch.setenv(
        "SIMHOURS_GIT_REMOTE", "https://github.com/yordi68/{product_id}.git"
    )
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", token)
    monkeypatch.delenv("SIMHOURS_GIT_AUTO_CREATE", raising=False)

    settings = Settings(_env_file=None)
    assert settings.git_remote == "https://github.com/yordi68/{product_id}.git"
    assert isinstance(settings.git_token, SecretStr)
    assert settings.git_token.get_secret_value() == token
    assert token not in repr(settings)
    assert token not in repr(settings.git_token)
    assert settings.git_auto_create is True

    monkeypatch.setenv("SIMHOURS_GIT_AUTO_CREATE", "false")
    assert Settings(_env_file=None).git_auto_create is False


def test_env_example_documents_actual_repo_and_new_settings():
    text = (Path(__file__).resolve().parents[2] / ".env.example").read_text(
        encoding="utf-8"
    )
    assert (
        "HARNESS_REPO_URL=https://github.com/yordi68/verified-delivery-harness"
        in text
    )
    assert "your-org" not in text
    for name in (
        "HARNESS_MODELS",
        "HARNESS_PUBLIC_URL",
        "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_GIT_TOKEN",
        "SIMHOURS_GIT_AUTO_CREATE",
    ):
        assert name in text
