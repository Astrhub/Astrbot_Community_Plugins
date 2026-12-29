from pathlib import Path
from secrets import token_hex
from traceback import format_exception

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import load_settings
from app.schemas import GithubAppSetupConfig, SetupConfig

pytestmark = pytest.mark.unit


PUBLIC = {
    "enabled": True,
    "app_id": "12345",
    "slug": "market-test-app",
    "client_id": "Iv1.testclient",
    "callback_url": "https://market.example.com/callback",
}
OPTIONS = {
    "GITHUB_APP_ENABLED": "true",
    "GITHUB_APP_ID": PUBLIC["app_id"],
    "GITHUB_APP_SLUG": PUBLIC["slug"],
    "GITHUB_APP_CLIENT_ID": PUBLIC["client_id"],
    "GITHUB_APP_CALLBACK_URL": PUBLIC["callback_url"],
}
STATUS = {
    "configured": True,
    "client_secret_configured": True,
    "private_key_configured": True,
    "webhook_secret_configured": True,
}
ADMIN = {"username": "owner", "password": "local-test-password"}


@pytest.fixture
def deployment(tmp_path: Path) -> dict[str, str]:
    return {
        "APP_ENV_FILE": str(tmp_path / ".env"),
        "MARKET_STORAGE_MODE": "local",
        "LOCAL_DATA_PATH": str(tmp_path / "market.json"),
        "GITHUB_APP_CLIENT_SECRET": token_hex(),
        "GITHUB_APP_PRIVATE_KEY": token_hex(),
        "GITHUB_APP_WEBHOOK_SECRET": token_hex(),
    }


def test_deployment_credentials_and_readiness(deployment: dict[str, str], tmp_path: Path) -> None:
    key = "-----BEGIN PRIVATE KEY-----\nlocal-test-key\n-----END PRIVATE KEY-----\n"
    env = {**deployment, **OPTIONS, "GITHUB_APP_PRIVATE_KEY": key.replace("\n", "\\n")}
    settings = load_settings(env)
    assert settings.github_app_private_key == key
    assert settings.github_app_configured
    for field in ("id", "slug", "client_id", "client_secret", "private_key"):
        assert not settings.with_updates(**{f"github_app_{field}": ""}).github_app_configured
    assert settings.with_updates(
        github_app_enabled=False, github_app_callback_url="", github_app_webhook_secret=""
    ).github_app_configured
    assert all(
        value not in repr(settings)
        for value in (
            deployment["GITHUB_APP_CLIENT_SECRET"],
            deployment["GITHUB_APP_WEBHOOK_SECRET"],
            "local-test-key",
        )
    )

    env.pop("GITHUB_APP_PRIVATE_KEY")
    key_file = tmp_path / "app.pem"
    key_file.write_text(key, encoding="utf-8")
    env["GITHUB_APP_PRIVATE_KEY_PATH"] = str(key_file)
    assert load_settings(env).github_app_private_key == key
    misplaced = token_hex()
    env["GITHUB_APP_PRIVATE_KEY_PATH"] = str(tmp_path / misplaced)
    with pytest.raises(ValueError, match="Cannot read GITHUB_APP_PRIVATE_KEY_PATH") as caught:
        load_settings(env)
    assert misplaced not in "".join(format_exception(caught.value))


def test_only_public_fields_reach_settings_and_generated_env(deployment: dict[str, str]) -> None:

    app_secrets = {key for key in deployment if key.startswith("GITHUB_APP_")}
    settings = load_settings({**deployment, **OPTIONS})
    payload = SetupConfig.model_validate(
        {
            "admin": ADMIN,
            "github_app": PUBLIC,
            "postgres": {
                "host": "db",
                "database": "market",
                "username": "market",
                "password": "test",
            },
            "redis": {"host": "redis"},
        }
    )
    assert set(GithubAppSetupConfig.model_fields) == set(PUBLIC)
    assert {k for k in main.SYSTEM_OPTION_KEYS if k.startswith("GITHUB_APP_")} == set(OPTIONS)
    for config in (
        main.settings_config_values(settings),
        main.setup_env_values(payload, "postgresql://db/market", "redis://redis", "test-hash"),
        main.local_setup_env_values(settings, payload, "test-hash"),
        main.build_system_settings(settings, {}, include_secrets=True),
    ):
        assert (app_secrets | {"GITHUB_APP_PRIVATE_KEY_PATH"}).isdisjoint(config)
        assert all(deployment[key] not in str(config) for key in app_secrets)


def test_setup_admin_save_and_restart(deployment: dict[str, str], caplog) -> None:

    app = main.create_app(settings=load_settings(deployment))
    with TestClient(app) as client:
        initial = client.get("/v1/setup/status").json()["saved_setup"]["github_app"]
        assert not initial["enabled"] and not initial["configured"]
        assert initial["private_key_configured"]
        setup = client.post("/v1/setup", json={"admin": ADMIN, "github_app": PUBLIC})
        assert setup.status_code == 200
        assert setup.json()["github_app"] == {**PUBLIC, **STATUS}
        assert app.state.settings.github_app_configured
        assert client.post("/v1/auth/internal/login", json=ADMIN).status_code == 200

        current = client.get("/v1/admin/settings").json()
        assert current["github_app"] == {**PUBLIC, **STATUS}
        updated = {**PUBLIC, "slug": "new-app"}
        current["github_app"] = {**updated, **dict.fromkeys(STATUS, False)}
        saved = client.put("/v1/admin/settings", json=current)
        assert saved.status_code == 200
        assert saved.json()["settings"]["github_app"] == {**updated, **STATUS}
        del current["github_app"]
        current["site"]["name"] = "Database site name"
        legacy = client.put("/v1/admin/settings", json=current)
        assert legacy.status_code == 200
        assert legacy.json()["settings"]["github_app"] == {**updated, **STATUS}
        assert client.get("/v1/admin/setup/status").json()["saved_setup"]["github_app"] == {
            **updated,
            **STATUS,
        }
        options = app.state.store.list_options()
        assert {k: v for k, v in options.items() if k.startswith("GITHUB_APP_")} == {
            **OPTIONS,
            "GITHUB_APP_SLUG": "new-app",
        }
        # A legacy or externally inserted secret option must not override deployment credentials.
        app.state.store.upsert_options({"GITHUB_APP_CLIENT_SECRET": "invalid-database-secret"})

    restarted = main.create_app(
        settings=load_settings({**deployment, "SITE_NAME": "Environment name"})
    )
    with TestClient(restarted) as client:
        actual = restarted.state.settings
        assert actual.github_app_enabled and actual.github_app_configured
        assert actual.github_app_slug == "new-app"
        assert actual.github_app_client_secret == deployment["GITHUB_APP_CLIENT_SECRET"]
        assert actual.site_name == "Environment name"
        site = client.get("/v1/site").json()
        assert site["name"] == "Database site name"
        assert {k: v for k, v in site["auth"].items() if k.startswith("github_app_")} == {
            "github_app_enabled": True,
            "github_app_configured": True,
            "github_app_slug": "new-app",
        }
    observed = (
        caplog.text,
        repr(actual),
        str(site),
        Path(deployment["APP_ENV_FILE"]).read_text(encoding="utf-8"),
        Path(deployment["LOCAL_DATA_PATH"]).read_text(encoding="utf-8"),
    )
    for key, secret in deployment.items():
        if key.startswith("GITHUB_APP_"):
            assert all(secret not in value for value in observed)


def test_misconfigured_requests_do_not_reflect_input_or_change_options(
    deployment: dict[str, str],
) -> None:

    app = main.create_app(settings=load_settings({**deployment, **OPTIONS}))
    bad_value = token_hex()
    with TestClient(app) as client:
        for payload in (
            {"github_app": {"private_key": bad_value}},
            {"GITHUB_APP_PRIVATE_KEY": bad_value},
            [{"github_app": {"client_secret": bad_value}}],
            {"github_app": {bad_value: "mistyped-key"}},
        ):
            invalid = client.post("/v1/setup", json=payload)
            assert invalid.status_code == 422 and bad_value not in invalid.text
        assert not Path(deployment["APP_ENV_FILE"]).exists()
        setup = client.post("/v1/setup", json={"admin": ADMIN})
        assert setup.status_code == 200
        assert setup.json()["github_app"] == {**PUBLIC, **STATUS}
        assert client.post("/v1/auth/internal/login", json=ADMIN).status_code == 200
        for block in (
            {"client_secret": bad_value},
            {"private_key_path": bad_value},
            {"webhook_secret": bad_value},
            {"enabled": bad_value},
            bad_value,
        ):
            response = client.put("/v1/admin/settings", json={"github_app": block})
            assert response.status_code == 422 and bad_value not in response.text
        assert not any(k.startswith("GITHUB_APP_") for k in app.state.store.list_options())
        assert client.get("/v1/admin/settings").json()["github_app"] == {**PUBLIC, **STATUS}
