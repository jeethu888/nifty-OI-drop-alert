#!/usr/bin/env python3
"""Download free NSE daily F&O bhavcopies and extract all NIFTY index-option rows.

This is end-of-day data (including daily OI), NOT intraday/5-minute OI.
"""
import csv, io, json, os, sys, time, zipfile
from datetime import date, timedelta
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

START = date.fromisoformat(os.getenv("START_DATE", "2026-10-30"))
END = date.fromisoformat(os.getenv("END_DATE", "2026-11-27"))
OUT = "nse_free_data"
os.makedirs(OUT, exist_ok=True)

def fetch_day(d):
    stamp = d.strftime("%Y%m%d")
    name = f"BhavCopy_NSE_FO_0_0_0_{stamp}_F_0000.csv.zip"
    urls = [
        f"https://archives.nseindia.com/content/fo/{name}",
        f"https://nsearchives.nseindia.com/content/fo/{name}",
    ]
    last = None
    for url in urls:
        try:
            req = Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
                "Accept": "*/*",
                "Referer": "https://www.nseindia.com/all-reports-derivatives",
            })
            with urlopen(req, timeout=35) as r:
                payload = r.read()
            with zipfile.ZipFile(io.BytesIO(payload)) as z:
                csv_names = [n for n in z.namelist() if n.lower().endswith(".csv")]
                if not csv_names:
                    raise ValueError("ZIP contains no CSV")
                raw = z.read(csv_names[0]).decode("utf-8-sig", errors="replace")
            rows = list(csv.DictReader(io.StringIO(raw)))
            if not rows:
                raise ValueError("CSV has no rows")
            return rows, name
        except Exception as e:
            last = f"{url}: {type(e).__name__}: {e}"
    raise RuntimeError(last)

def date_range(a, b):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)

all_rows, manifest, successful = [], [], []
for d in date_range(START, END):
    if d.weekday() >= 5:
        continue
    try:
        rows, filename = fetch_day(d)
        # UDiFF column names are case-sensitive in NSE's published CSV.
        nifty = [r for r in rows
                 if (r.get("TckrSymb", "").strip().upper() == "NIFTY"
                     and r.get("FinInstrmTp", "").strip().upper() in ("OPTIDX", "IDO"))]
        if not nifty:
            # Fallback: keep NIFTY option rows when the instrument type label differs.
            nifty = [r for r in rows
                     if r.get("TckrSymb", "").strip().upper() == "NIFTY"
                     and r.get("OptnTp", "").strip().upper() in ("CE", "PE")]
        if not nifty:
            raise ValueError("Downloaded bhavcopy but found no NIFTY option rows; inspect schema")
        for r in nifty:
            r["TradeDate"] = d.isoformat()
        all_rows.extend(nifty)
        successful.append(d.isoformat())
        manifest.append({"date": d.isoformat(), "file": filename, "nifty_option_rows": len(nifty), "status": "ok"})
        print(f"{d}: {len(nifty)} NIFTY option rows")
    except Exception as e:
        manifest.append({"date": d.isoformat(), "status": "skipped_or_failed", "reason": str(e)})
        print(f"{d}: unavailable - {e}")
    time.sleep(0.4)

if not all_rows:
    raise SystemExit("No NIFTY option rows collected. See log; NSE may have blocked archive requests.")

# Keep the latest 20 successful sessions within the requested window.
keep_dates = set(successful[-20:])
all_rows = [r for r in all_rows if r["TradeDate"] in keep_dates]
all_rows.sort(key=lambda r: (r["TradeDate"], r.get("XpryDt", ""), r.get("StrkPric", ""), r.get("OptnTp", "")))

csv_path = os.path.join(OUT, "nifty_options_daily_oi.csv")
fields = sorted({k for r in all_rows for k in r.keys()})
with open(csv_path, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(all_rows)

summary = {
    "source": "NSE F&O UDiFF Common Bhavcopy",
    "data_type": "daily end-of-day OHLC, volume and open interest; not intraday",
    "requested_start": START.isoformat(),
    "requested_end": END.isoformat(),
    "successful_sessions_in_window": successful,
    "sessions_in_output": sorted(keep_dates),
    "session_count": len(keep_dates),
    "nifty_option_rows": len(all_rows),
    "manifest": manifest,
}
with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8") as f:
    json.dump(summary, f, indent=2)
print(json.dumps({k: summary[k] for k in ("session_count", "nifty_option_rows", "sessions_in_output")}, indent=2))
