import os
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

# Futures/FX tickers jo Asia, London aur NY teeno sessions mein 15m/1h data dete hain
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
    "close_time", "quote_av", "trades", "tb_base_av", "tb_quote_av", "ignore",
]


def fetch_binance_klines(symbol: str, interval: str, limit: int = 120) -> pd.DataFrame:
    last_err = None
    headers = {"User-Agent": "Mozilla/5.0"}

    for base in BINANCE_BASES:
        url = f"{base}/api/v3/klines"
        try:
            r = requests.get(
                url,
                params={"symbol": symbol, "interval": interval, "limit": limit},
                headers=headers,
                timeout=15,
            )
            if r.status_code in (403, 451):
                last_err = requests.HTTPError(f"{r.status_code} for {url}", response=r)
                continue
            r.raise_for_status()

            rows = r.json()
            df = pd.DataFrame(rows, columns=KLINE_COLS)
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = df[col].astype(float)
            df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
            return df.set_index("open_time").sort_index()
        except requests.RequestException as exc:
            last_err = exc
            continue

    raise RuntimeError(f"Failed to fetch klines for {symbol} ({interval}): {last_err}")


def fetch_yf_klines(symbol: str, interval: str, limit: int = 120) -> pd.DataFrame:
    yf_ticker = YF_SYMBOL_MAP[symbol]
    period = "1mo" if interval == "1h" else "5d"

    df = yf.Ticker(yf_ticker).history(period=period, interval=interval)
    if df is None or df.empty:
        raise RuntimeError(f"No Yahoo Finance data for {symbol} ({yf_ticker}, {interval})")

    df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df.sort_index().tail(limit)


def fetch_market_klines(symbol: str, interval: str, limit: int = 120) -> pd.DataFrame:
    if symbol == "BTCUSD":
        return fetch_binance_klines("BTCUSDT", interval=interval, limit=limit)
    if symbol in YF_SYMBOL_MAP:
        return fetch_yf_klines(symbol, interval=interval, limit=limit)
    raise ValueError(f"Unsupported symbol: {symbol}")


def fetch_candles_fn(symbol: str, interval: str | None = None, limit: int = 60):
    if interval is None:
        df_h1 = fetch_market_klines(symbol=symbol, interval="1h", limit=max(limit, 60))
        df_m15 = fetch_market_klines(symbol=symbol, interval="15m", limit=max(limit, 120))
        return df_h1, df_m15
    return fetch_market_klines(symbol=symbol, interval=interval, limit=limit)


def main() -> None:
    if not os.getenv("WHATSAPP_TOKEN") or not os.getenv("PHONE_NUMBER_ID"):
        print("Warning: WHATSAPP_TOKEN or PHONE_NUMBER_ID env var is missing.")
    run_scanner(fetch_candles_fn, SYMBOLS)


if __name__ == "__main__":
    main()
