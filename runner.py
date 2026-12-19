import os
import requests
import pandas as pd
from cloud_bot import run_scanner

SYMBOLS = ["BTCUSDT"]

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


def fetch_binance_klines(symbol: str, interval: str, limit: int = 60) -> pd.DataFrame:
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
            return df
        except requests.RequestException as exc:
            last_err = exc
            continue

    raise RuntimeError(f"Failed to fetch klines for {symbol} ({interval}): {last_err}")


def fetch_candles_fn(symbol: str, interval: str | None = None, limit: int = 60):
    if interval is None:
        df_h1 = fetch_binance_klines(symbol=symbol, interval="1h", limit=limit)
        df_m15 = fetch_binance_klines(symbol=symbol, interval="15m", limit=limit)
        return df_h1, df_m15
    return fetch_binance_klines(symbol=symbol, interval=interval, limit=limit)


def main() -> None:
    if not os.getenv("WHATSAPP_TOKEN") or not os.getenv("PHONE_NUMBER_ID"):
        print("Warning: WHATSAPP_TOKEN or PHONE_NUMBER_ID env var is missing.")
    run_scanner(fetch_candles_fn, SYMBOLS)


if __name__ == "__main__":
    main()
