import json
import os
from datetime import datetime, timezone
import requests
import pandas as pd

ACCOUNT_BALANCE = 10000.0
BASE_RISK_USD = 50.0              # 0.5% default per trade
MAX_DAILY_LOSS_USD = 350.0        # Hard daily loss cap (-$350)
SOFT_DAILY_PROFIT_MIN = 300.0     # Soft daily profit target lower bound
SOFT_DAILY_PROFIT_MAX = 500.0     # Soft daily profit target upper bound
TARGET_DAILY_TRADES = (3, 5)
MAX_DAILY_TRADES = 10
STATE_FILE = "alert_state.json"

UNIT_VALUE_PER_LOT = {
    "GBPUSD": 100000.0,
    "GBPJPY": 665.0,
    "XAUUSD": 100.0,
    "US100": 1.0,
    "US500": 1.0,
    "BTCUSD": 1.0,
}

# UTC windows for ICT Killzones / Silver Bullet
ICT_WINDOWS_UTC = (
    ("LDN_KZ", 7, 10),
    ("NY_SB", 13, 16),
)


def load_state(path: str = STATE_FILE) -> dict:
    if not os.path.exists(path):
        return {"dates": {}, "sent_keys": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict, path: str = STATE_FILE) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_day_record(state: dict, date_str: str) -> dict:
    rec = state.setdefault("dates", {}).setdefault(
        date_str,
        {
            "alerts": 0,
            "realized_pnl_usd": 0.0,
            "realized_loss_usd": 0.0,
            "sessions": {},
        },
    )
    if "realized_pnl_usd" not in rec:
        legacy_loss = float(rec.get("realized_loss_usd", 0.0))
        rec["realized_pnl_usd"] = -abs(legacy_loss)
    return rec


def get_daily_pnl(state: dict, date_str: str) -> float:
    return float(get_day_record(state, date_str).get("realized_pnl_usd", 0.0))


def get_session_tag(now_utc: datetime) -> str:
    h = now_utc.hour
    for name, start_h, end_h in ICT_WINDOWS_UTC:
        if start_h <= h < end_h:
            return name
    if 0 <= h < 7:
        return "ASIA"
    if 7 <= h < 13:
        return "LONDON"
    if 13 <= h < 21:
        return "NEW_YORK"
    return "OFF_HOURS"


def in_ict_window(now_utc: datetime) -> str | None:
    h = now_utc.hour
    for name, start_h, end_h in ICT_WINDOWS_UTC:
        if start_h <= h < end_h:
            return name
    return None


def get_h1_bias(df_h1: pd.DataFrame) -> str | None:
    if df_h1 is None or len(df_h1) < 25:
        return None
    recent_high = float(df_h1["high"].iloc[-21:-1].max())
    recent_low = float(df_h1["low"].iloc[-21:-1].min())
    last_close = float(df_h1["close"].iloc[-1])

    if last_close > recent_high:
        return "BUY"
    if last_close < recent_low:
        return "SELL"
    return None


def get_asia_range(df_m15: pd.DataFrame) -> tuple[float | None, float | None]:
    if df_m15 is None or df_m15.empty:
        return None, None
    asia = df_m15[df_m15.index.hour.isin([0, 1, 2, 3, 4, 5, 6])]
    if asia.empty:
        return None, None
    return float(asia["high"].max()), float(asia["low"].min())


def get_liquidity_levels(df_h1: pd.DataFrame, df_1d: pd.DataFrame | None, df_m15: pd.DataFrame) -> dict:
    levels = {}
    if df_1d is not None and len(df_1d) >= 2:
        prev_day = df_1d.iloc[-2]
        levels["PDH"] = float(prev_day["high"])
        levels["PDL"] = float(prev_day["low"])

    if df_1d is not None and len(df_1d) >= 7:
        prev_week = df_1d.iloc[-6:-1]
        levels["PWH"] = float(prev_week["high"].max())
        levels["PWL"] = float(prev_week["low"].min())

    if df_h1 is not None and len(df_h1) >= 25:
        recent_1h = df_h1.iloc[-25:-1]
        levels["H1_SWING_HIGH"] = float(recent_1h["high"].max())
        levels["H1_SWING_LOW"] = float(recent_1h["low"].min())

    asia_high, asia_low = get_asia_range(df_m15)
    if asia_high is not None:
        levels["ASIA_HIGH"] = asia_high
    if asia_low is not None:
        levels["ASIA_LOW"] = asia_low

    return levels


def has_displacement_or_fvg(df_m15: pd.DataFrame, bias: str) -> bool:
    if len(df_m15) < 4:
        return False
    c1 = df_m15.iloc[-3]
    c3 = df_m15.iloc[-1]
    body = abs(float(c3["close"]) - float(c3["open"]))
    rng = max(float(c3["high"]) - float(c3["low"]), 1e-9)
    strong_body = (body / rng) >= 0.40

    if bias == "BUY":
        bullish_fvg = float(c1["high"]) < float(c3["low"])
        return float(c3["close"]) > float(c3["open"]) and (strong_body or bullish_fvg)

    bearish_fvg = float(c1["low"]) > float(c3["high"])
    return float(c3["close"]) < float(c3["open"]) and (strong_body or bearish_fvg)


def detect_smc_setup(df_h1: pd.DataFrame, df_1d: pd.DataFrame | None, df_m15: pd.DataFrame, bias: str | None) -> dict | None:
    if bias not in ("BUY", "SELL") or len(df_m15) < 10:
        return None
    if not has_displacement_or_fvg(df_m15, bias):
        return None

    levels = get_liquidity_levels(df_h1, df_1d, df_m15)
    window = df_m15.iloc[-4:-1]
    last = df_m15.iloc[-1]
    prev = df_m15.iloc[-2]
    entry = float(last["close"])

    if bias == "BUY":
        for name in ("PWL", "PDL", "ASIA_LOW", "H1_SWING_LOW"):
            lvl = levels.get(name)
            if lvl is None:
                continue
            swept = float(window["low"].min()) < lvl and float(last["close"]) > lvl
            cont = float(last["close"]) > float(prev["close"])
            if swept and cont:
                sl = min(float(window["low"].min()), float(last["low"]), lvl)
                return {
                    "source": "SMC",
                    "direction": "BUY",
                    "tag": f"{name}_SMC_SWEEP",
                    "entry": entry,
                    "sl": sl,
                }

    if bias == "SELL":
        for name in ("PWH", "PDH", "ASIA_HIGH", "H1_SWING_HIGH"):
            lvl = levels.get(name)
            if lvl is None:
                continue
            swept = float(window["high"].max()) > lvl and float(last["close"]) < lvl
            cont = float(last["close"]) < float(prev["close"])
            if swept and cont:
                sl = max(float(window["high"].max()), float(last["high"]), lvl)
                return {
                    "source": "SMC",
                    "direction": "SELL",
                    "tag": f"{name}_SMC_SWEEP",
                    "entry": entry,
                    "sl": sl,
                }

    return None


def detect_ict_silver_bullet_setup(
    symbol: str,
    df_h1: pd.DataFrame,
    df_1d: pd.DataFrame | None,
    df_m15: pd.DataFrame,
    now_utc: datetime,
) -> dict | None:
    window_name = in_ict_window(now_utc)
    if window_name is None and symbol.upper() != "BTCUSD":
        return None
    if len(df_m15) < 12:
        return None

    levels = get_liquidity_levels(df_h1, df_1d, df_m15)
    recent_high = float(df_m15["high"].iloc[-6:-1].max())
    recent_low = float(df_m15["low"].iloc[-6:-1].min())
    last = df_m15.iloc[-1]
    entry = float(last["close"])
    tag_prefix = window_name or "CRYPTO_24_7"

    # Bullish ICT Silver Bullet: sweep low + bullish FVG/displacement
    bull_lvl = levels.get("ASIA_LOW") or levels.get("PDL") or recent_low
    if float(df_m15["low"].iloc[-4:-1].min()) < bull_lvl and entry > bull_lvl and has_displacement_or_fvg(df_m15, "BUY"):
        sl = min(float(df_m15["low"].iloc[-4:-1].min()), bull_lvl)
        return {
            "source": "ICT",
            "direction": "BUY",
            "tag": f"{tag_prefix}_SB_BUY",
            "entry": entry,
            "sl": sl,
        }

    # Bearish ICT Silver Bullet: sweep high + bearish FVG/displacement
    bear_lvl = levels.get("ASIA_HIGH") or levels.get("PDH") or recent_high
    if float(df_m15["high"].iloc[-4:-1].max()) > bear_lvl and entry < bear_lvl and has_displacement_or_fvg(df_m15, "SELL"):
        sl = max(float(df_m15["high"].iloc[-4:-1].max()), bear_lvl)
        return {
            "source": "ICT",
            "direction": "SELL",
            "tag": f"{tag_prefix}_SB_SELL",
            "entry": entry,
            "sl": sl,
        }

    return None


def resolve_combined_setup(smc_setup: dict | None, ict_setup: dict | None) -> tuple[dict | None, str]:
    if smc_setup and ict_setup:
        if smc_setup["direction"] != ict_setup["direction"]:
            return None, "OPPOSITE_SKIP"
        entry = smc_setup["entry"]
        if smc_setup["direction"] == "BUY":
            sl = min(smc_setup["sl"], ict_setup["sl"])
        else:
            sl = max(smc_setup["sl"], ict_setup["sl"])
        return {
            "source": "SMC+ICT (A+)",
            "direction": smc_setup["direction"],
            "tag": f"{smc_setup['tag']}__{ict_setup['tag']}",
            "entry": entry,
            "sl": sl,
        }, "COMBINED"

    if smc_setup:
        return smc_setup, "SMC_ONLY"
    if ict_setup:
        return ict_setup, "ICT_ONLY"
    return None, "NO_SETUP"
