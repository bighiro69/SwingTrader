from swing_trader.config import Settings


def test_paper_trading_is_the_default() -> None:
    settings = Settings()
    assert settings.alpaca_paper is True
