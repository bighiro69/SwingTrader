from unittest.mock import Mock

import pytest
from alpaca.common.exceptions import APIError

import swing_trader.config as config
from swing_trader.config import Settings
from swing_trader.data.alpaca_market_data import (
    AlpacaMarketDataClient,
    MarketDataAPIError,
    MarketDataAuthenticationError,
    MarketDataConfigurationError,
    MarketDataConnectionError,
)


def test_settings_load_dotenv_from_configured_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "ALPACA_API_KEY=test-key\nALPACA_API_SECRET=test-secret\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "ENV_FILE", dotenv_file)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_API_SECRET", raising=False)

    config.load_environment()
    settings = config.get_settings()

    assert settings.alpaca_api_key == "test-key"
    assert settings.alpaca_api_secret == "test-secret"


def paper_settings(**overrides: str) -> Settings:
    values = {
        "alpaca_api_key": "test-key",
        "alpaca_api_secret": "test-secret",
        "alpaca_paper": True,
        "alpaca_data_feed": "iex",
    }
    values.update(overrides)
    return Settings(**values)


def test_missing_credentials_fail_before_client_is_created() -> None:
    with pytest.raises(MarketDataConfigurationError, match="ALPACA_API_KEY"):
        AlpacaMarketDataClient(Settings(alpaca_api_key="", alpaca_api_secret="test-secret"))


def test_missing_secret_is_reported() -> None:
    with pytest.raises(MarketDataConfigurationError, match="ALPACA_API_SECRET"):
        AlpacaMarketDataClient(Settings(alpaca_api_key="test-key", alpaca_api_secret=""))


def test_invalid_feed_is_rejected() -> None:
    with pytest.raises(MarketDataConfigurationError, match="ALPACA_DATA_FEED"):
        AlpacaMarketDataClient(paper_settings(alpaca_data_feed="invalid"))


def test_successful_connectivity_check() -> None:
    mock_client = Mock()
    mock_client.get_stock_latest_quote.return_value = {"AAPL": object()}

    client = AlpacaMarketDataClient(paper_settings(), mock_client)

    assert client.check_connection("AAPL") is True
    mock_client.get_stock_latest_quote.assert_called_once()


def test_authentication_failure_is_clear() -> None:
    mock_client = Mock()
    mock_client.get_stock_latest_quote.side_effect = APIError(
        '{"code": "unauthorized", "message": "bad credentials"}',
        http_error=Mock(
            response=Mock(status_code=401),
        ),
    )

    client = AlpacaMarketDataClient(paper_settings(), mock_client)

    with pytest.raises(MarketDataAuthenticationError):
        client.check_connection()


def test_other_api_error_is_reported() -> None:
    mock_client = Mock()
    mock_client.get_stock_latest_quote.side_effect = APIError(
        '{"code": "subscription_error", "message": "feed unavailable"}',
        http_error=Mock(
            response=Mock(status_code=422),
        ),
    )

    client = AlpacaMarketDataClient(paper_settings(), mock_client)

    with pytest.raises(MarketDataAPIError):
        client.check_connection()


def test_connection_failure_is_wrapped() -> None:
    mock_client = Mock()
    mock_client.get_stock_latest_quote.side_effect = TimeoutError("network timeout")

    client = AlpacaMarketDataClient(paper_settings(), mock_client)

    with pytest.raises(MarketDataConnectionError):
        client.check_connection()


def test_empty_quote_response_is_reported() -> None:
    mock_client = Mock()
    mock_client.get_stock_latest_quote.return_value = {}

    client = AlpacaMarketDataClient(paper_settings(), mock_client)

    with pytest.raises(MarketDataAPIError):
        client.check_connection()
