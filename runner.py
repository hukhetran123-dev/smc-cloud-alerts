import os
import pandas as pd
import requests
from cloud_bot import run_scanner

SYMBOLS = ["BTCUSDT"]


def fetch_binance_klines(symbol: str, interval: str, limit: int = 60) -> pd.DataFrame:
    url = "https://api.binance.com/api/v3/klines"
    r = requests.get(
        url,
        params={"symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    df = pd.DataFrame(
        rows,
        columns=[
            "open_time", "open", "high", "low", "close", "volume",
            "close_time", "qv", "trades", "tb_base", "tb_quote", "ignore",
        ],
    )
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    return df


def fetch_candles_fn(symbol: str):
    df_h1 = fetch_binance_klines(symbol, "1h", 60)
    df_m15 = fetch_binance_klines(symbol, "15m", 60)
    return df_h1, df_m15


if __name__ == "__main__":
    if not os.getenv("WHATSAPP_TOKEN") or not os.getenv("PHONE_NUMBER_ID"):
        print("[Warning] WHATSAPP_TOKEN ya PHONE_NUMBER_ID set nahi hai.")
    run_scanner(fetch_candles_fn, SYMBOLS)
