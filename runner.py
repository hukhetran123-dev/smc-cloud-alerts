import os
import time
import requests
import pandas as pd
import yfinance as yf

from cloud_bot import run_scanner

SYMBOLS = [
    "XAUUSD",
    "BTCUSD",
    "GBPJPY",
    "GBPUSD",
    "US100",
    "US500",
]

YF_SYMBOL_MAP = {
    "XAUUSD": "GC=F",
    "GBPJPY": "GBPJPY=X",
    "GBPUSD": "GBPUSD=X",
    "US100": "NQ=F",
    "US500": "ES=F",
}

BINANCE_BASES = [
    "https://data-api.binance.vision",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
    "https://api4.binance.com",
    "https://api.binance.com",
]

KLINE_COLS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_av", "trades", "tb_base_av",
    "tb_quote_av", "ignore",
]

INTERVAL_MINUTES = {
    "15m": 15,
    "1h": 60,
    "1d": 1440,
}

AGENT_CONFIG = {
    "strategy_mode": "SMC_ICT_COMBINED",
    "account_balance_usd": 10000.0,
    "base_risk_usd": 50.0,
    "min_rr": 2.0,
    "max_daily_loss_usd": -350.0,
    "soft_daily_profit_min_usd": 300.0,
    "soft_daily_profit_max_usd": 500.0,
    "target_trades_per_day": (3, 5),
    "max_trades_per_day": 10,
    "one_alert_per_symbol_per_session": True,
    "skip_opposite_signals": True,
}


def remove_incomplete_candle(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    now = pd.Timestamp.now(tz="UTC")
    if interval == "1d":
        current_open = now.normalize()
    else:
        minutes = INTERVAL_MINUTES[interval]
        current_open = now.floor(f"{minutes}min")
    return df[df.index < current_open].copy()


def fetch_binance_klines(symbol: str, interval: str, limit: int = 150) -> pd.DataFrame:
    last_error = None

    for base in BINANCE_BASES:
        try:
            response = requests.get(
                f"{base}/api/v3/klines",
                params={
                    "symbol": symbol,
                    "interval": interval,
                    "limit": limit,
                },
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15,
            )
            response.raise_for_status()
            rows = response.json()

            if not rows:
                raise RuntimeError("Empty Binance response")

            df = pd.DataFrame(rows, columns=KLINE_COLS)
            for col in ["open", "high", "low", "close", "volume"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")

            df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
            df = df.set_index("open_time").sort_index()
            df = df[["open", "high", "low", "close", "volume"]].dropna()
            df = remove_incomplete_candle(df, interval)

            min_needed = 10 if interval == "1d" else 60
            if len(df) < min_needed:
                raise RuntimeError("Not enough closed candles")

            return df.tail(limit)

        except Exception as exc:
            last_error = exc
            print(f"Binance source failed: {base} - {exc}")
            time.sleep(1)

    raise RuntimeError(f"Binance data unavailable for {symbol}: {last_error}")


def fetch_yf_klines(symbol: str, interval: str, limit: int = 150) -> pd.DataFrame:
    ticker = YF_SYMBOL_MAP[symbol]
    if interval == "1h":
        period = "2mo"
    elif interval == "1d":
        period = "3mo"
    else:
        period = "10d"

    last_error = None

    for attempt in range(3):
        try:
            df = yf.Ticker(ticker).history(
                period=period,
                interval=interval,
                auto_adjust=False,
            )

            if df is None or df.empty:
                raise RuntimeError("Yahoo returned empty data")

            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)

            df.columns = [str(c).lower() for c in df.columns]
            required = ["open", "high", "low", "close", "volume"]

            if not all(c in df.columns for c in required):
                raise RuntimeError("Missing OHLCV columns")

            df = df[required].copy().dropna()

            if df.index.tz is None:
                df.index = df.index.tz_localize("UTC")
            else:
                df.index = df.index.tz_convert("UTC")

            df = df.sort_index()
            df = remove_incomplete_candle(df, interval)

            min_needed = 10 if interval == "1d" else 60
            if len(df) < min_needed:
                raise RuntimeError("Not enough closed candles")

            return df.tail(limit)

        except Exception as exc:
            last_error = exc
            print(f"Yahoo attempt {attempt + 1}/3 failed for {symbol}: {exc}")
            time.sleep(2)

    raise RuntimeError(f"Yahoo data unavailable for {symbol}: {last_error}")


def fetch_market_klines(symbol: str, interval: str, limit: int = 150) -> pd.DataFrame:
    if interval not in INTERVAL_MINUTES:
        raise ValueError(f"Unsupported interval: {interval}")

    if symbol == "BTCUSD":
        return fetch_binance_klines("BTCUSDT", interval, limit)

    if symbol in YF_SYMBOL_MAP:
        return fetch_yf_klines(symbol, interval, limit)

    raise ValueError(f"Unsupported symbol: {symbol}")


def fetch_candles_fn(symbol: str, interval: str | None = None, limit: int = 150):
    if interval is None:
        df_h1 = fetch_market_klines(symbol, "1h", max(limit, 100))
        df_m15 = fetch_market_klines(symbol, "15m", max(limit, 120))
        return df_h1, df_m15

    return fetch_market_klines(symbol, interval, limit)


def validate_runtime_env() -> None:
    if os.getenv("ALLOW_DRY_RUN") == "1":
        return

    required_vars = ["WHATSAPP_TOKEN", "PHONE_NUMBER_ID", "TO_NUMBER"]
    missing = [name for name in required_vars if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Missing required env vars: {', '.join(missing)}")


def main() -> None:
    validate_runtime_env()

    print("========================================")
    print(" SMC + ICT ALERT AGENT RUNNER")
    print("========================================")
    print("Markets:", ", ".join(SYMBOLS))
    print(
        f"Risk: ${AGENT_CONFIG['base_risk_usd']:.0f} | "
        f"Min RR: 1:{AGENT_CONFIG['min_rr']:.0f} | "
        f"Daily Loss Cap: ${AGENT_CONFIG['max_daily_loss_usd']:.0f}"
    )

    try:
        run_scanner(fetch_candles_fn, SYMBOLS, config=AGENT_CONFIG)
    except TypeError:
        run_scanner(fetch_candles_fn, SYMBOLS)

    print("Scan completed.")


if __name__ == "__main__":
    main()
