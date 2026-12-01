"""Runtime settings, read once from the environment (and an optional .env file).

Everything has a safe default so `python main.py run --source mock` works on a
fresh clone with no configuration at all.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Literal

try:  # python-dotenv is optional at runtime
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - only hit when the dependency is missing
    load_dotenv = None

AIMode = Literal["auto", "claude", "mock"]
FailurePolicy = Literal["degrade", "fail"]

DEFAULT_MODEL = "claude-opus-5-5"

# Static reference rates used to compare prices across currencies in the report.
# A real deployment would load these from a rates API once per run.
DEFAULT_FX_TO_USD: dict[str, Decimal] = {
    "USD": Decimal("1"),
    "EUR": Decimal("1.08"),
    "GBP": Decimal("1.27"),
    "CAD": Decimal("0.73"),
    "MXN": Decimal("0.055"),
}


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = os.getenv(name, "").strip().lower() or default
    if value not in choices:
        raise ValueError(f"{name} must be one of {', '.join(choices)}")
    return value


@dataclass(frozen=True)
class Settings:
    # Storage
    state_db: Path = Path("data/state.db")
    output_dir: Path = Path("out")

    # Batching / checkpoints
    batch_size: int = 10
    max_item_attempts: int = 3  # across runs, for retryable failures

    # Fetching
    fetch_timeout: float = 10.0
    fetch_max_attempts: int = 4  # per item, inside one run
    fetch_backoff_base: float = 0.5
    fetch_backoff_max: float = 8.0
    request_delay: float = 0.0  # politeness delay between requests
    user_agent: str = "resilient-ai-data-pipeline/1.0 (+https://github.com/Dieginho1208/resilient-ai-data-pipeline)"

    # AI
    ai_mode: AIMode = "auto"
    anthropic_api_key_set: bool = False
    claude_model: str = DEFAULT_MODEL
    claude_effort: str = "low"
    ai_failure_policy: FailurePolicy = "degrade"
    ai_max_input_chars: int = 20_000

    # Business rules
    default_currency: str = "USD"  # assumed when a price has no symbol or code
    allowed_currencies: tuple[str, ...] = ("USD", "EUR", "GBP", "CAD", "MXN")
    fx_to_usd: dict[str, Decimal] = field(default_factory=lambda: dict(DEFAULT_FX_TO_USD))
    stale_after_days: int = 180
    price_outlier_factor: float = 4.0
    min_category_confidence: float = 0.6

    @property
    def resolved_ai_mode(self) -> Literal["claude", "mock"]:
        """`auto` means: use Claude when a key is configured, otherwise the offline mock."""
        if self.ai_mode == "auto":
            return "claude" if self.anthropic_api_key_set else "mock"
        return self.ai_mode

    def with_overrides(self, **changes) -> Settings:
        clean = {k: v for k, v in changes.items() if v is not None}
        return replace(self, **clean)


def load_settings(env_file: str | os.PathLike | None = ".env") -> Settings:
    if load_dotenv is not None and env_file and Path(env_file).exists():
        load_dotenv(env_file, override=False)

    currencies = tuple(
        c.strip().upper() for c in os.getenv("ALLOWED_CURRENCIES", "USD,EUR,GBP,CAD,MXN").split(",") if c.strip()
    )
    return Settings(
        state_db=Path(os.getenv("STATE_DB", "data/state.db")),
        output_dir=Path(os.getenv("OUTPUT_DIR", "out")),
        batch_size=_env_int("BATCH_SIZE", 10, minimum=1),
        max_item_attempts=_env_int("MAX_ITEM_ATTEMPTS", 3, minimum=1),
        fetch_timeout=_env_float("FETCH_TIMEOUT", 10.0, minimum=0.1),
        fetch_max_attempts=_env_int("FETCH_MAX_ATTEMPTS", 4, minimum=1),
        fetch_backoff_base=_env_float("FETCH_BACKOFF_BASE", 0.5),
        fetch_backoff_max=_env_float("FETCH_BACKOFF_MAX", 8.0),
        request_delay=_env_float("REQUEST_DELAY", 0.0),
        ai_mode=_env_choice("AI_MODE", "auto", ("auto", "claude", "mock")),  # type: ignore[arg-type]
        anthropic_api_key_set=bool(os.getenv("ANTHROPIC_API_KEY", "").strip()),
        claude_model=os.getenv("CLAUDE_MODEL", "").strip() or DEFAULT_MODEL,
        claude_effort=_env_choice("CLAUDE_EFFORT", "low", ("low", "medium", "high", "xhigh", "max")),
        ai_failure_policy=_env_choice("AI_FAILURE_POLICY", "degrade", ("degrade", "fail")),  # type: ignore[arg-type]
        ai_max_input_chars=_env_int("AI_MAX_INPUT_CHARS", 20_000, minimum=1_000),
        default_currency=(os.getenv("DEFAULT_CURRENCY", "USD").strip().upper() or "USD"),
        allowed_currencies=currencies or ("USD",),
        stale_after_days=_env_int("STALE_AFTER_DAYS", 180, minimum=1),
        price_outlier_factor=_env_float("PRICE_OUTLIER_FACTOR", 4.0, minimum=1.0),
        min_category_confidence=_env_float("MIN_CATEGORY_CONFIDENCE", 0.6),
    )
