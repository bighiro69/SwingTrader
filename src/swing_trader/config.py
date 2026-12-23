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
    alpaca_sip_delay_minutes: int = field(
        default_factory=lambda: int(os.getenv("ALPACA_SIP_DELAY_MINUTES", "15").strip())
    )
    sec_user_agent: str = field(
        default_factory=lambda: os.getenv("SEC_USER_AGENT", "").strip()
    )
    finnhub_api_key: str = field(
        default_factory=lambda: os.getenv("FINNHUB_API_KEY", "").strip()
    )
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip())
    research_max_symbols: int = field(default_factory=lambda: int(os.getenv("RESEARCH_MAX_SYMBOLS", "250").strip()))
    finnhub_requests_per_minute: int = field(default_factory=lambda: int(os.getenv("FINNHUB_REQUESTS_PER_MINUTE", "60").strip()))
    alpaca_requests_per_minute: int = field(default_factory=lambda: int(os.getenv("ALPACA_REQUESTS_PER_MINUTE", "200").strip()))
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///swing_trader.db").strip()
    )

    def __post_init__(self) -> None:
        if self.alpaca_sip_delay_minutes < 15:
            raise ValueError("ALPACA_SIP_DELAY_MINUTES must be at least 15 for unsubscribed SIP retrieval")
        if not 1 <= self.research_max_symbols <= 1000:
            raise ValueError("RESEARCH_MAX_SYMBOLS must be between 1 and 1000")
        if not 1 <= self.finnhub_requests_per_minute <= 60:
            raise ValueError("FINNHUB_REQUESTS_PER_MINUTE must be between 1 and 60")
        if not 1 <= self.alpaca_requests_per_minute <= 10000:
            raise ValueError("ALPACA_REQUESTS_PER_MINUTE must be between 1 and 10000")


def get_settings() -> Settings:
    return Settings()
