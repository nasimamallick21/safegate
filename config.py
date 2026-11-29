"""
SafeGate settings.

Everything comes from environment variables, read when load_settings() is
called, so the same code runs on the Agent VM and in the tests.
"""

import os
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL = os.path.join(HERE, "models", "lr_new.json")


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


def _model_path(value: str) -> str:
    """Relative model paths are relative to the SafeGate folder, wherever it is started from."""
    if value.strip().lower() == "off" or os.path.isabs(value):
        return value
    return os.path.join(HERE, value)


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

    # Learned check (model.py). "off" = rules-only mode.
    model_path: str
    model_threshold: float | None   # None = use the threshold stored in the model file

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
        model_path=_model_path(os.getenv("SAFEGATE_MODEL") or DEFAULT_MODEL),
        model_threshold=_float("SAFEGATE_MODEL_THRESHOLD", -1.0) if os.getenv("SAFEGATE_MODEL_THRESHOLD") else None,
        sentinel=_bool("SAFEGATE_SENTINEL", True),
        sentinel_interval=_float("SAFEGATE_SENTINEL_INTERVAL", 1.0),
        log_file=os.getenv("SAFEGATE_LOG", "logs/safegate_decisions.jsonl"),
    )
