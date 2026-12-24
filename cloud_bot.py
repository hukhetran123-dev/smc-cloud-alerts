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
def calculate_risk_plan(pair: str, direction: str, entry: float, sl: float, state: dict, today: str) -> dict | None:
    daily_pnl = get_daily_pnl(state, today)
    remaining_loss_budget = round(MAX_DAILY_LOSS_USD + daily_pnl, 2)
    if remaining_loss_budget <= 0:
        return None

    risk_usd = min(BASE_RISK_USD, remaining_loss_budget)
    sl_dist = abs(entry - sl)
    if sl_dist <= 0:
        return None

    unit_val = UNIT_VALUE_PER_LOT.get(pair.upper(), 1.0)
    lot_size = max(0.01, round(risk_usd / (sl_dist * unit_val), 2))

    if direction == "BUY":
        tp1 = entry + (sl_dist * 2.0)
        tp2 = entry + (sl_dist * 3.0)
    else:
        tp1 = entry - (sl_dist * 2.0)
        tp2 = entry - (sl_dist * 3.0)

    profit_status = "NORMAL"
    if daily_pnl >= SOFT_DAILY_PROFIT_MAX:
        profit_status = "SOFT_TARGET_EXCEEDED"
    elif daily_pnl >= SOFT_DAILY_PROFIT_MIN:
        profit_status = "SOFT_TARGET_HIT"

    return {
        "risk_usd": risk_usd,
        "risk_pct": round((risk_usd / ACCOUNT_BALANCE) * 100, 2),
        "daily_pnl": daily_pnl,
        "remaining_loss_budget": remaining_loss_budget,
        "profit_status": profit_status,
        "lot_size": lot_size,
        "tp1": round(tp1, 5),
        "tp2": round(tp2, 5),
        "profit_tp1": round(risk_usd * 2.0, 2),
        "profit_tp2": round(risk_usd * 3.0, 2),
    }


def send_whatsapp(message: str) -> None:
    token = os.getenv("WHATSAPP_TOKEN")
    phone_id = os.getenv("PHONE_NUMBER_ID")
    to_number = os.getenv("TO_NUMBER")
    if not (token and phone_id and to_number):
        print("[Skip WA] Secrets missing")
        return

    url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={
            "messaging_product": "whatsapp",
            "to": to_number,
            "type": "text",
            "text": {"body": message},
        },
        timeout=20,
    )
    print(f"[WA {resp.status_code}] {resp.text[:160]}")


def run_scanner(fetch_candles_fn, symbols: list[str], config: dict | None = None) -> None:
    state = load_state()
    now_utc = datetime.now(timezone.utc)
    today = now_utc.strftime("%Y-%m-%d")
    session_tag = get_session_tag(now_utc)
    day_rec = get_day_record(state, today)
    sent_keys = set(state.get("sent_keys", []))

    daily_pnl = get_daily_pnl(state, today)
    if daily_pnl <= -MAX_DAILY_LOSS_USD:
        print(f"[STOP] Daily loss cap hit ({daily_pnl:.2f} <= -{MAX_DAILY_LOSS_USD:.0f})")
        return

    for symbol in symbols:
        try:
            if int(day_rec.get("alerts", 0)) >= MAX_DAILY_TRADES:
                print(f"[{symbol}] Daily trade ceiling reached ({MAX_DAILY_TRADES})")
                break

            df_h1, df_m15 = fetch_candles_fn(symbol)
            try:
                df_1d = fetch_candles_fn(symbol, "1d", 15)
            except Exception:
                df_1d = None

            bias = get_h1_bias(df_h1)
            smc_setup = detect_smc_setup(df_h1, df_1d, df_m15, bias)
            ict_setup = detect_ict_silver_bullet_setup(symbol, df_h1, df_1d, df_m15, now_utc)
            setup, mode = resolve_combined_setup(smc_setup, ict_setup)

            if not setup:
                print(f"[{symbol}] bias={bias} | mode={mode}")
                continue

            plan = calculate_risk_plan(symbol, setup["direction"], setup["entry"], setup["sl"], state, today)
            if not plan:
                print(f"[{symbol}] bias={bias} | daily loss cap reached")
                continue

            session_key = f"{today}_{symbol}_{session_tag}"
            alert_key = f"{today}_{symbol}_{setup['source']}_{setup['direction']}"
            if session_key in sent_keys or alert_key in sent_keys:
                print(f"[{symbol}] Duplicate skipped ({session_key})")
                continue

            pnl_line = (
                f"Daily P&L: ${plan['daily_pnl']:+.2f} "
                f"(Loss Left: ${plan['remaining_loss_budget']:.2f} | "
                f"Soft Target: +${SOFT_DAILY_PROFIT_MIN:.0f}-+${SOFT_DAILY_PROFIT_MAX:.0f})"
            )
            if plan["profit_status"] != "NORMAL":
                pnl_line += f"\nNote: {plan['profit_status']} (consider stopping for day)"

            msg = (
                f"{setup['source']} SETUP: {symbol} ({setup['direction']})\n"
                f"Session: {session_tag} | Tag: {setup['tag']}\n"
                f"Entry: {round(setup['entry'], 5)}\n"
                f"SL: {round(setup['sl'], 5)} (-${plan['risk_usd']:.2f} | {plan['risk_pct']}%)\n"
                f"TP1 (1:2): {plan['tp1']} (+${plan['profit_tp1']:.2f})\n"
                f"TP2 (1:3): {plan['tp2']} (+${plan['profit_tp2']:.2f})\n"
                f"Lot: {plan['lot_size']}\n"
                f"{pnl_line}"
            )

            send_whatsapp(msg)
            sent_keys.add(session_key)
            sent_keys.add(alert_key)
            state["sent_keys"] = sorted(sent_keys)[-400:]
            day_rec["alerts"] = int(day_rec.get("alerts", 0)) + 1
            day_rec.setdefault("sessions", {})[session_tag] = int(day_rec.get("sessions", {}).get(session_tag, 0)) + 1

        except Exception as exc:
            print(f"[{symbol}] ERROR: {exc}")

    save_state(state)
