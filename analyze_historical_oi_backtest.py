import csv, json, os, re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DATA_DIR = Path(os.environ.get("BACKTEST_DATA_DIR", "backtest_data"))
OUT_DIR = Path("backtest_results")
OUT_DIR.mkdir(exist_ok=True)
HORIZONS = (5, 15, 30)
LOOKBACK = 900
COOLDOWN = 900

def pct(a, b):
    return (b - a) / a * 100 if a not in (None, 0) else None

def label_info(label):
    m = re.match(r"(\d+)(CE|PE)$", label)
    return (int(m.group(1)), m.group(2)) if m else (None, None)

def load():
    files = sorted(DATA_DIR.glob("expiry_*.json"))
    if not files:
        raise RuntimeError("No expiry datasets found.")
    spot, series, expiries = {}, defaultdict(dict), []
    for path in files:
        d = json.loads(path.read_text(encoding="utf-8"))
        expiries.append(d.get("expiry"))
        for row in d.get("spot_candles", []):
            if len(row) >= 6: spot[int(row[0])] = row
        for label, contract in (d.get("contracts") or {}).items():
            cols = contract.get("columns") or []
            idx = {name: i for i, name in enumerate(cols)}
            oi_i, close_i = idx.get("open_interest", 6), idx.get("close", 4)
            for row in contract.get("candles", []):
                if len(row) > oi_i and row[oi_i] is not None:
                    series[label][int(row[0])] = {
                        "oi": float(row[oi_i]),
                        "close": float(row[close_i]) if len(row) > close_i and row[close_i] is not None else None
                    }
    if not spot: raise RuntimeError("No NIFTY spot candles in collected files.")
    return sorted(spot), spot, series, sorted(x for x in expiries if x)

def nearest_at_or_before(series, target):
    candidates = [t for t in series if target - 1200 <= t <= target]
    return series[max(candidates)] if candidates else None

def direction(side, oi_pct, premium_pct):
    if premium_pct is None or abs(premium_pct) < 0.05:
        return ("bearish" if oi_pct > 0 else "bullish") if side == "CE" else ("bullish" if oi_pct > 0 else "bearish")
    up_oi, up_prem = oi_pct > 0, premium_pct > 0
    if side == "CE":
        if up_oi and not up_prem: return "bearish"
        if up_oi and up_prem: return "bullish"
        if not up_oi and up_prem: return "bullish"
        return "bearish"
    if up_oi and not up_prem: return "bullish"
    if up_oi and up_prem: return "bearish"
    if not up_oi and up_prem: return "bearish"
    return "bullish"

def build_events(times, spot, series):
    cooldown, events = {}, []
    spot_times = sorted(spot)
    spot_close = {t: float(spot[t][4]) for t in spot_times}
    spot_vol = {t: float(spot[t][5]) for t in spot_times}
    spot_high = {t: float(spot[t][2]) for t in spot_times}
    spot_low = {t: float(spot[t][3]) for t in spot_times}
    for ts in times:
        current = {k: v[ts] for k, v in series.items() if ts in v}
        previous = {k: nearest_at_or_before(v, ts-LOOKBACK) for k, v in series.items()}
        votes, keys = [], []
        for side in ("CE", "PE"):
            matched = [k for k in current if k.endswith(side) and previous.get(k)]
            now_vals = [current[k]["oi"] for k in matched]
            old_vals = [previous[k]["oi"] for k in matched]
            if len(matched) >= 4:
                change = pct(sum(old_vals), sum(now_vals))
                if change is not None and abs(change) >= 3.0:
                    bias = (("bearish" if side == "CE" else "bullish") if change > 0 else ("bullish" if side == "CE" else "bearish"))
                    key = "total-" + side
                    if ts - cooldown.get(key, -10**12) >= COOLDOWN:
                        votes.append(bias); keys.append(key); cooldown[key] = ts
        for label, cur in current.items():
            old = previous.get(label)
            if not old or old["oi"] <= 0: continue
            change = pct(old["oi"], cur["oi"])
            if change is None or not (change <= -15.0 or change >= 25.0): continue
            if ts - cooldown.get(label, -10**12) < COOLDOWN: continue
            _, side = label_info(label)
            prem = pct(old["close"], cur["close"]) if old.get("close") else None
            votes.append(direction(side, change, prem)); keys.append(label); cooldown[label] = ts
        if not votes: continue
        bulls, bears = votes.count("bullish"), votes.count("bearish")
        if bulls == bears: continue
        bias = "bullish" if bulls > bears else "bearish"
        prev_spot = [t for t in spot_times if ts-LOOKBACK-300 <= t <= ts-LOOKBACK]
        price_ok = False
        if ts in spot_close and prev_spot:
            move = pct(spot_close[max(prev_spot)], spot_close[ts])
            price_ok = move is not None and ((move > 0 and bias == "bullish") or (move < 0 and bias == "bearish"))
        vols = [t for t in spot_times if ts-20*300 <= t < ts]
        volume_ok = len(vols) >= 10 and spot_vol.get(ts, 0) > sum(spot_vol[t] for t in vols)/len(vols)
        events.append({
            "timestamp": ts,
            "time_ist": datetime.fromtimestamp(ts + 300, IST).strftime("%Y-%m-%d %H:%M"),
            "direction": bias, "bull_votes": bulls, "bear_votes": bears,
            "trigger_count": len(keys), "trigger_keys": ",".join(keys),
            "price_confirm": price_ok, "volume_confirm": volume_ok
        })
    return events, spot_times, spot_close, spot_high, spot_low

def evaluate(events, times, close, high, low):
    for e in events:
        ts, entry = e["timestamp"], close.get(e["timestamp"])
        if entry is None: continue
        for h in HORIZONS:
            target = ts + h*60
            future = next((t for t in times if target-120 <= t <= target+120), None)
            path = [t for t in times if ts < t <= future] if future else []
            if not path:
                for k in (f"ret_{h}m_pct", f"correct_{h}m", f"mfe_{h}m_pct", f"mae_{h}m_pct"): e[k] = None
                continue
            ret = pct(entry, close[future])
            if e["direction"] == "bullish":
                mfe, mae = pct(entry, max(high[t] for t in path)), pct(entry, min(low[t] for t in path))
                correct = ret is not None and ret > 0
            else:
                mfe = (entry - min(low[t] for t in path)) / entry * 100
                mae = (entry - max(high[t] for t in path)) / entry * 100
                correct = ret is not None and ret < 0
            e[f"ret_{h}m_pct"], e[f"correct_{h}m"] = ret, correct
            e[f"mfe_{h}m_pct"], e[f"mae_{h}m_pct"] = mfe, mae
    return events

def summarize(rows, name):
    out = {"group": name, "signals": len(rows)}
    for h in HORIZONS:
        valid = [r for r in rows if r.get(f"correct_{h}m") is not None]
        hit = sum(bool(r[f"correct_{h}m"]) for r in valid)
        vals = [r[f"ret_{h}m_pct"] for r in valid if r.get(f"ret_{h}m_pct") is not None]
        mfes = [r[f"mfe_{h}m_pct"] for r in valid if r.get(f"mfe_{h}m_pct") is not None]
        maes = [r[f"mae_{h}m_pct"] for r in valid if r.get(f"mae_{h}m_pct") is not None]
        out[f"hit_{h}m"] = hit/len(valid)*100 if valid else None
        out[f"avgret_{h}m"] = sum(vals)/len(vals) if vals else None
        out[f"mfe_{h}m"] = sum(mfes)/len(mfes) if mfes else None
        out[f"mae_{h}m"] = sum(maes)/len(maes) if maes else None
        out[f"n_{h}m"] = len(valid)
    return out

def fmt(x):
    return "n/a" if x is None else f"{x:.2f}"

def main():
    times, spot, series, expiries = load()
    sessions = sorted({datetime.fromtimestamp(t, IST).date().isoformat() for t in times})
    if len(sessions) < 30:
        raise RuntimeError(f"Only {len(sessions)}/30 sessions collected. Run the remaining collection batches first.")
    events, stimes, close, high, low = build_events(times, spot, series)
    events = evaluate(events, stimes, close, high, low)
    groups = [
        summarize(events, "All OI alerts"),
        summarize([e for e in events if e["price_confirm"]], "Price-confirmed"),
        summarize([e for e in events if e["price_confirm"] and e["volume_confirm"]], "Price + volume-confirmed")
    ]
    csv_path = OUT_DIR/"nifty_oi_backtest_signals.csv"
    fields = list(events[0].keys()) if events else ["note"]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields); w.writeheader()
        if events: w.writerows(events)
        else: w.writerow({"note":"No qualifying signals in the sampled data."})
    lines = [
        "# NIFTY OI historical backtest",
        "",
        f"- Window: {sessions[0]} to {sessions[-1]} ({len(sessions)} trading sessions)",
        f"- Expiries collected: {', '.join(expiries)}",
        "- Sampling: up to five CE and five PE strikes per expiry segment; 5-minute candles; 15-minute OI lookback. Alert time is shown at candle close (5 minutes after the candle timestamp).",
        "- Thresholds: sampled total CE/PE OI +/-3%; per-strike OI drop 15% / rise 25%.",
        "- Individual strike direction uses OI and option premium changes; aggregate direction uses sampled CE/PE OI.",
        "",
        "| Signal group | Signals | 5m hit rate | 15m hit rate | 30m hit rate | Avg 15m NIFTY return |",
        "|---|---:|---:|---:|---:|---:|"
    ]
    for g in groups:
        lines.append(f"| {g['group']} | {g['signals']} | {fmt(g['hit_5m'])}% | {fmt(g['hit_15m'])}% | {fmt(g['hit_30m'])}% | {fmt(g['avgret_15m'])}% |")
    lines += ["", "## Average favourable / adverse excursion", "", "| Signal group | Horizon | Favourable | Adverse |", "|---|---:|---:|---:|"]
    for g in groups:
        for h in HORIZONS:
            lines.append(f"| {g['group']} | {h}m | {fmt(g[f'mfe_{h}m'])}% | {fmt(g[f'mae_{h}m'])}% |")
    lines += [
        "",
        "## Limitations",
        "",
        "- This is not a complete historical option chain: only five fixed strikes per side were collected for each expiry segment.",
        "- Strike selection is based on median NIFTY spot within each expiry segment; it does not roll the strike window every five minutes.",
        "- Sampled total OI is not identical to the live monitor's full-chain total OI.",
        "- Hit rate measures direction of NIFTY's future close, not trade profitability. Costs, slippage, spreads and a defined execution/stop system are not included.",
        "- Tied bullish/bearish votes are excluded; missing forward candles are excluded from the corresponding horizon.",
        "",
        "Detailed events: nifty_oi_backtest_signals.csv",
        ""
    ]
    report = OUT_DIR/"nifty_oi_backtest_report.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print(f"\nCreated {report} and {csv_path}")

if __name__ == "__main__":
    main()
