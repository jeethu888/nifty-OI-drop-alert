"""
Nifty OI alert (drops AND increases) -> Telegram

Polls the NSE option chain, compares OI with a snapshot from LOOKBACK_MIN
minutes ago, and alerts on:
  1. Total CE / PE OI drop or rise (nearest expiry)
  2. Per-strike OI drop or rise near ATM
"""
import os
import time
from collections import deque
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import requests

# ---------- settings ----------
SYMBOL = "NIFTY"
POLL_SEC = 60             # how often to fetch
LOOKBACK_MIN = 15         # compare with snapshot this many minutes ago
TOTAL_DROP_PCT = 3.0      # alert if total CE or PE OI falls by this %
TOTAL_RISE_PCT = 3.0      # alert if total CE or PE OI rises by this %
STRIKE_DROP_PCT = 15.0    # alert if a strike's OI falls by this %
STRIKE_RISE_PCT = 25.0    # alert if a strike's OI rises by this %
STRIKES_AROUND_ATM = 8    # strikes each side of ATM to watch
MIN_STRIKE_OI = 500_000   # ignore thin strikes (contracts, not lots)
COOLDOWN_MIN = 15         # don't repeat the same alert within this time
SKIP_LAST_MIN = 15        # ignore the final minutes (squaring-off noise)

# Set True for a one-time NSE connection test (works on weekends too).
# It fetches once, sends the result to Telegram, then exits.
# Set back to False for normal use.
TEST_MODE = True

MAX_RUN_MIN = int(os.environ.get("MAX_RUN_MIN", "0"))  # 0 = run forever

IST = ZoneInfo("Asia/Kolkata")
TOKEN = os.environ.get("TG_TOKEN", "")
CHAT_ID = os.environ.get("TG_CHAT_ID", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/option-chain",
}

session = requests.Session()
history = deque()        # (timestamp, snapshot)
last_alert = {}          # key -> timestamp


def tg(msg: str) -> None:
    if not TOKEN or not CHAT_ID:
        print("[no telegram creds]", msg)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": msg},
            timeout=10,
        )
    except requests.RequestException as e:
        print("telegram error:", e)


def market_open(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    start = dtime(9, 15)
    end_dt = now.replace(hour=15, minute=30, second=0, microsecond=0)
    cutoff = (end_dt.timestamp() - SKIP_LAST_MIN * 60)
    return now.time() >= start and now.timestamp() <= cutoff


def fetch_chain() -> dict:
    # NSE needs cookies from the homepage first
    session.get("https://www.nseindia.com", headers=HEADERS, timeout=10)
    r = session.get(
        f"https://www.nseindia.com/api/option-chain-indices?symbol={SYMBOL}",
        headers=HEADERS,
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def build_snapshot(data: dict) -> dict:
    rec = data["records"]
    spot = rec["underlyingValue"]
    expiry = rec["expiryDates"][0]  # nearest expiry
    rows = [d for d in rec["data"] if d["expiryDate"] == expiry]

    strikes = {}
    ce_total = pe_total = 0
    for d in rows:
        k = d["strikePrice"]
        ce = d.get("CE", {}).get("openInterest", 0)
        pe = d.get("PE", {}).get("openInterest", 0)
        strikes[k] = {"CE": ce, "PE": pe}
        ce_total += ce
        pe_total += pe

    return {
        "spot": spot,
        "expiry": expiry,
        "ce_total": ce_total,
        "pe_total": pe_total,
        "strikes": strikes,
    }


def pct(old: float, new: float) -> float:
    return (new - old) / old * 100 if old else 0.0


def should_send(key: str, now: float) -> bool:
    if now - last_alert.get(key, 0) < COOLDOWN_MIN * 60:
        return False
    last_alert[key] = now
    return True


def check(old: dict, new: dict, now: float) -> None:
    alerts = []
    spot = new["spot"]

    # 1. total OI (drop or rise)
    for side, key in (("CE", "ce_total"), ("PE", "pe_total")):
        chg = pct(old[key], new[key])
        if chg <= -TOTAL_DROP_PCT and should_send(f"total-{side}-down", now):
            alerts.append(
                f"DROP: Total {side} OI down {chg:.1f}% in ~{LOOKBACK_MIN} min "
                f"({old[key]:,} -> {new[key]:,})"
            )
        elif chg >= TOTAL_RISE_PCT and should_send(f"total-{side}-up", now):
            alerts.append(
                f"SPIKE: Total {side} OI up {chg:.1f}% in ~{LOOKBACK_MIN} min "
                f"({old[key]:,} -> {new[key]:,})"
            )

    # 2. strikes near ATM (drop or rise)
    atm = min(new["strikes"], key=lambda k: abs(k - spot))
    ks = sorted(new["strikes"])
    i = ks.index(atm)
    watch = ks[max(0, i - STRIKES_AROUND_ATM): i + STRIKES_AROUND_ATM + 1]

    for k in watch:
        if k not in old["strikes"]:
            continue
        for side in ("CE", "PE"):
            o = old["strikes"][k][side]
            n = new["strikes"][k][side]
            if o < MIN_STRIKE_OI:
                continue
            chg = pct(o, n)
            if chg <= -STRIKE_DROP_PCT and should_send(f"{k}-{side}-down", now):
                alerts.append(f"DROP: {k} {side} OI down {chg:.1f}% ({o:,} -> {n:,})")
            elif chg >= STRIKE_RISE_PCT and should_send(f"{k}-{side}-up", now):
                alerts.append(f"SPIKE: {k} {side} OI up {chg:.1f}% ({o:,} -> {n:,})")

    if alerts:
        price_move = pct(old["spot"], spot)
        msg = (
            f"NIFTY OI ALERT\n"
            f"Spot {spot:,.1f} ({price_move:+.2f}% vs {LOOKBACK_MIN} min ago)\n"
            f"Expiry {new['expiry']}\n\n" + "\n".join(alerts)
        )
        tg(msg)
        print(msg, flush=True)


def run_test() -> None:
    try:
        snap = build_snapshot(fetch_chain())
        msg = (
            f"TEST OK: NSE data fetched.\n"
            f"Spot {snap['spot']:,.1f}, expiry {snap['expiry']}\n"
            f"Total CE OI {snap['ce_total']:,}, PE OI {snap['pe_total']:,}\n"
            f"(Last available data; market may be closed.)"
        )
    except Exception as e:
        msg = f"TEST FAILED: {e}"
    print(msg, flush=True)
    tg(msg)


def main() -> None:
    if TEST_MODE:
        run_test()
        return
    tg(f"{SYMBOL} OI alert started")
    started = time.time()
    while True:
        if MAX_RUN_MIN and time.time() - started > MAX_RUN_MIN * 60:
            break
        now_dt = datetime.now(IST)
        if now_dt.time() > dtime(15, 30):
            break
        if not market_open(now_dt):
            time.sleep(60)
            continue
        try:
            snap = build_snapshot(fetch_chain())
            print("ok: fetched OI", now_dt.strftime("%H:%M:%S"),
                  "spot", snap["spot"], flush=True)
            now = time.time()
            history.append((now, snap))

            # drop snapshots older than lookback + buffer
            while history and now - history[0][0] > (LOOKBACK_MIN + 5) * 60:
                history.popleft()

            # pick the snapshot closest to LOOKBACK_MIN ago
            target = now - LOOKBACK_MIN * 60
            old_ts, old = min(history, key=lambda x: abs(x[0] - target))
            if now - old_ts >= (LOOKBACK_MIN - 2) * 60:
                check(old, snap, now)
        except Exception as e:  # keep running on NSE hiccups
            print("error:", e, flush=True)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
