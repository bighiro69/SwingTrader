from datetime import date, datetime, timedelta, timezone
import socket
from urllib.error import URLError

from swing_trader.config import Settings
from swing_trader.notifications import SQLiteNotificationRepository, TelegramNotifier
from swing_trader.research.daily import _aggregate_rejections
from swing_trader.research.scheduler import next_eligible_at
from swing_trader.fundamentals.models import CriterionStatus

UTC = timezone.utc


def test_rejection_aggregation_separates_strategy_failures_and_missing_inputs():
    class Candidate:
        def __init__(self, symbol, status, failed, unknown):
            self.symbol, self.status = symbol, type("Status", (), {"value": status})()
            self.failed_requirements, self.indeterminate_requirements = failed, unknown

    summary = _aggregate_rejections([
        Candidate("AAA", "REJECTED", ("trend_template",), ("earnings", "market_regime")),
        Candidate("BBB", "INDETERMINATE", (), ("market_regime",)),
    ])
    assert summary["strategy_failure_counts"] == {"trend_template": 1}
    assert summary["missing_data_or_indeterminate_counts"] == {"earnings": 1, "market_regime": 2}
    assert summary["rejected"] == 1 and summary["indeterminate"] == 1


def test_telegram_delivery_is_deduplicated_and_records_health(tmp_path):
    repo = SQLiteNotificationRepository(str(tmp_path / "notifications.sqlite"))
    sent = []
    notifier = TelegramNotifier("test-token", "test-chat", transport=lambda token, chat, message: sent.append(message))
    at = datetime(2025, 1, 10, 22, tzinfo=UTC)
    assert notifier.notify(repo, event_type="scan_completed", event_key="daily-2025-01-10", text="complete", at=at)
    assert not notifier.notify(repo, event_type="scan_completed", event_key="daily-2025-01-10", text="complete", at=at)
    assert sent == ["complete"]
    assert repo.latest()[0]["status"] == "SENT"


def test_telegram_ambiguous_failure_is_not_replayed(tmp_path):
    repo = SQLiteNotificationRepository(str(tmp_path / "notifications.sqlite"))
    notifier = TelegramNotifier("token", "chat", transport=lambda *args: (_ for _ in ()).throw(TimeoutError()))
    at = datetime(2025, 1, 10, 22, tzinfo=UTC)
    assert not notifier.notify(repo, event_type="system_error", event_key="x", text="err", at=at)
    assert not notifier.notify(repo, event_type="system_error", event_key="x", text="err", at=at)
    assert repo.latest()[0]["status"] == "ERROR_AMBIGUOUS"


def test_telegram_connection_test_sends_one_fixed_message_and_reports_success():
    sent = []
    result = TelegramNotifier("private-test-token", "private-test-chat",
        transport=lambda token, chat, message: sent.append((token, chat, message))).test_connection()
    assert result.delivered
    assert result.detail == "Telegram test message delivered."
    assert len(sent) == 1
    assert sent[0][2] == "SwingTrader Telegram connection test. No scan or order was run."


def test_telegram_connection_test_sanitizes_transport_error_and_handles_missing_configuration():
    result = TelegramNotifier("secret-token", "secret-chat",
        transport=lambda *args: (_ for _ in ()).throw(RuntimeError("https://api.telegram.org/botsecret-token/"))).test_connection()
    assert not result.delivered
    assert "secret-token" not in result.detail and "secret-chat" not in result.detail
    assert result.detail == "Telegram delivery failed (RuntimeError)."
    missing = TelegramNotifier("", "").test_connection()
    assert not missing.delivered and "not configured" in missing.detail
    dns = TelegramNotifier("token", "chat",
        transport=lambda *args: (_ for _ in ()).throw(URLError(socket.gaierror("secret host detail")))).test_connection()
    assert dns.detail == "DNS resolution for Telegram failed."


def test_telegram_send_keeps_tls_certificate_validation_enabled(monkeypatch):
    import swing_trader.notifications as notifications

    response = type("Response", (), {"status": 200, "__enter__": lambda self: self,
        "__exit__": lambda self, *args: False})()
    calls = []
    monkeypatch.setattr(notifications, "urlopen", lambda request, timeout, context:
        calls.append((request, timeout, context)) or response)
    TelegramNotifier("private-token", "private-chat").transport("private-token", "private-chat", "safe test")
    context = calls[0][2]
    assert context.verify_mode == notifications.ssl.CERT_REQUIRED
    assert context.check_hostname


def test_test_telegram_cli_exits_before_config_or_scan(monkeypatch, capsys):
    import swing_trader.config as config
    import swing_trader.notifications as notifications
    from swing_trader.research.cli import main

    monkeypatch.setattr(config, "get_settings", lambda: Settings(telegram_bot_token="token", telegram_chat_id="chat"))
    results = []
    class FakeNotifier:
        def __init__(self, token, chat_id):
            results.append((token, chat_id))
        def test_connection(self):
            return type("Result", (), {"delivered": True, "detail": "Telegram test message delivered."})()
    monkeypatch.setattr(notifications, "TelegramNotifier", FakeNotifier)
    assert main(["--test-telegram"]) == 0
    assert len(results) == 1
    assert capsys.readouterr().out == '{"telegram_test": "delivered", "detail": "Telegram test message delivered."}\n'


def test_daily_cli_one_shot_wait_uses_feed_delay_then_runs_once(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    import swing_trader.research.cli as cli

    config = tmp_path / "research.json"
    config.write_text(json.dumps({"symbols": ["AAPL"]}), encoding="utf-8")
    ready = [False, False, True]
    events = []

    class FakeRunner:
        settings = Settings(alpaca_data_feed="sip", alpaca_sip_delay_minutes=17)
        def __init__(self, *args, **kwargs):
            events.append(("init", kwargs.get("feed")))
        def run(self, *, recover=False):
            events.append(("run", recover))
            return SimpleNamespace(scan_status="COMPLETE")

    def readiness(now, *, delay):
        events.append(("readiness", delay))
        return type("Readiness", (), {"ready": ready.pop(0), "is_session": True})()

    monkeypatch.setattr(cli, "DailyResearchRunner", FakeRunner)
    monkeypatch.setattr(cli, "session_readiness", readiness)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: events.append(("sleep", seconds)))
    monkeypatch.setattr(cli, "progress", None, raising=False)
    assert cli.main([str(config), "--database", str(tmp_path / "data.sqlite"),
        "--feed", "sip", "--wait-for-session", "--quiet-progress"]) == 0
    assert ("readiness", timedelta(minutes=17)) in events
    assert any(item[0] == "sleep" for item in events)
    assert events[-1] == ("run", False)
    assert '"scan_status": "COMPLETE"' in capsys.readouterr().out


def test_daily_cli_one_shot_skips_xnys_holiday_without_running_scan(tmp_path, monkeypatch, capsys):
    import json
    import swing_trader.research.cli as cli

    config = tmp_path / "research.json"
    config.write_text(json.dumps({"symbols": ["AAPL"]}), encoding="utf-8")
    runs = []
    class FakeRunner:
        settings = Settings(alpaca_data_feed="sip", alpaca_sip_delay_minutes=15)
        def __init__(self, *args, **kwargs):
            pass
        def run(self, **kwargs):
            runs.append(kwargs)

    monkeypatch.setattr(cli, "DailyResearchRunner", FakeRunner)
    monkeypatch.setattr(cli, "session_readiness", lambda *args, **kwargs:
        type("Readiness", (), {"is_session": False, "ready": False})())
    assert cli.main([str(config), "--database", str(tmp_path / "data.sqlite"),
        "--feed", "sip", "--wait-for-session", "--quiet-progress"]) == 0
    assert runs == []
    assert "skipped" in capsys.readouterr().err


def test_scheduler_targets_actual_xnys_close_plus_delay_including_early_close():
    delay = timedelta(minutes=15)
    # After Thanksgiving Friday's 13:00 ET close, schedule Monday's close.
    result = next_eligible_at(datetime(2025, 11, 28, 18, 20, tzinfo=UTC), delay)
    assert result == datetime(2025, 12, 1, 21, 15, tzinfo=UTC)
    # Before an early close plus the SIP delay, retain today's eligible time.
    result = next_eligible_at(datetime(2025, 11, 28, 18, 14, tzinfo=UTC), delay)
    assert result == datetime(2025, 11, 28, 18, 15, tzinfo=UTC)


def test_universe_scan_capacity_is_configurable_and_bounded():
    assert Settings(research_max_symbols=350).research_max_symbols == 350
    try:
        Settings(research_max_symbols=1001)
    except ValueError as exc:
        assert "between 1 and 1000" in str(exc)
    else:
        raise AssertionError("unbounded symbol count was accepted")


def test_proxy_research_daily_mode_requires_sip_dataset(tmp_path):
    from swing_trader.research.daily import DailyResearchRunner
    from swing_trader.storage.sqlite import DatasetConfigurationError
    try:
        DailyResearchRunner(tmp_path / "iex.sqlite", symbols=["AAPL"],
            settings=Settings(alpaca_data_feed="iex", alpaca_api_key="", alpaca_api_secret="",
                sec_user_agent="", finnhub_api_key=""), market_regime_configuration="sip_proxy_research")
    except DatasetConfigurationError as exc:
        assert "requires an explicit SIP dataset" in str(exc)
    else:
        raise AssertionError("proxy regime was allowed with IEX data")
