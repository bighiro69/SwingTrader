from dataclasses import dataclass, field
import os
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
HISTORICAL_PRICE_ADJUSTMENT = "split"


def load_environment() -> None:
    load_dotenv(dotenv_path=ENV_FILE)


load_environment()


@dataclass(frozen=True)
class Settings:
    alpaca_api_key: str = field(default_factory=lambda: os.getenv("ALPACA_API_KEY", "").strip())
    alpaca_api_secret: str = field(default_factory=lambda: os.getenv("ALPACA_API_SECRET", "").strip())
    alpaca_paper: bool = field(
        default_factory=lambda: os.getenv("ALPACA_PAPER", "true").strip().lower() == "true"
    )
    alpaca_data_feed: str = field(
        default_factory=lambda: os.getenv("ALPACA_DATA_FEED", "iex").strip().lower()
    )
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip())
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///swing_trader.db").strip()
    )


def get_settings() -> Settings:
    return Settings()
