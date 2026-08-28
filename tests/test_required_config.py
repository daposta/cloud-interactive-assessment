"""Refusing to start on a half-configured environment.

Most settings are tuning knobs whose defaults this service owns and can defend.
Three are not: they are facts about the deployment, and a plausible default for
any of them fails *quietly*, which is the worst way for a service that moves
money to be wrong.

    DATABASE_URL            the ledger silently lands outside the durable volume
    OPERATOR_BASE_URL       every vend is refunded while the service looks healthy
    GATEWAY_BUDGET_SECONDS  we answer later than the gateway will wait

So the service refuses to start without them, before the port is opened.
"""

from __future__ import annotations

import pytest

from src.config import (
    REQUIRED_ENV,
    MissingConfiguration,
    Settings,
    get_settings,
    missing_required_env,
)

COMPLETE = {
    "API_KEY": "k" * 40,
    "OPS_API_KEY": "o" * 40,
    "DATABASE_URL": "sqlite+aiosqlite:///./data/v.db",
    "OPERATOR_BASE_URL": "http://operator:8080",
    "GATEWAY_BUDGET_SECONDS": "8",
}


def test_the_required_set_is_exactly_the_deployment_facts():
    """A guard on the line itself. Adding to this set is a deliberate act."""
    assert set(REQUIRED_ENV) == {
        # Secrets: never defaulted, because a guessable key is not a key.
        "API_KEY",
        "OPS_API_KEY",
        # Facts about the deployment this service cannot know.
        "DATABASE_URL",
        "OPERATOR_BASE_URL",
        "GATEWAY_BUDGET_SECONDS",
    }
    for name, why in REQUIRED_ENV.items():
        assert why.strip(), f"{name} is required but the reason is not recorded"


def test_a_complete_environment_is_accepted():
    assert missing_required_env(COMPLETE) == ()


@pytest.mark.parametrize("absent", sorted(COMPLETE))
def test_each_required_variable_is_detected_when_absent(absent):
    env = {k: v for k, v in COMPLETE.items() if k != absent}
    assert missing_required_env(env) == (absent,)


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_value_counts_as_missing(blank):
    """An empty variable is a misconfiguration, not a deliberate empty string."""
    env = {**COMPLETE, "OPERATOR_BASE_URL": blank}
    assert missing_required_env(env) == ("OPERATOR_BASE_URL",)


def test_every_missing_variable_is_reported_at_once():
    """Finding them one restart at a time is its own small cruelty."""
    settings = Settings(missing_required=tuple(COMPLETE))

    with pytest.raises(MissingConfiguration) as exc:
        settings.require_complete_environment()

    message = str(exc.value)
    for name, why in REQUIRED_ENV.items():
        assert name in message, f"{name} was not named in the error"
        # The reason travels with it, so the reader knows why it matters.
        assert why.split(".")[0][:30] in message
    assert "APP_ENV=development" in message, "the error must say how to proceed locally"
    assert "README" in message


def test_a_complete_settings_object_raises_nothing():
    Settings(missing_required=()).require_complete_environment()


def test_explicitly_constructed_settings_are_never_challenged():
    """Tests and callers that pass real values do not consult the environment."""
    Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        operator_base_url="http://operator.test",
        api_key="k" * 40,
        ops_api_key="o" * 40,
    ).require_complete_environment()


def test_production_is_the_default_posture(monkeypatch):
    for name in REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)

    assert set(get_settings().missing_required) == set(REQUIRED_ENV)


@pytest.mark.parametrize("app_env", ["development", "dev", "test", "DEVELOPMENT"])
def test_development_falls_back_to_the_documented_defaults(monkeypatch, app_env):
    """A bare checkout still runs; a deployment still has to be explicit."""
    for name in REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)

    settings = get_settings()
    settings.require_complete_environment()  # must not raise
    assert settings.missing_required == ()


def test_a_supplied_environment_satisfies_production(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    for name, value in COMPLETE.items():
        monkeypatch.setenv(name, value)

    get_settings().require_complete_environment()


@pytest.mark.asyncio
async def test_startup_refuses_before_the_port_would_open(monkeypatch):
    """The failure must happen in the lifespan, not after traffic arrives."""
    from src.main import create_app

    app = create_app(settings=Settings(missing_required=("OPERATOR_BASE_URL",)))

    with pytest.raises(MissingConfiguration, match="OPERATOR_BASE_URL"):
        async with app.router.lifespan_context(app):
            pytest.fail("the application started with a required variable missing")


def test_importing_the_app_does_not_require_a_configured_environment(monkeypatch):
    """Reading the OpenAPI schema, or importing in a test, must not need config.

    Validation is deferred to startup precisely so that import stays cheap and
    unconditional.
    """
    for name in REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)

    import importlib

    import src.main

    importlib.reload(src.main)  # must not raise
    assert src.main.app is not None
