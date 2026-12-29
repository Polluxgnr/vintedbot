"""Static configuration loaded from environment / .env.

Runtime-tunable knobs (min profit, budget, pause...) live in the database and
are edited from Telegram; see `RuntimeSettings`.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    # --- Telegram -----------------------------------------------------------
    telegram_token: str = ""
    # Comma separated chat ids allowed to use the bot. Empty = first /start claims the bot.
    telegram_allowed_chats: str = ""

    # --- AI (OpenRouter: one key, every model) -----------------------------
    openrouter_api_key: str = ""
    # Free first: on 35 real alerts it rejected the 22 wrong ones (controllers, games, fridges...) like a paid model.
    # Free limits: 20 requests/min, 50/day (1000/day once 10 $ of credits were ever bought).
    model_triage: str = "nvidia/nemotron-3.5-super-vl:free"   # batch text screening
    model_vision: str = "particle-ai/particle-1:free"         # photo check (the other one refuses image links)
    model_deep: str = "particle-ai/particle-1:free"           # final verdict on top deals
    model_expert: str = "anthropic/claude-opus-5.5"           # paid, on-demand "expert" button only
    # Tried in order when a model fails. The paid ones only answer if the account has credits.
    model_fallbacks: str = "particle-ai/particle-1:free,google/gemma-4-31b-it:free,anthropic/claude-haiku-5.5"

    # --- Vinted --------------------------------------------------------------
    vinted_domain: str = "www.vinted.fr"
    vinted_min_request_interval: float = 5.0   # seconds between requests (politeness)
    vinted_timeout: float = 30.0
    # 360/h got blocked almost every day in November and led to the anti-bot challenge of 18 December.
    vinted_max_requests_per_hour: int = 150    # hard cap: the bot runs on the home IP you also buy from
    background_share: float = 0.8              # watches stop here: the rest is reserved for your own searches
    harvest_share: float = 0.4                 # the harvester only crawls below this share of the cap

    # --- Storage -------------------------------------------------------------
    # Kept outside the project on purpose: a live SQLite file inside a synced
    # folder (Google Drive, OneDrive...) gets locked or corrupted by the sync client.
    db_path: Path = Path.home() / ".vinted_hunter" / "hunter.db"
    pricer_path: Path = Path.home() / ".vinted_hunter" / "prices.json"      # learned prices, rebuilt by `train`
    niches_file: Path = ROOT / "config" / "niches.yaml"

    # --- Engine --------------------------------------------------------------
    watch_interval_s: int = 300          # how often each niche feed is re-polled (newest listings)
    max_details_per_cycle: int = 4     # detail-page fetches per watch cycle: keep the budget for fresh listings
    harvest: bool = True               # spend idle request budget growing the market database
    max_triage_per_cycle: int = 40
    max_vision_per_cycle: int = 3

    log_level: str = "INFO"

    @field_validator("db_path", "niches_file", mode="after")
    @classmethod
    def _absolute(cls, v: Path) -> Path:
        return v if v.is_absolute() else ROOT / v

    @property
    def allowed_chats(self) -> set[int]:
        return {int(x) for x in self.telegram_allowed_chats.replace(" ", "").split(",") if x}

    @property
    def fallback_models(self) -> list[str]:
        return [m.strip() for m in self.model_fallbacks.split(",") if m.strip()]


class RuntimeSettings(BaseModel):
    """Knobs editable live from Telegram (/settings). Persisted as JSON in the kv table."""

    alert_mode: str = "pepites"        # "pepites" = only verified insane deals | "normal"
    # Quality over quantity: alerts only for NEW items (with or without tags) of an identified brand model,
    # in low-fake-risk niches (or with Vinted's verification), from an established seller.
    quality_mode: bool = True
    # A pépite must be confirmed by the AI (right product, not an accessory). Off when there is no API key.
    require_ai: bool = True
    min_profit_eur: float = 30.0
    min_margin_pct: float = 40.0
    min_discount_pct: float = 35.0     # price at least 35 % under the estimated value
    min_confidence: float = 0.6
    min_score: int = 55
    min_chance: float = 0.8            # share of past sales of the model that would have made this purchase profitable
    ai_daily_budget_usd: float = 1.5
    auto_deep: bool = True             # run the expensive tier automatically on exceptional deals
    deep_min_profit_eur: float = 40.0
    alerts_paused: bool = False
    # Buyer-side Vinted fees (protection fee), used to compute the real landed cost.
    protection_fixed_eur: float = 0.70
    protection_pct: float = 5.0
    quiet_hours: list[int] = Field(default_factory=list)  # e.g. [0,1,2,3,4,5,6] -> no push at night


@lru_cache
def get_settings() -> Settings:
    return Settings()
