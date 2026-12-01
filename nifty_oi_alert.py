"""
Nifty OI alert (drops AND spikes) -> Telegram, using the FYERS API.

Modes (chosen by environment variables):
  AUTH_CODE set  -> login mode: exchanges the auth code for tokens and sends
                    the refresh token to Telegram (do this about every 15 days)
  TEST_MODE=true -> fetches the option chain once, reports to Telegram, exits
  otherwise      -> watches OI during market hours and sends alerts
"""
import base64
import hashlib
import json
import os
import sys
import time
from collections import deque
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, unquote, urlsplit

import requests

# ---------- settings ----------
SYMBOL = "NSE:NIFTY50-INDEX"
STRIKECOUNT = 20          # strikes each side of ATM to request (max 50)
POLL_SEC = 300            # one persistent snapshot every five minutes
LOOKBACK_MIN = 15         # compare with snapshot this many minutes ago
TOTAL_DROP_PCT = 3.0      # alert if total CE or PE OI falls by this %
TOTAL_RISE_PCT = 3.0      # alert if total CE or PE OI rises by this %
STRIKE_DROP_PCT = 15.0    # alert if a strike's OI falls by this %
STRIKE_RISE_PCT = 25.0    # alert if a strike's OI rises by this %
STRIKES_AROUND_ATM = 8    # strikes each side of ATM to watch
MIN_STRIKE_OI = 500_000   # ignore thin strikes
COOLDOWN_MIN = 15         # don't repeat the same alert within this time
SKIP_LAST_MIN = 15        # ignore the final minutes (squaring-off noise)

API = "https://api-t1.fyers.in"
IST = ZoneInfo("Asia/Kolkata")

MAX_RUN_MIN = int(os.environ.get("MAX_RUN_MIN", "0") or 0)  # 0 = run forever
TEST_MODE = os.environ.get("TEST_MODE", "").strip().lower() == "true"
AUTH_CODE = os.environ.get("AUTH_CODE", "").strip()
AUTH_MODE = os.environ.get("AUTH_MODE", "monitor").strip().lower()

TOKEN = os.environ.get("TG_TOKEN", "")
CHAT_ID = os.environ.get("TG_CHAT_ID", "")
APP_ID = os.environ.get("FYERS_APP_ID", "").strip()
SECRET = os.environ.get("FYERS_SECRET", "").strip()
PIN = os.environ.get("FYERS_PIN", "").strip()
REFRESH = os.environ.get("FYERS_REFRESH_TOKEN", "").strip()
CALLBACK_URL = os.environ.get("CALLBACK_URL", "").strip()
CALLBACK_SHARED_SECRET = os.environ.get("CALLBACK_SHARED_SECRET", "").strip()
CALLBACK_TOKEN_ID = os.environ.get("CALLBACK_TOKEN_ID", "").strip()

history = deque()        # (timestamp, snapshot)
last_alert = {}          # key -> timestamp
access_token = ""
last_token_time = 0.0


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


# ---------- FYERS auth ----------
def app_hash() -> str:
    return hashlib.sha256(f"{APP_ID}:{SECRET}".encode()).hexdigest()


def clean_code(raw: str) -> str:
    """Accept a bare code, auth_code=... or the complete FYERS redirect URL."""
    raw = raw.strip().strip('"').strip("'")
    if not raw:
        return ""
    # Parse a complete URL first; parse_qs also safely decodes URL-escaped values.
    if "://" in raw:
        values = parse_qs(urlsplit(raw).query).get("auth_code", [])
        if values:
            raw = values[-1]
    elif raw.startswith("auth_code=") or "&auth_code=" in raw or "?auth_code=" in raw:
        values = parse_qs(raw.lstrip("?")).get("auth_code", [])
        if values:
            raw = values[-1]
    return "".join(unquote(raw).split()).strip().strip('"').strip("'")


def _ts(t) -> str:
    return datetime.fromtimestamp(float(t), IST).strftime("%d-%b %H:%M:%S IST")


def diagnose_code(code: str) -> str:
    """Decode the (readable) middle part of the auth code and say what is wrong."""
    out = [f"fingerprint {hashlib.sha256(code.encode()).hexdigest()[:8]}"]
    try:
        part = code.split(".")[1]
        part += "=" * (-len(part) % 4)
        p = json.loads(base64.urlsafe_b64decode(part))
    except Exception as e:
        return "\n".join(out + [f"CANNOT DECODE: not a valid code ({e})"])

    now = time.time()
    out.append("fields: " + ", ".join(sorted(p.keys())))
    verdicts = []
    iat, exp = p.get("iat"), p.get("exp")
    if iat:
        age = int(now - float(iat))
        out.append(f"issued {_ts(iat)} ({age}s before this run)")
        if age > 120:
            verdicts.append(f"OLD CODE: issued {age}s ago (a Fyers reply says "
                            "codes last ~2 min; the code's own expiry is longer)")
    if exp:
        left = int(float(exp) - now)
        out.append(f"expires {_ts(exp)} ({'EXPIRED' if left < 0 else str(left) + 's left'})")
        if left < 0:
            verdicts.append("EXPIRED")
    code_app = str(p.get("app_id") or p.get("client_id") or "")
    mine = APP_ID.split("-")[0]
    if code_app:
        out.append(f"code is for app '{code_app}', your FYERS_APP_ID is '{APP_ID}'")
        if code_app != mine and code_app != APP_ID:
            verdicts.append("WRONG APP: this code was issued for a different app")
    out.append("VERDICT: " + ("; ".join(verdicts) if verdicts else
                "code looks fresh and for the right app (likely already used once)"))
    return "\n".join(out)


def login_with_code(code: str) -> bool:
    global access_token, last_token_time
    attempt = os.environ.get("RUN_ATTEMPT", "1") or "1"
    if attempt != "1":
        msg = (f"This is a RE-RUN (attempt {attempt}). A re-run reuses the OLD "
               "auth_code from the first run, so it can never work. Do NOT "
               "use Re-run: go to Actions > Nifty OI alert > Run workflow "
               "and paste the new code there.")
        print(msg)
        tg(msg)
        return False
    code = clean_code(code)
    if not code:
        msg = ("FYERS login stopped: no auth_code could be extracted. "
               "Paste either the complete redirected URL or the bare auth code "
               "into the fresh_auth_code field.")
        print(msg)
        tg(msg)
        return False

    # Do not reject based on the JWT iat claim. FYERS is authoritative
    # for authorization-code validity; local decoding/time assumptions can
    # produce false "old code" errors. Keep diagnostics for troubleshooting.
    print("FYERS auth code received; proceeding to server-side validation.")

    print("Auth input fingerprint/age (safe metadata only):")
    print(diagnose_code(code), flush=True)
    r = requests.post(
        f"{API}/api/v3/validate-authcode",
        json={"grant_type": "authorization_code",
              "appIdHash": app_hash(), "code": code},
        timeout=15,
    )
    try:
        j = r.json()
    except ValueError:
        j = {"raw": r.text[:200]}
    if j.get("s") != "ok" or not j.get("access_token"):
        msg = (f"FYERS login failed (HTTP {r.status_code}). "
               f"FYERS response: {j.get('message') or 'access token missing'}.\n"
               f"DIAGNOSIS\n{diagnose_code(code)}")
        print(msg)
        tg(msg)
        return False

    # Use the access token returned directly by the documented auth-code flow.
    # Do not depend on the failing legacy refresh-token endpoint.
    access_token = str(j["access_token"]).strip()
    last_token_time = time.time()

    # Validate the refresh token returned by this same successful auth exchange.
    # If FYERS accepts it, deliver it only to the user's configured private Telegram
    # chat so it can be saved as the GitHub Actions secret for future scheduled runs.
    new_refresh = str(j.get("refresh_token") or "").strip()
    if new_refresh:
        try:
            rr = requests.post(
                f"{API}/api/v3/validate-refresh-token",
                json={"grant_type": "refresh_token", "appIdHash": app_hash(),
                      "refresh_token": new_refresh, "pin": PIN},
                timeout=15,
            )
            try:
                rj = rr.json()
            except ValueError:
                rj = {}
            if rj.get("s") == "ok" and rj.get("access_token"):
                tg("FYERS refresh-token test PASSED. Save the refresh token below "
                   "as the GitHub Actions secret FYERS_REFRESH_TOKEN:\\n" + new_refresh)
                print("FYERS refresh-token test PASSED; token sent to configured Telegram chat.")
            else:
                tg("FYERS login and direct access token succeeded, but the refresh-token "
                   "test failed. Future scheduled runs are not yet authenticated. "
                   f"FYERS code: {rj.get('code', 'unknown')}; "
                   f"message: {rj.get('message', 'no refresh-token acceptance')}")
                print("FYERS refresh-token test FAILED; response details sent without token.")
        except requests.RequestException as e:
            tg(f"FYERS login succeeded, but refresh-token validation request failed: {type(e).__name__}")
            print("FYERS refresh-token validation request failed.")
    else:
        tg("FYERS login succeeded, but FYERS did not return a refresh token. "
           "This test confirms only the current-run access token.")
        print("No refresh token returned by auth exchange.")

    tg("FYERS login successful. Direct access token received. "
       "Testing NIFTY option-chain access now; no token is displayed.")
    print("FYERS login successful; direct access token received (value hidden).")
    return True

def refresh_token_diagnostics() -> str:
    """Report safe token-shape metadata only; never print token contents or PIN."""
    out = [f"refresh token present: {'YES' if REFRESH else 'NO'}",
           f"refresh token length: {len(REFRESH)}",
           f"refresh token fingerprint: {hashlib.sha256(REFRESH.encode()).hexdigest()[:8] if REFRESH else 'none'}",
           f"app ID present: {'YES' if APP_ID else 'NO'}",
           f"app secret present: {'YES' if SECRET else 'NO'}",
           f"PIN present: {'YES' if PIN else 'NO'}"]
    if not REFRESH:
        out.append("token format diagnostic: token is empty")
        return "\n".join(out)

    parts = REFRESH.split(".")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    out.append(f"JWT section count: {len(parts)}")
    out.append("token contains whitespace: " + ("YES" if any(ch.isspace() for ch in REFRESH) else "NO"))
    out.append("token has surrounding quote marks: " +
               ("YES" if REFRESH.startswith(('"', "'")) or REFRESH.endswith(('"', "'")) else "NO"))
    if len(parts) == 3:
        out.append("JWT section lengths: " + ", ".join(str(len(part)) for part in parts))
        mods = [len(part) % 4 for part in parts]
        out.append("JWT section length remainders (mod 4): " + ", ".join(str(value) for value in mods))
        invalid_counts = [sum(1 for ch in part if ch not in alphabet) for part in parts]
        out.append("non-base64url character counts by section: " + ", ".join(str(n) for n in invalid_counts))
        unusual = sorted({ord(ch) for ch in REFRESH if ch not in alphabet and ch != "."})
        out.append("non-base64url character code points (metadata only): " +
                   (", ".join(str(n) for n in unusual) if unusual else "none"))
        if any(value == 1 for value in mods):
            out.append("JWT shape check: INVALID section length")
        elif any(invalid_counts):
            out.append("JWT shape check: INVALID characters")
        else:
            out.append("JWT shape check: base64url-compatible")
            try:
                payload = parts[1] + "=" * (-len(parts[1]) % 4)
                claims = json.loads(base64.urlsafe_b64decode(payload))
                out.append("token claim names: " + ", ".join(sorted(claims.keys())))
                if claims.get("iat"):
                    out.append(f"token issued: {_ts(claims['iat'])}")
                if claims.get("exp"):
                    left = int(float(claims["exp"]) - time.time())
                    out.append(f"token expiry: {_ts(claims['exp'])} ({left}s {'remaining' if left >= 0 else 'past'})")
                token_app = str(claims.get("app_id") or claims.get("client_id") or "")
                if token_app:
                    out.append(f"token app identifier matches configured app: {'YES' if token_app in (APP_ID, APP_ID.split('-')[0]) else 'NO'}")
            except Exception as e:
                out.append(f"JWT payload decode: {type(e).__name__}: {e}")
    else:
        out.append("JWT shape check: not a 3-section JWT; may be opaque or incomplete")
    return "\n".join(out)

def get_access_token() -> str:
    global last_token_time
    r = requests.post(
        f"{API}/api/v3/validate-refresh-token",
        json={"grant_type": "refresh_token", "appIdHash": app_hash(),
              "refresh_token": REFRESH, "pin": PIN},
        timeout=15,
    )
    try:
        j = r.json()
    except ValueError:
        j = {"message": "non-JSON response", "body_type": "non-json"}
    last_token_time = time.time()
    if j.get("s") != "ok" or not j.get("access_token"):
        msg = (f"token refresh failed (HTTP {r.status_code}, "
               f"FYERS code {j.get('code', 'unknown')}): "
               f"{j.get('message') or 'authentication rejected'}\\n"
               f"SAFE DIAGNOSTICS\n{refresh_token_diagnostics()}")
        raise RuntimeError(msg)
def get_access_token() -> str:
    global last_token_time
    # Prefer the short-lived access token delivered securely by the Google
    # Apps Script callback. The token itself is never a workflow input/log.
    if CALLBACK_URL and CALLBACK_SHARED_SECRET:
        try:
            response = requests.post(
                CALLBACK_URL,
                json={"action": "get_token",
                      "token_id": CALLBACK_TOKEN_ID,
                      "secret": CALLBACK_SHARED_SECRET},
                timeout=20,
            )
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(
                f"Google callback token retrieval failed ({type(exc).__name__})."
            ) from None
        if (payload.get("ok") or payload.get("success")) and payload.get("access_token"):
            last_token_time = time.time()
            return str(payload["access_token"]).strip()
        # Do not fall back to an old refresh token when callback mode is
        # configured; it can hide a missing/expired daily login.
        raise RuntimeError(
            "No valid FYERS access token is stored for today. "
            "Open the Google FYERS login link and approve today's login. "
            + str(payload.get("error", "Callback token unavailable."))
        )

    r = requests.post(
        f"{API}/api/v3/validate-refresh-token",
        json={"grant_type": "refresh_token", "appIdHash": app_hash(),
              "refresh_token": REFRESH, "pin": PIN},
        timeout=15,
    )
    try:
        j = r.json()
    except ValueError:
        j = {"message": "non-JSON response", "body_type": "non-json"}
    last_token_time = time.time()
    if j.get("s") != "ok" or not j.get("access_token"):
        msg = (f"token refresh failed (HTTP {r.status_code}, "
               f"FYERS code {j.get('code', 'unknown')}): "
               f"{j.get('message') or 'authentication rejected'}\\n"
               f"SAFE DIAGNOSTICS\\n{refresh_token_diagnostics()}")
        raise RuntimeError(msg)
    return j["access_token"]


# ---------- data ----------
def market_open(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    start = dtime(9, 15)
    end_dt = now.replace(hour=15, minute=30, second=0, microsecond=0)
    cutoff = (end_dt.timestamp() - SKIP_LAST_MIN * 60)
    return now.time() >= start and now.timestamp() <= cutoff


def _call_chain() -> dict:
    r = requests.get(
        f"{API}/data/options-chain-v3",
        params={"symbol": SYMBOL, "strikecount": STRIKECOUNT},
        headers={"Authorization": f"{APP_ID}:{access_token}"},
        timeout=15,
    )
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"bad response (HTTP {r.status_code})")


def fetch_chain() -> dict:
    global access_token
    if not access_token:
        access_token = get_access_token()
    j = _call_chain()
    if j.get("s") != "ok":
        # token may have expired: refresh once (at most every 5 minutes)
        if time.time() - last_token_time > 300:
            access_token = get_access_token()
            j = _call_chain()
        if j.get("s") != "ok":
            raise RuntimeError(f"option chain error: {j.get('message') or j}")
    return j["data"]


def build_snapshot(data: dict) -> dict:
    chain = data["optionsChain"]
    under = next((d for d in chain if d.get("strike_price", -1) < 0), {})
    spot = under.get("ltp") or under.get("fp") or 0
    expiry = data["expiryData"][0]["date"] if data.get("expiryData") else "?"

    strikes = {}
    for d in chain:
        k = d.get("strike_price", -1)
        side = d.get("option_type")
        if k < 0 or side not in ("CE", "PE"):
            continue
        strikes.setdefault(k, {"CE": 0, "PE": 0})[side] = d.get("oi", 0) or 0

    ce_total = data.get("callOi") or sum(v["CE"] for v in strikes.values())
    pe_total = data.get("putOi") or sum(v["PE"] for v in strikes.values())
    return {"spot": spot, "expiry": expiry, "ce_total": ce_total,
            "pe_total": pe_total, "strikes": strikes}


def save_snapshot(data: dict, snap: dict) -> None:
    """Append a complete FYERS option-chain snapshot to the current IST day."""
    from pathlib import Path
    now = datetime.now(IST)
    folder = Path("oi_data")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"nifty_oi_{now.date().isoformat()}.jsonl"
    record = {
        "timestamp_ist": now.isoformat(),
        "underlying": SYMBOL,
        "spot": snap.get("spot"),
        "expiry": snap.get("expiry"),
        "call_oi": snap.get("ce_total"),
        "put_oi": snap.get("pe_total"),
        "options_chain": data.get("optionsChain", []),
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")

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
                f"DROP: Total {side} OI down {abs(chg):.1f}% in ~{LOOKBACK_MIN} min "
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
                alerts.append(f"DROP: {k} {side} OI down {abs(chg):.1f}% ({o:,} -> {n:,})")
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
            f"TEST OK: FYERS option chain fetched.\n"
            f"Spot {snap['spot']:,.1f}, expiry {snap['expiry']}\n"
            f"Total CE OI {snap['ce_total']:,}, PE OI {snap['pe_total']:,}\n"
            f"Strikes loaded: {len(snap['strikes'])}"
        )
    except Exception as e:
        msg = f"TEST FAILED: {e}"
    print(msg, flush=True)
    tg(msg)


def main() -> None:
    # A supplied auth code always takes priority over monitor mode.
    # Never fall back to the saved refresh token when the user explicitly
    # selected login but GitHub failed to pass the fresh authorization code.
    if AUTH_MODE == "login" and not AUTH_CODE:
        msg = ("LOGIN MODE SELECTED BUT NO FRESH AUTH CODE REACHED PYTHON. "
               "The workflow input was empty or not mapped. Start a NEW run "
               "and paste the complete FYERS redirect URL into fresh_auth_code. "
               "No saved refresh token will be attempted.")
        print(msg, flush=True)
        tg(msg)
        raise SystemExit(2)

    if AUTH_CODE:
        if not login_with_code(AUTH_CODE):
            raise SystemExit(1)
        if TEST_MODE:
            run_test()
            return
        # A fresh interactive login provides today's access token.
        # Continue straight into monitoring; do not depend on refresh-token validity.
        tg("FYERS daily login successful. Starting today's NIFTY OI monitoring.")
        print("Daily login accepted; starting live OI monitoring.", flush=True)
    elif TEST_MODE:
        run_test()
        return

    tg("NIFTY OI alert started (FYERS)")
    started = time.time()
    warned = False
    first_snapshot_notice = False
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
            chain_data = fetch_chain()
            snap = build_snapshot(chain_data)
            save_snapshot(chain_data, snap)
            if not first_snapshot_notice:
                tg(
                    "NIFTY OI MONITORING ACTIVE\\n"
                    f"FYERS option chain fetched successfully at {now_dt.strftime('%H:%M:%S IST')}\\n"
                    f"Spot {snap['spot']:,.1f} | Expiry {snap['expiry']}\\n"
                    f"Strikes loaded: {len(snap['strikes'])} | CE OI {snap['ce_total']:,} | PE OI {snap['pe_total']:,}"
                )
                first_snapshot_notice = True
            print("ok: saved 5-minute FYERS OI snapshot", now_dt.strftime("%H:%M:%S"),
                  "spot", snap["spot"], flush=True)
            now = time.time()
            history.append((now, snap))

            while history and now - history[0][0] > (LOOKBACK_MIN + 5) * 60:
                history.popleft()

            target = now - LOOKBACK_MIN * 60
            old_ts, old = min(history, key=lambda x: abs(x[0] - target))
            if now - old_ts >= (LOOKBACK_MIN - 2) * 60:
                check(old, snap, now)
            warned = False
        except Exception as e:
            print("error:", e, flush=True)
            if "token" in str(e).lower() and not warned:
                tg(f"NIFTY OI alert problem: {e}\n"
                   "If the FYERS refresh token expired, run the login again.")
                warned = True
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
    
