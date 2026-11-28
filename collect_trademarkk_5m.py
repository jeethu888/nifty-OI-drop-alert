import io
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

REPO = "thetrademarkk/india-index-options-1m"  # Public dataset; CC-BY-NC-4.0, non-commercial use only
BASE = f"https://huggingface.co/datasets/{REPO}/resolve/main"
API = f"https://huggingface.co/api/datasets/{REPO}/tree/main/options/NIFTY"
DATA_DIR = Path("hf_backtest_data")
IST = ZoneInfo("Asia/Kolkata")
DATA_DIR.mkdir(exist_ok=True)


def get_parquet(url):
    r = requests.get(url, timeout=180)
    r.raise_for_status()
    return pd.read_parquet(io.BytesIO(r.content))


def ensure_ist(series):
    dt = pd.to_datetime(series)
    if dt.dt.tz is None:
        return dt.dt.tz_localize("Asia/Kolkata")
    return dt.dt.tz_convert("Asia/Kolkata")


def day_strings(df):
    if "trading_day" in df.columns:
        return df["trading_day"].astype(str).str[:10]
    return ensure_ist(df["timestamp"]).dt.strftime("%Y-%m-%d")


def five_minute_rows(df, option=False):
    df = df.copy()
    df["timestamp"] = ensure_ist(df["timestamp"])
    df["bar_time"] = df["timestamp"].dt.floor("5min")
    agg = {
        "open": "first", "high": "max", "low": "min",
        "close": "last", "volume": "sum"
    }
    if option:
        agg["open_interest"] = "last"
    out = df.groupby("bar_time", sort=True).agg(agg).reset_index()
    out = out.dropna(subset=["open", "high", "low", "close"])
    rows = []
    for r in out.itertuples(index=False):
        ts = int(r.bar_time.timestamp())
        vals = [ts, float(r.open), float(r.high), float(r.low),
                float(r.close), float(r.volume or 0)]
        if option:
            oi = getattr(r, "open_interest")
            vals.append(None if pd.isna(oi) else float(oi))
        rows.append(vals)
    return rows


def main():
    print("Reading public Hugging Face NIFTY option file index...")
    resp = requests.get(API, params={"recursive": "true", "expand": "false"}, timeout=60)
    resp.raise_for_status()
    items = resp.json()
    files = sorted(
        [x["path"] for x in items if x.get("type") == "file" and
         re.fullmatch(r"options/NIFTY/\d{4}-\d{2}-\d{2}\.parquet", x.get("path", ""))]
    )
    if not files:
        raise RuntimeError("Hugging Face returned no NIFTY expiry parquet files.")
    selected_files = files[-12:]
    print(f"Found {len(files)} expiry files; downloading the latest {len(selected_files)}.")
    option_frames = []
    for path in selected_files:
        print(f"Downloading {path} ...", flush=True)
        df = get_parquet(f"{BASE}/{path}")
        if "open_interest" not in df.columns:
            raise RuntimeError(f"{path} has no open_interest column.")
        df["source_expiry"] = path.rsplit("/", 1)[-1].replace(".parquet", "")
        df["trading_day"] = day_strings(df)
        option_frames.append(df)
        nonnull = int(df["open_interest"].notna().sum())
        print(f"  rows={len(df):,}; non-null OI={nonnull:,}; sessions={df['trading_day'].nunique()}")
    options = pd.concat(option_frames, ignore_index=True)
    options = options[options["open_interest"].notna()].copy()
    if options.empty:
        raise RuntimeError("The downloaded option files contain no non-null intraday OI.")
    print("Downloading NIFTY 1-minute spot file ...")
    spot = get_parquet(f"{BASE}/index/NIFTY.parquet")
    spot["trading_day"] = day_strings(spot)
    option_days = set(options["trading_day"].astype(str))
    spot_days = set(spot["trading_day"].astype(str))
    sessions = sorted(option_days & spot_days)
    if len(sessions) < 20:
        raise RuntimeError(
            f"Only {len(sessions)} common spot+option sessions found in latest 12 expiry files; "
            "cannot claim a 20-session backtest."
        )
    sessions = sessions[-20:]
    session_set = set(sessions)
    print(f"Validated window: {sessions[0]} to {sessions[-1]} ({len(sessions)} sessions).")
    spot = spot[spot["trading_day"].isin(session_set)].copy()
    spot_rows = five_minute_rows(spot, option=False)
    if len(spot_rows) < 1000:
        raise RuntimeError(f"Only {len(spot_rows)} 5-minute NIFTY spot bars found; expected a fuller sample.")

    outputs = 0
    for expiry, exp_df in options.groupby("source_expiry"):
        exp_df = exp_df[exp_df["trading_day"].isin(session_set)].copy()
        if exp_df.empty:
            continue
        exp_days = set(exp_df["trading_day"].astype(str))
        exp_spot = spot[spot["trading_day"].isin(exp_days)]
        exp_spot_rows = five_minute_rows(exp_spot, option=False)
        # Select five complete CE/PE strikes closest to the median spot.
        spot_ref = float(exp_spot["close"].median())
        exp_df["strike"] = pd.to_numeric(exp_df["strike"], errors="coerce")
        exp_df["option_type"] = exp_df["option_type"].astype(str).str.upper()
        pairs = exp_df.groupby(["strike", "option_type"])["symbol"].nunique().unstack(fill_value=0)
        complete = [float(k) for k, row in pairs.iterrows()
                    if "CE" in pairs.columns and "PE" in pairs.columns and row.get("CE", 0) and row.get("PE", 0)]
        strikes = sorted(complete, key=lambda k: abs(k - spot_ref))[:5]
        if len(strikes) < 5:
            print(f"Skipping {expiry}: only {len(strikes)} complete CE/PE strikes.")
            continue
        contracts = {}
        for strike in sorted(strikes):
            for side in ("CE", "PE"):
                sub = exp_df[(exp_df["strike"] == strike) & (exp_df["option_type"] == side)]
                # One symbol per strike/side/expiry is expected; preserve the first if duplicated.
                symbols = sorted(sub["symbol"].dropna().astype(str).unique())
                if not symbols:
                    continue
                sub = sub[sub["symbol"].astype(str) == symbols[0]]
                candles = five_minute_rows(sub, option=True)
                label = f"{int(strike) if strike.is_integer() else strike}{side}"
                contracts[label] = {
                    "symbol": symbols[0],
                    "status": "ok",
                    "columns": ["timestamp", "open", "high", "low", "close", "volume", "open_interest"],
                    "candles": candles
                }
        if len(contracts) < 10:
            print(f"Skipping {expiry}: only {len(contracts)} usable contracts.")
            continue
        payload = {
            "source": "TradeMarkk Hugging Face 1-minute OHLCV+OI, aggregated to 5-minute",
            "underlying": "NIFTY",
            "resolution": "5",
            "include_oi": True,
            "expiry": expiry,
            "window_start": min(exp_days),
            "window_end": max(exp_days),
            "sessions": sorted(exp_days),
            "reference_spot_median": spot_ref,
            "selected_strikes": sorted(strikes),
            "spot_columns": ["timestamp", "open", "high", "low", "close", "volume"],
            "spot_candles": exp_spot_rows,
            "contracts": contracts,
            "note": "Five complete CE/PE strikes nearest median spot; 1-minute bars aggregated to 5-minute; OI is last observation in each 5-minute bucket."
        }
        out = DATA_DIR / f"expiry_{expiry}.json"
        out.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        outputs += 1
        print(f"Saved {out}: {len(exp_spot_rows)} spot bars; {sum(len(c['candles']) for c in contracts.values())} option bars; strikes={sorted(strikes)}")
    if outputs == 0:
        raise RuntimeError("No expiry files had five complete CE/PE strikes with intraday OI.")
    # Verify the exact final window is present in saved JSONs.
    seen = set()
    for path in DATA_DIR.glob("expiry_*.json"):
        obj = json.loads(path.read_text(encoding="utf-8"))
        for row in obj["spot_candles"]:
            seen.add(datetime.fromtimestamp(row[0], IST).date().isoformat())
    if len(seen) < 20:
        raise RuntimeError(f"Only {len(seen)} sessions survived 5-minute conversion; expected 20.")
    print(f"SUCCESS: {len(seen)} unique sessions, {outputs} expiry batches, 5-minute OHLCV+OI.")
    print("OI aggregation rule: last observed OI per 5-minute candle; volume summed.")


if __name__ == "__main__":
    main()
