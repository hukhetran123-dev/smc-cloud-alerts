import json
import os
from datetime import datetime, timezone
import requests
import pandas as pd

ACCOUNT_BALANCE = 10000.0
BASE_RISK_USD = 50.0          # 0.5% default per trade
MAX_DAILY_LOSS_USD = 350.0    # Hard daily loss cap
STATE_FILE = "alert_state.json"

UNIT_VALUE_PER_LOT = {
    "GBPUSD": 100000.0,
    "GBPJPY": 665.0,
    "XAUUSD": 100.0,
    "US100": 1.0,
    "US500": 1.0,
    "BTCUSD": 1.0,
}


def load_state(path: str = STATE_FILE) -> dict:
    if not os.path.exists(path):
        return {"dates": {}, "sent_keys": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict, path: str = STATE_FILE) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_daily_loss(state: dict, date_str: str) -> float:
    return float(state.get("dates", {}).get(date_str, {}).get("realized_loss_usd", 0.0))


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


def has_displacement_and_fvg(df_m15: pd.DataFrame, bias: str) -> bool:
    if len(df_m15) < 4:
        return False
    c1 = df_m15.iloc[-3]
    c3 = df_m15.iloc[-1]
    body = abs(float(c3["close"]) - float(c3["open"]))
    rng = max(float(c3["high"]) - float(c3["low"]), 1e-9)
    strong_body = (body / rng) >= 0.55

    if bias == "BUY":
        bullish_fvg = float(c1["high"]) < float(c3["low"])
        return float(c3["close"]) > float(c3["open"]) and strong_body and bullish_fvg

    bearish_fvg = float(c1["low"]) > float(c3["high"])
    return float(c3["close"]) < float(c3["open"]) and strong_body and bearish_fvg


def detect_setup(df_h1: pd.DataFrame, df_1d: pd.DataFrame | None, df_m15: pd.DataFrame, bias: str):
    if bias not in ("BUY", "SELL") or len(df_m15) < 10:
        return None

    levels = get_liquidity_levels(df_h1, df_1d, df_m15)
    last = df_m15.iloc[-1]
    prev = df_m15.iloc[-2]
    entry = float(last["close"])

    if not has_displacement_and_fvg(df_m15, bias):
        return None

    if bias == "BUY":
        for name in ("PWL", "PDL", "ASIA_LOW", "H1_SWING_LOW"):
            lvl = levels.get(name)
            if lvl is None:
                continue
            swept = (float(last["low"]) < lvl and float(last["close"]) > lvl) or (
                float(prev["low"]) < lvl and float(prev["close"]) > lvl
            )
            cont = float(last["close"]) > float(prev["high"])
            if swept and cont:
                sl = min(float(last["low"]), float(prev["low"]), lvl)
                return {"direction": "BUY", "tag": f"{name}_SWEEP_CONT", "entry": entry, "sl": sl}

    if bias == "SELL":
        for name in ("PWH", "PDH", "ASIA_HIGH", "H1_SWING_HIGH"):
            lvl = levels.get(name)
            if lvl is None:
                continue
            swept = (float(last["high"]) > lvl and float(last["close"]) < lvl) or (
                float(prev["high"]) > lvl and float(prev["close"]) < lvl
            )
            cont = float(last["close"]) < float(prev["low"])
            if swept and cont:
                sl = max(float(last["high"]), float(prev["high"]), lvl)
                return {"direction": "SELL", "tag": f"{name}_SWEEP_CONT", "entry": entry, "sl": sl}

    return None


def calculate_risk_plan(pair: str, direction: str, entry: float, sl: float, state: dict) -> dict | None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily_loss = get_daily_loss(state, today)
    remaining = round(MAX_DAILY_LOSS_USD - daily_loss, 2)
    if remaining <= 0:
        return None

    risk_usd = min(BASE_RISK_USD, remaining)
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

    return {
        "risk_usd": risk_usd,
        "risk_pct": round((risk_usd / ACCOUNT_BALANCE) * 100, 2),
        "daily_loss": daily_loss,
        "remaining": remaining,
        "lot_size": lot_size,
        "tp1": round(tp1, 5),
        "tp2": round(tp2, 5),
        "profit_tp1": round(risk_usd * 2.0, 2),
        "profit_tp2": round(risk_usd * 3.0, 2),
    }


def send_whatsapp(message: str) -> None:
    token = os.getenv("WHATSAPP_TOKEN")
    phone_id = os.getenv("PHONE_NUMBER_ID")
    to_number = os.getenv("+923326229836")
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


def run_scanner(fetch_candles_fn, symbols: list[str]) -> None:
    state = load_state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sent_keys = set(state.get("sent_keys", []))

    for symbol in symbols:
        try:
            df_h1, df_m15 = fetch_candles_fn(symbol)
            try:
                df_1d = fetch_candles_fn(symbol, "1d", 15)
            except Exception:
                df_1d = None

            bias = get_h1_bias(df_h1)
            setup = detect_setup(df_h1, df_1d, df_m15, bias)

            if not setup:
                print(f"[{symbol}] bias={bias} | no setup")
                continue

            plan = calculate_risk_plan(symbol, setup["direction"], setup["entry"], setup["sl"], state)
            if not plan:
                print(f"[{symbol}] bias={bias} | daily loss cap reached")
                continue

            key = f"{today}_{symbol}_{setup['direction']}_{setup['tag']}"
            if key in sent_keys:
                print(f"[{symbol}] Duplicate skipped ({key})")
                continue

            msg = (
                f"SMC SETUP: {symbol} ({setup['direction']})\n"
                f"Liquidity: {setup['tag']}\n"
                f"Entry: {round(setup['entry'], 5)}\n"
                f"SL: {round(setup['sl'], 5)} (-${plan['risk_usd']:.2f} | {plan['risk_pct']}%)\n"
                f"TP1 (1:2): {plan['tp1']} (+${plan['profit_tp1']:.2f})\n"
                f"TP2 (1:3): {plan['tp2']} (+${plan['profit_tp2']:.2f})\n"
                f"Lot: {plan['lot_size']}\n"
                f"Daily Loss: ${plan['daily_loss']:.2f} / ${MAX_DAILY_LOSS_USD:.0f} (Left: ${plan['remaining']:.2f})"
            )

            send_whatsapp(msg)
            sent_keys.add(key)
            state["sent_keys"] = sorted(sent_keys)[-300:]
            day_rec = state.setdefault("dates", {}).setdefault(today, {"alerts": 0, "realized_loss_usd": 0.0})
            day_rec["alerts"] = int(day_rec.get("alerts", 0)) + 1

        except Exception as exc:
            print(f"[{symbol}] ERROR: {exc}")

    save_state(state)
