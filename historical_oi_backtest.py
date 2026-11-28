import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

API = "https://api-t1.fyers.in"
IST = ZoneInfo("Asia/Kolkata")
UNDERLYING = "NSE:NIFTY50-INDEX"
APP_ID = os.environ["FYERS_APP_ID"].strip()
APP_SECRET = os.environ["FYERS_SECRET"].strip()
AUTH_CODE_RAW = os.environ.get("AUTH_CODE", "").strip()
RUN_ATTEMPT = os.environ.get("RUN_ATTEMPT", "1")
DATA_DIR = Path("backtest_data")
DATA_DIR.mkdir(exist_ok=True)


def clean_code(raw):
    raw = raw.strip().strip('"').strip("'")
    if "auth_code=" in raw:
        raw = raw.rsplit("auth_code=", 1)[1]
    raw = raw.split("&", 1)[0]
    return "".join(raw.split())


def get_token():
    if not AUTH_CODE_RAW:
        raise RuntimeError("Missing fresh FYERS auth code. Start this workflow with a new redirect URL.")
    if RUN_ATTEMPT != "1":
        raise RuntimeError("Do not use GitHub Re-run for authentication. Start a new workflow run with a fresh FYERS login.")
    app_hash = hashlib.sha256(f"{APP_ID}:{APP_SECRET}".encode()).hexdigest()
    response = requests.post(
        f"{API}/api/v3/validate-authcode",
        json={"grant_type": "authorization_code", "appIdHash": app_hash,
              "code": clean_code(AUTH_CODE_RAW)},
        timeout=20,
    )
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError(f"FYERS authentication returned non-JSON HTTP {response.status_code}.")
    if payload.get("s") != "ok" or not payload.get("access_token"):
        raise RuntimeError(f"FYERS login failed (HTTP {response.status_code}): {payload.get('message', 'access token missing')}")
    print("FYERS authentication successful. Access token kept in memory.")
    return payload["access_token"]


def api_get(path, token, params):
    response = requests.get(
        f"{API}{path}",
        params=params,
        headers={"Authorization": f"{APP_ID}:{token}"},
        timeout=45,
    )
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError(f"FYERS returned non-JSON HTTP {response.status_code} for {path}.")
    if response.status_code >= 400 or payload.get("s") == "error":
        raise RuntimeError(
            f"FYERS API error for {path}: HTTP {response.status_code}, "
            f"code {payload.get('code', 'unknown')}, {payload.get('message', 'unknown error')}"
        )
    return payload


def ist_date(epoch):
    return datetime.fromtimestamp(int(epoch), IST).date().isoformat()


def fetch_spot_history(token):
    today = datetime.now(IST).date()
    from_date = (today - timedelta(days=50)).isoformat()
    to_date = today.isoformat()
    payload = api_get("/data/history", token, {
        "symbol": UNDERLYING, "resolution": "5", "date_format": "1",
        "range_from": from_date, "range_to": to_date
    })
    candles = payload.get("candles") or []
    if not candles:
        raise RuntimeError("FYERS returned no NIFTY 5-minute spot candles for the requested window.")
    sessions = sorted({ist_date(row[0]) for row in candles if row and len(row) >= 6})
    if len(sessions) < 20:
        raise RuntimeError(f"Only {len(sessions)} NIFTY trading sessions were returned; need 20.")
    selected_sessions = sessions[-20:]
    start_date, end_date = selected_sessions[0], selected_sessions[-1]
    selected_candles = [row for row in candles if ist_date(row[0]) in set(selected_sessions)]
    print(f"Backtest window: {start_date} to {end_date} ({len(selected_sessions)} sessions)")
    return selected_sessions, selected_candles, start_date, end_date


def get_expiries(token, start_date, end_date):
    # The expiry-dates endpoint is queried only through the last completed
    # trading session. The current active expiry is added separately from
    # the live option-chain response, so requesting future dates is unnecessary
    # and can be rejected by FYERS with HTTP 422 / code -50.
    payload = api_get("/data/history/fno/expired/expiry-dates", token, {
        "symbol": UNDERLYING, "range_from": start_date,
        "range_to": end_date, "date_format": "1"
    })
    dates = (payload.get("data") or {}).get("expiry_dates", {}).get("options", [])
    dates = sorted({str(x)[:10] for x in dates})
    if not dates:
        raise RuntimeError("FYERS returned no NIFTY option expiry dates for the 20-session window.")
    return dates


def group_sessions(sessions, expiries):
    groups = {}
    for session in sessions:
        next_expiry = next((e for e in expiries if e >= session), None)
        if next_expiry:
            groups.setdefault(next_expiry, []).append(session)
    return groups


def parse_symbol(symbol):
    # FYERS option symbols contain an expiry code before the strike:
    # weekly:  NSE:NIFTY26N0325700CE  -> 25700 CE
    # monthly: NSE:NIFTY26NOV25700CE -> 25700 CE
    # Strip the expiry prefix first; the old trailing-digits regex incorrectly
    # treated the year/month/day as part of the strike.
    text = str(symbol).split(":")[-1]
    if not text.startswith("NIFTY"):
        return None
    body = text[len("NIFTY"):]
    match = re.fullmatch(r"(?:\d{2}[A-Z]\d{2}|\d{2}[A-Z]{3})(\d+(?:\.\d+)?)(CE|PE)", body)
    if not match:
        return None
    strike = float(match.group(1))
    return strike, match.group(2)


def contract_symbols_for_expiry(token, expiry):
    payload = api_get("/data/history/fno/expired/underlying-symbols", token, {
        "symbol": UNDERLYING, "expiry_date": expiry
    })
    return (payload.get("data") or {}).get("contracts", {}).get("options", []) or []


def current_chain_data(token):
    payload = api_get("/data/options-chain-v3", token, {
        "symbol": UNDERLYING, "strikecount": 50
    })
    data = payload.get("data") or {}
    expiry = None
    expiry_rows = data.get("expiryData") or []
    if expiry_rows:
        raw = str(expiry_rows[0].get("date") or "").strip()
        for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
            try:
                expiry = datetime.strptime(raw, fmt).date().isoformat()
                break
            except ValueError:
                pass
    symbols = []
    for row in data.get("optionsChain", []) or []:
        symbol = row.get("symbol")
        if symbol and row.get("option_type") in ("CE", "PE"):
            symbols.append(symbol)
    if not expiry:
        raise RuntimeError("Could not read the nearest active expiry from the FYERS option chain.")
    return expiry, symbols


def choose_five_strikes(symbols, spot_candles):
    by_key = {}
    for symbol in symbols:
        parsed = parse_symbol(symbol)
        if parsed:
            by_key[(parsed[0], parsed[1])] = symbol
    strikes = sorted({key[0] for key in by_key})
    if not strikes:
        raise RuntimeError("Could not identify strike prices in FYERS contract symbols.")
    spot_values = [float(row[4]) for row in spot_candles if len(row) > 4]
    reference_spot = sorted(spot_values)[len(spot_values) // 2] if spot_values else 0
    candidates = sorted(strikes, key=lambda k: abs(k - reference_spot))
    selected = []
    for strike in candidates:
        if (strike, "CE") in by_key and (strike, "PE") in by_key:
            selected.append(strike)
        if len(selected) == 5:
            break
    if len(selected) < 5:
        raise RuntimeError(f"Only {len(selected)} complete CE/PE strikes were found near spot {reference_spot:.1f}; need 5.")
    selected.sort()
    contracts = {}
    for strike in selected:
        strike_label = str(int(strike)) if float(strike).is_integer() else str(strike)
        contracts[f"{strike_label}CE"] = by_key[(strike, "CE")]
        contracts[f"{strike_label}PE"] = by_key[(strike, "PE")]
    return reference_spot, selected, contracts


def fetch_contract_history(token, symbol, expiry, start_date, end_date, is_expired):
    if is_expired:
        path = "/data/history/fno/expired/historical-data"
        params = {
            "symbol": symbol, "resolution": "5", "date_format": "1",
            "range_from": start_date, "range_to": end_date, "include_oi": "1"
        }
    else:
        path = "/data/history"
        params = {
            "symbol": symbol, "resolution": "5", "date_format": "1",
            "range_from": start_date, "range_to": end_date, "oi_flag": "1"
        }
    try:
        payload = api_get(path, token, params)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Historical request rejected for contract {symbol}, expiry {expiry}, "
            f"range {start_date} to {end_date}: {exc}"
        ) from exc
    return {
        "symbol": symbol,
        "status": payload.get("s", "unknown"),
        "columns": payload.get("columns") or ["timestamp", "open", "high", "low", "close", "volume", "open_interest"],
        "candles": payload.get("candles") or []
    }


def main():
    token = get_token()
    sessions, all_spot_candles, window_start, window_end = fetch_spot_history(token)
    expired_expiries = get_expiries(token, window_start, window_end)
    active_expiry, active_symbols = current_chain_data(token)
    expiries = sorted(set(expired_expiries + [active_expiry]))
    groups = group_sessions(sessions, expiries)
    if not groups:
        raise RuntimeError("Could not map the 20 sessions to NIFTY weekly expiries.")

    ordered = sorted(groups)
    completed = {p.stem.replace("expiry_", "") for p in DATA_DIR.glob("expiry_*.json")}
    pending = [e for e in ordered if e not in completed]
    if not pending:
        print("All expiry batches are already collected. No more expired-F&O requests were made.")
        print("Next step: run the analysis workflow after all data files are present.")
        return

    expiry = pending[0]
    expiry_sessions = groups[expiry]
    group_start, group_end = expiry_sessions[0], expiry_sessions[-1]
    spot_for_group = [row for row in all_spot_candles if ist_date(row[0]) in set(expiry_sessions)]
    is_expired = date.fromisoformat(expiry) <= datetime.now(IST).date()

    if is_expired:
        symbols = contract_symbols_for_expiry(token, expiry)
    else:
        if expiry != active_expiry:
            raise RuntimeError(f"Expiry {expiry} is not expired and is not the nearest active FYERS expiry {active_expiry}.")
        symbols = active_symbols
    if not symbols:
        raise RuntimeError(f"FYERS did not return option symbols for expiry {expiry}.")

    reference_spot, strikes, selected_contracts = choose_five_strikes(symbols, spot_for_group)
    if any(abs(float(k) - reference_spot) / reference_spot > 0.12 for k in strikes):
        raise RuntimeError(
            f"Parsed option strikes {strikes} are more than 12% from reference spot "
            f"{reference_spot:.1f}; refusing to spend the FYERS daily history quota. "
            f"Sample returned symbols: {symbols[:8]}"
        )
    print("Selected exact FYERS symbols:", json.dumps(selected_contracts, sort_keys=True))
    batch_day = datetime.now(IST).date().isoformat()
    guard_path = DATA_DIR / "last_batch_date.txt"
    if guard_path.exists() and guard_path.read_text(encoding="utf-8").strip() == batch_day:
        raise RuntimeError("One expiry batch has already been attempted today. Standard FYERS allows only 10 expired-F&O intraday requests per day; continue tomorrow.")
    # Persist a daily guard before making contract-history calls. The workflow commits
    # this marker even if a later data request fails, preventing accidental quota overuse.
    guard_path.write_text(batch_day, encoding="utf-8")
    print(f"Collecting expiry {expiry}: {len(selected_contracts)} contracts; "
          f"strikes {strikes}; reference spot {reference_spot:.1f}.")
    print("Expired-F&O intraday requests used in this batch: up to 10.")

    contract_data = {}
    for label, symbol in selected_contracts.items():
        print(f"Fetching {label} ...", flush=True)
        contract_data[label] = fetch_contract_history(
            token, symbol, expiry, group_start, group_end, is_expired
        )
        if not contract_data[label]["candles"]:
            print(f"Warning: no candles returned for {symbol}.")
    total_rows = sum(len(v["candles"]) for v in contract_data.values())
    if total_rows == 0:
        raise RuntimeError(f"No option candles were returned for expiry {expiry}; data file not saved.")

    output = {
        "source": "FYERS API v3",
        "underlying": UNDERLYING,
        "resolution": "5",
        "include_oi": True,
        "expiry": expiry,
        "expiry_type": "expired" if is_expired else "active_history_endpoint",
        "window_start": window_start,
        "window_end": window_end,
        "group_start": group_start,
        "group_end": group_end,
        "sessions": expiry_sessions,
        "reference_spot_median": reference_spot,
        "selected_strikes": strikes,
        "spot_columns": ["timestamp", "open", "high", "low", "close", "volume"],
        "spot_candles": spot_for_group,
        "contracts": contract_data,
        "retrieved_at_ist": datetime.now(IST).isoformat(),
        "note": "Five fixed strikes nearest the median spot for this expiry segment; not a complete historical option chain."
    }
    path = DATA_DIR / f"expiry_{expiry}.json"
    path.write_text(json.dumps(output, separators=(",", ":")), encoding="utf-8")
    remaining = len(pending) - 1
    print(f"Saved {path}.")
    print(f"Option contracts with candles: {sum(1 for v in contract_data.values() if v['candles'])}/10")
    print(f"Total option candles: {total_rows}")
    print(f"Expiry batches remaining after this run: {remaining}")
    print("GitHub Actions will commit this dataset automatically.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"BACKTEST COLLECTION FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
