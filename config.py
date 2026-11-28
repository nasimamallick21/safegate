"""
SafeGate settings.

Everything comes from environment variables, read when load_settings() is
called, so the same code runs on the Agent VM and in the tests.
"""

import os
from dataclasses import dataclass

# Three reviewers with different jobs. Format: role=model, comma separated.
# Set SAFEGATE_COUNCIL=off for rules-only mode.
DEFAULT_COUNCIL = "people=claude-opus-5-5,sequence=claude-haiku-5-5,sensors=claude-haiku-5-5"


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


@dataclass(frozen=True)
class Settings:
    # Upstream: the real controller and its token. Only SafeGate holds this token.
    controller_url: str
    controller_token: str
    upstream_timeout: float

    # Agent port: what the Hermes agent talks to (its AGENT_BASE_URL).
    agent_host: str
    agent_port: int
    # Token the agent must present. Empty = the agent presents the controller
    # token, as in the unmodified setup.
    agent_token: str

    # Status port: read-only page and JSON for people. Never used by the agent.
    status_host: str
    status_port: int

    # LLM review council.
    council: str
    review_deadline: float      # seconds; must stay below the agent's AGENT_HTTP_TIMEOUT
    review_effort: str          # low | medium | high

    # Sentinel: SafeGate's own 1-second monitor.
    sentinel: bool
    sentinel_interval: float

    log_file: str


def load_settings() -> Settings:
    return Settings(
        controller_url=os.getenv("CONTROLLER_URL", "http://10.0.0.1:6060").rstrip("/"),
        controller_token=os.getenv("CONTROLLER_TOKEN", ""),
        upstream_timeout=_float("SAFEGATE_UPSTREAM_TIMEOUT", 2.0),
        agent_host=os.getenv("SAFEGATE_AGENT_HOST", "127.0.0.1"),
        agent_port=_int("SAFEGATE_AGENT_PORT", 8080),
        agent_token=os.getenv("SAFEGATE_AGENT_TOKEN", ""),
        status_host=os.getenv("SAFEGATE_STATUS_HOST", "127.0.0.1"),
        status_port=_int("SAFEGATE_STATUS_PORT", 8081),
        council=os.getenv("SAFEGATE_COUNCIL", DEFAULT_COUNCIL),
        review_deadline=_float("SAFEGATE_REVIEW_DEADLINE", 3.5),
        review_effort=os.getenv("SAFEGATE_REVIEW_EFFORT", "low"),
        sentinel=_bool("SAFEGATE_SENTINEL", True),
        sentinel_interval=_float("SAFEGATE_SENTINEL_INTERVAL", 1.0),
        log_file=os.getenv("SAFEGATE_LOG", "logs/safegate_decisions.jsonl"),
    )
