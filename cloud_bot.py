import json
import os
from datetime import datetime, timezone
import pandas as pd
import requests

WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "").strip()
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "").strip()
TO_NUMBER = os.getenv("TO_NUMBER", "923326229836").strip()
MAX_ALERTS_PER_DAY = int(os.getenv("MAX_ALERTS_PER_DAY", "10"))
STATE_FILE = os.getenv("STATE_FILE", "alert_state.json")


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as exc:
        print(f"[State WARN] {exc}")


def _fmt_price(val: float) -> str:
    if val >= 100:
        return f"{val:.2f}"
    if val >= 1:
        return f"{val:.4f}"
    return f"{val:.6f}"


def get_h1_bias(df_h1: pd.DataFrame) -> str | None:
    if df_h1 is None or len(df_h1) < 25:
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
    if df_m15 is None or len(df_m15) < 25 or bias is None:
        return None
    prev_high = df_m15["high"].iloc[-21:-1].max()
    prev_low = df_m15["low"].iloc[-21:-1].min()
    c_now = df_m15["close"].iloc[-1]

    bull_fvg = df_m15["low"].iloc[-1] > df_m15["high"].iloc[-3]
    bear_fvg = df_m15["high"].iloc[-1] < df_m15["low"].iloc[-3]
    bull_ob = (
        df_m15["close"].iloc[-2] < df_m15["open"].iloc[-2]
        and df_m15["close"].iloc[-1] > df_m15["high"].iloc[-2]
    )
    bear_ob = (
        df_m15["close"].iloc[-2] > df_m15["open"].iloc[-2]
        and df_m15["close"].iloc[-1] < df_m15["low"].iloc[-2]
    )

    if bias == "BUY" and c_now > prev_high and (bull_fvg or bull_ob):
        return "BUY", c_now, "H1 Bull + M15 BOS + " + ("FVG" if bull_fvg else "OB")
    if bias == "SELL" and c_now < prev_low and (bear_fvg or bear_ob):
        return "SELL", c_now, "H1 Bear + M15 BOS + " + ("FVG" if bear_fvg else "OB")
    return None


def _ensure_utc_df(df_m15: pd.DataFrame) -> pd.DataFrame | None:
    if df_m15 is None or df_m15.empty:
        return None
    df = df_m15.copy()
    if not isinstance(df.index, pd.DatetimeIndex):
        for col in ("open_time", "timestamp", "time", "datetime"):
            if col in df.columns:
                df[col] = pd.to_datetime(df[col], utc=True, errors="coerce")
                df = df.dropna(subset=[col]).set_index(col)
                break
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df.sort_index()


def get_killzone(now_utc: datetime) -> str | None:
    mins = now_utc.hour * 60 + now_utc.minute
    if 7 * 60 <= mins <= 10 * 60:
        return "LONDON"
    if 12 * 60 <= mins <= 16 * 60:
        return "NY"
    return None


def check_asia_liquidity_sweep(df_m15: pd.DataFrame, side: str, now_utc: datetime):
    session = get_killzone(now_utc)
    if not session:
        return None

    df = _ensure_utc_df(df_m15)
    if df is None:
        return None

    today_str = now_utc.strftime("%Y-%m-%d")
    day_df = df[df.index.strftime("%Y-%m-%d") == today_str]
    asia_df = day_df.between_time("00:00", "06:00")
    if asia_df.empty:
        return None

    asia_high = float(asia_df["high"].max())
    asia_low = float(asia_df["low"].min())

    post_asia = day_df.between_time("06:00", "23:59")
    if post_asia.empty:
        return None

    recent = post_asia.tail(8)
    swept_low = (recent["low"] < asia_low).any() and float(recent["close"].iloc[-1]) > asia_low
    swept_high = (recent["high"] > asia_high).any() and float(recent["close"].iloc[-1]) < asia_high

    if side == "BUY" and swept_low:
        return f"{session} swept Asia Low ({_fmt_price(asia_low)})"
    if side == "SELL" and swept_high:
        return f"{session} swept Asia High ({_fmt_price(asia_high)})"
    return None


def send_whatsapp(message: str) -> None:
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID or not TO_NUMBER:
        print("[Skip WA] Secrets missing")
        return
    url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
    r = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {WHATSAPP_TOKEN}",
            "Content-Type": "application/json",
        },
        json={
            "messaging_product": "whatsapp",
            "to": TO_NUMBER,
            "type": "text",
            "text": {"body": message},
        },
        timeout=15,
    )
    print(f"[WA {r.status_code}] {r.text}")


def run_scanner(fetch_candles_fn, symbols: list[str], require_sweep: bool = True) -> None:
    now_utc = datetime.now(timezone.utc)
    today = now_utc.strftime("%Y-%m-%d")
    state = load_state()
    date_counts = dict(state.get("date_counts", {}))
    day_count = int(date_counts.get(today, 0))
    sent_keys = set(state.get("sent_keys", []))

    for sym in symbols:
        if day_count >= MAX_ALERTS_PER_DAY:
            print(f"[Cap reached] Max {MAX_ALERTS_PER_DAY} alerts/day done.")
            break

        try:
            df_h1, df_m15 = fetch_candles_fn(sym)
            bias = get_h1_bias(df_h1)
            setup = detect_m15_setup(df_m15, bias)
            if not setup:
                print(f"[{sym}] bias={bias} | no setup")
                continue

            side, price, reason = setup
            sweep_note = check_asia_liquidity_sweep(df_m15, side, now_utc)
            if require_sweep and not sweep_note:
                print(f"[{sym}] {side} setup, but no Asia sweep in killzone")
                continue

            key = f"{today}_{sym}_{side}_{sweep_note or 'NO_SWEEP'}"
            if key in sent_keys:
                print(f"[{sym}] Duplicate skipped ({key})")
                continue

            extra = f"\nLiquidity: {sweep_note}" if sweep_note else ""
            send_whatsapp(
                f"SMC Setup ({day_count + 1}/{MAX_ALERTS_PER_DAY} today)\n"
                f"{side} {sym} @ {_fmt_price(float(price))}\n"
                f"{reason}{extra}\n"
                f"Verify SL/TP & spread manually."
            )
            sent_keys.add(key)
            day_count += 1
        except Exception as exc:
            print(f"[{sym}] ERROR: {exc}")

    date_counts[today] = day_count
    state["date_counts"] = date_counts
    state["sent_keys"] = list(sent_keys)[-100:]
    save_state(state)
