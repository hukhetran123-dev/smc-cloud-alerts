import os
import json
from datetime import datetime, timezone
import pandas as pd
import requests

WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
TO_NUMBER = os.getenv("TO_NUMBER", "923326229836")
MAX_ALERTS_PER_DAY = 3
STATE_FILE = "alert_state.json"


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_h1_bias(df_h1: pd.DataFrame) -> str | None:
    if len(df_h1) < 25:
        return None
    prev_high = df_h1["high"].iloc[-21:-1].max()
    prev_low = df_h1["low"].iloc[-21:-1].min()
    close_now = df_h1["close"].iloc[-1]
    if close_now > prev_high:
        return "BUY"
    if close_now < prev_low:
        return "SELL"
    return None


def detect_m15_setup(df_m15: pd.DataFrame, bias: str):
    if len(df_m15) < 25 or bias is None:
        return None
    prev_high = df_m15["high"].iloc[-21:-1].max()
    prev_low = df_m15["low"].iloc[-21:-1].min()
    c_now = df_m15["close"].iloc[-1]

    bull_fvg = df_m15["low"].iloc[-1] > df_m15["high"].iloc[-3]
    bear_fvg = df_m15["high"].iloc[-1] < df_m15["low"].iloc[-3]
    bull_ob = df_m15["close"].iloc[-2] < df_m15["open"].iloc[-2] and df_m15["close"].iloc[-1] > df_m15["high"].iloc[-2]
    bear_ob = df_m15["close"].iloc[-2] > df_m15["open"].iloc[-2] and df_m15["close"].iloc[-1] < df_m15["low"].iloc[-2]

    if bias == "BUY" and c_now > prev_high and (bull_fvg or bull_ob):
        return "BUY", c_now, "H1 Bull + M15 BOS + " + ("FVG" if bull_fvg else "OB")
    if bias == "SELL" and c_now < prev_low and (bear_fvg or bear_ob):
        return "SELL", c_now, "H1 Bear + M15 BOS + " + ("FVG" if bear_fvg else "OB")
    return None


def send_whatsapp(message: str) -> None:
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        print("[Skip WA] Secrets missing")
        return
    url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"},
        json={
            "messaging_product": "whatsapp",
            "to": TO_NUMBER,
            "type": "text",
            "text": {"body": message},
        },
        timeout=15,
    )
    print(f"[WA {r.status_code}] {r.text}")


def run_scanner(fetch_candles_fn, symbols: list[str]) -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state = load_state()
    day_count = state.get("date_counts", {}).get(today, 0)
    sent_keys = set(state.get("sent_keys", []))

    for sym in symbols:
        if day_count >= MAX_ALERTS_PER_DAY:
            print(f"[Cap reached] Max {MAX_ALERTS_PER_DAY} alerts/day done.")
            break

        df_h1, df_m15 = fetch_candles_fn(sym)
        bias = get_h1_bias(df_h1)
        setup = detect_m15_setup(df_m15, bias)
        if not setup:
            continue

        side, price, reason = setup
        key = f"{today}_{sym}_{side}"
        if key in sent_keys:
            continue

        send_whatsapp(
            f"SMC Setup ({day_count + 1}/{MAX_ALERTS_PER_DAY} today)\n"
            f"{side} {sym} @ {price}\n"
            f"{reason}\n"
            f"Verify SL/TP & spread manually."
        )
        sent_keys.add(key)
        day_count += 1

    state["date_counts"] = {today: day_count}
    state["sent_keys"] = list(sent_keys)[-100:]
    save_state(state)
