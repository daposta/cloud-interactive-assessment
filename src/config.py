"""Runtime configuration, read from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class MissingConfiguration(RuntimeError):
    """Required environment variables were not supplied."""


#: Variables the DEPLOYMENT must supply, because this service cannot know them.
#:
#: The line is deliberate: everything else in Settings is a tuning knob whose
#: default we own and can defend. These three are facts about the environment,
#: and a plausible-looking default for any of them fails *quietly*, which is the
#: worst way for a service that moves money to be wrong.
#: Shortest key we will accept. A key an attacker can guess is not a key, and
#: `API_KEY=test` in a production environment file is a realistic accident.
MIN_API_KEY_LENGTH = 32

REQUIRED_ENV: dict[str, str] = {
    "API_KEY": (
        "the shared key for the vending API. There is deliberately no default: "
        "a service that moves money must never start with a guessable secret"
    ),
    "OPS_API_KEY": (
        "the shared key for /ops, which can settle or refund a parked vend. "
        "Separate from API_KEY so a leaked kiosk credential cannot resolve "
        "vends in someone's favour"
    ),
    "DATABASE_URL": (
        "where the ledger lives. A wrong default can silently put the books "
        "outside the durable volume, and they are lost on the next restart"
    ),
    "OPERATOR_BASE_URL": (
        "where the telecom operator is. Defaulting to localhost means every "
        "vend is classified connect_refused and refunded while the service "
        "reports itself healthy"
    ),
    "GATEWAY_BUDGET_SECONDS": (
        "how long the gateway in front of us allows for a request. It is "
        "imposed on us, not chosen by us; guessing it means either exceeding "
        "the gateway's patience or cutting subscribers off early"
    ),
}


def missing_required_env(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Required variables that are absent or blank."""
    env = os.environ if environ is None else environ
    return tuple(name for name in REQUIRED_ENV if not (env.get(name) or "").strip())


@dataclass(frozen=True, slots=True)
class Settings:
    # Populated by get_settings() with any REQUIRED_ENV names the environment
    # did not supply. Empty when Settings is constructed explicitly, so tests
    # and any caller passing real values are unaffected.
    missing_required: tuple[str, ...] = ()

    # -- authentication ---------------------------------------------------
    # Presented as the X-API-Key header. No defaults: see REQUIRED_ENV.
    api_key: str = field(default_factory=lambda: os.getenv("API_KEY", ""))
    ops_api_key: str = field(default_factory=lambda: os.getenv("OPS_API_KEY", ""))

    # -- observability ---------------------------------------------------
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    # "json" for anything that indexes logs; "text" while developing.
    log_format: str = field(default_factory=lambda: os.getenv("LOG_FORMAT", "text"))

    # -- storage ---------------------------------------------------------
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./data/vending.db")
    )

    # -- the subscriber's budget -----------------------------------------
    # What the gateway in front of us allows for a whole request. We do not
    # control this number; we are held to it.
    gateway_budget_seconds: float = field(
        default_factory=lambda: _float("GATEWAY_BUDGET_SECONDS", 8.0)
    )
    # How much of that budget we will spend before answering the subscriber.
    # The remainder is headroom for the gateway hop, our own serialisation, and
    # a margin so we are never the reason a session is cut.
    subscriber_deadline_seconds: float = field(
        default_factory=lambda: _float("SUBSCRIBER_DEADLINE_SECONDS", 6.0)
    )

    # -- USSD channel ------------------------------------------------------
    # How long a subscriber may pause between keypresses before the session is
    # considered abandoned. Real gateways cut the session near 180s; this is the
    # window in which we will still resume one.
    ussd_session_ttl_seconds: int = field(
        default_factory=lambda: _int("USSD_SESSION_TTL_SECONDS", 120)
    )
    # Optional shared secret for /ussd, as a header or ?key= query parameter.
    # Empty means the endpoint is open, which is only safe behind an IP
    # allowlist - the service warns about it at startup.
    ussd_shared_secret: str = field(default_factory=lambda: os.getenv("USSD_SHARED_SECRET", ""))
    # Subscribers are identified by their MSISDN; this prefixes it to form the
    # agent id that holds their float.
    ussd_agent_prefix: str = field(
        default_factory=lambda: os.getenv("USSD_AGENT_PREFIX", "MSISDN-")
    )

    # -- operator --------------------------------------------------------
    # Base URL of the operator service provided by the scaffold.
    operator_base_url: str = field(
        default_factory=lambda: os.getenv("OPERATOR_BASE_URL", "http://localhost:8080")
    )
    # How long a single operator call may run. Deliberately LONGER than the
    # subscriber deadline: once we have answered the subscriber, the call keeps
    # running detached, and letting it finish is how we learn the real outcome
    # instead of manufacturing an unknown. A timeout is an AMBIGUOUS outcome,
    # never a failure.
    operator_timeout_seconds: float = field(
        default_factory=lambda: _float("OPERATOR_TIMEOUT_SECONDS", 10.0)
    )
    # On shutdown, how long to let detached operator calls finish before
    # abandoning them. Anything abandoned is recovered by the reconciler, but
    # finishing here is cheaper and keeps money out of suspense.
    detached_grace_seconds: float = field(
        default_factory=lambda: _float("DETACHED_GRACE_SECONDS", 15.0)
    )
    # How long the background readiness probe keeps looking for the operator's
    # port. Diagnostic only: it runs off the startup path, so it never delays
    # this service becoming available. 0 disables it.
    operator_ready_timeout_seconds: float = field(
        default_factory=lambda: _float("OPERATOR_READY_TIMEOUT_SECONDS", 30.0)
    )

    # -- reconciliation --------------------------------------------------
    # How often the sweeper looks for vends stuck in an unresolved state.
    reconcile_interval_seconds: int = field(
        default_factory=lambda: _int("RECONCILE_INTERVAL_SECONDS", 15)
    )
    # A vend dispatched but never resolved is considered stuck after this long.
    # It covers the crash window: process died between calling the operator and
    # recording the outcome.
    reconcile_stuck_after_seconds: int = field(
        default_factory=lambda: _int("RECONCILE_STUCK_AFTER_SECONDS", 30)
    )
    # After this many failed resolution attempts the vend is parked for a human.
    # Money stays in suspense - visible and alarmable, never written off.
    reconcile_max_attempts: int = field(default_factory=lambda: _int("RECONCILE_MAX_ATTEMPTS", 8))
    reconcile_batch_size: int = field(default_factory=lambda: _int("RECONCILE_BATCH_SIZE", 50))
    # Backoff between reconciliation attempts on one vend: base, doubling, capped.
    # Backing off matters because the common reason an operator is ambiguous is
    # that it is struggling; hammering it makes that worse for everyone.
    reconcile_backoff_base_seconds: int = field(
        default_factory=lambda: _int("RECONCILE_BACKOFF_BASE_SECONDS", 5)
    )
    reconcile_backoff_cap_seconds: int = field(
        default_factory=lambda: _int("RECONCILE_BACKOFF_CAP_SECONDS", 300)
    )
    # Set false in tests so the sweeper does not race the assertions.
    reconciler_enabled: bool = field(default_factory=lambda: _bool("RECONCILER_ENABLED", True))

    # -- limits ----------------------------------------------------------
    min_vend_kobo: int = field(default_factory=lambda: _int("MIN_VEND_KOBO", 5000))
    max_vend_kobo: int = field(default_factory=lambda: _int("MAX_VEND_KOBO", 5_000_000))

    def __post_init__(self) -> None:
        # Answering after the gateway has already hung up is the same as not
        # answering. Catch a misconfiguration at startup, not in production.
        if self.subscriber_deadline_seconds >= self.gateway_budget_seconds:
            raise ValueError(
                f"SUBSCRIBER_DEADLINE_SECONDS ({self.subscriber_deadline_seconds}) must be "
                f"less than GATEWAY_BUDGET_SECONDS ({self.gateway_budget_seconds}); "
                "the difference is the headroom that keeps us inside the budget"
            )
        # A weak key is worse than a missing one: it looks configured.
        for name, value in (("API_KEY", self.api_key), ("OPS_API_KEY", self.ops_api_key)):
            if value and len(value) < MIN_API_KEY_LENGTH:
                raise ValueError(
                    f"{name} is {len(value)} characters; at least "
                    f"{MIN_API_KEY_LENGTH} are required. Generate one with: "
                    "openssl rand -hex 32"
                )
        if self.api_key and self.api_key == self.ops_api_key:
            raise ValueError(
                "API_KEY and OPS_API_KEY must differ. Sharing them gives every "
                "kiosk the authority to settle and refund parked vends, which is "
                "the separation these two keys exist to create."
            )

        if self.operator_timeout_seconds <= self.subscriber_deadline_seconds:
            raise ValueError(
                f"OPERATOR_TIMEOUT_SECONDS ({self.operator_timeout_seconds}) must exceed "
                f"SUBSCRIBER_DEADLINE_SECONDS ({self.subscriber_deadline_seconds}); "
                "a detached call needs time to finish after the subscriber is answered"
            )

    def require_complete_environment(self) -> None:
        """Raise unless every required variable was supplied.

        Called at startup, before the port is opened, so a misconfigured
        deployment fails loudly instead of serving traffic it cannot handle.
        Reports every missing variable at once - finding them one restart at a
        time is its own small cruelty.
        """
        if not self.missing_required:
            return

        lines = [
            f"{len(self.missing_required)} required environment variable(s) not set:",
            "",
        ]
        for name in self.missing_required:
            lines.append(f"  {name}")
            lines.append(f"      {REQUIRED_ENV[name]}")
            lines.append("")
        lines.append("These describe the deployment and cannot be guessed. Set them, or set")
        lines.append("APP_ENV=development to fall back to the documented defaults locally.")
        lines.append("Every variable is documented in the README under 'Configuration'.")
        raise MissingConfiguration("\n".join(lines))


def get_settings() -> Settings:
    """Build Settings from the environment, recording anything required but absent.

    Validation is deferred to ``require_complete_environment`` at startup rather
    than raising here, so that merely importing the app - to read its OpenAPI
    schema, or in a test - never depends on a fully configured environment.
    """
    # In development the documented defaults apply, so the service still starts
    # from a bare checkout. Anywhere else, the deployment must be explicit.
    relaxed = os.getenv("APP_ENV", "production").strip().lower() in {"development", "dev", "test"}
    return Settings(missing_required=() if relaxed else missing_required_env())
