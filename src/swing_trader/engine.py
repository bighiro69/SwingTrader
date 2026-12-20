"""Independent paper-trading engine entry point."""

from swing_trader.config import get_settings


def main() -> None:
    settings = get_settings()
    if not settings.alpaca_paper:
        raise RuntimeError("Live trading is disabled. ALPACA_PAPER must remain true.")

    print("Trading engine initialized in paper-trading mode.")


if __name__ == "__main__":
    main()
