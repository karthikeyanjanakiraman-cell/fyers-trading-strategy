#!/usr/bin/env python3
"""
System 7 v3 — 1-Year NSE F&O 1-Minute & Daily Dataset Downloader (Upstox v2)
=============================================================================
Fetches 1-minute OHLCV candles (09:15-15:29 IST) + Daily OHLCV bars for all
active NSE F&O stocks (plus NIFTY 50 and optionally NSE/BSE Indices) using
Upstox v2 API and saves clean per-symbol `.csv.gz` (or `.csv`) files usable by:
  - pandas / Polars / DuckDB / Excel
  - `backtest_system7.py --data-dir data/fno_1m ...` (instant offline replay)

Note on Upstox historical availability:
  - Underlying Equity / Spot / NIFTY 1m history is available for 1+ full year.
  - Expired Option contracts are purged by Upstox, so only active expiries exist.

Usage:
  python3 download_fno_1m.py --days 365 --out-dir data/fno_1m
  python3 download_fno_1m.py --from 2025-12-16 --to 2026-12-15 --mode BOTH
  python3 download_fno_1m.py --days 365 --no-gzip --track RELIANCE,TCS
"""
import argparse
import concurrent.futures
import csv
import gzip
import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)


def _load_system7_engine():
    env_path = str(os.environ.get("SYSTEM7_ENGINE_FILE") or "").strip()
    if env_path and os.path.isfile(env_path):
        spec = importlib.util.spec_from_file_location("System7_RVOL_ORB", env_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["System7_RVOL_ORB"] = mod
        spec.loader.exec_module(mod)
        print(f"[F&O 1m Downloader] Loaded engine from SYSTEM7_ENGINE_FILE: {env_path}", flush=True)
        return mod
    try:
        import System7_RVOL_ORB as mod
        return mod
    except ModuleNotFoundError:
        pass

    self_path = os.path.abspath(__file__)
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "data"}
    found_py = []
    candidates = []
    for root, dirs, files in os.walk(SCRIPT_DIR):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fn in sorted(files):
            if not fn.endswith(".py"):
                continue
            fpath = os.path.abspath(os.path.join(root, fn))
            if fpath == self_path:
                continue
            rel = os.path.relpath(fpath, SCRIPT_DIR)
            found_py.append(rel)
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as fh:
                    src = fh.read()
                if "def fetch_upstox_candles(" in src and "def load_nse_universe(" in src:
                    prio = (
                        0 if fn == "System7_RVOL_ORB.py" else 1,
                        0 if "SYSTEM 7" in src else 1,
                        0 if root == SCRIPT_DIR else 1,
                        rel,
                    )
                    candidates.append((prio, fpath, rel))
            except Exception:
                continue

    if candidates:
        candidates.sort(key=lambda x: x[0])
        _, best_path, best_rel = candidates[0]
        spec = importlib.util.spec_from_file_location("System7_RVOL_ORB", best_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["System7_RVOL_ORB"] = mod
        spec.loader.exec_module(mod)
        print(f"[F&O 1m Downloader] Auto-detected engine: {best_rel}", flush=True)
        return mod

    raise ModuleNotFoundError(
        f"Could not find System7_RVOL_ORB.py / System5.py in {SCRIPT_DIR}. "
        f"Python files found: {found_py or 'none'}"
    )


s7 = _load_system7_engine()


def safe_symbol_filename(symbol: str) -> str:
    """Sanitize NSE symbol into a safe portable filename stem (preserving M&M, BAJAJ-AUTO, etc.)."""
    s = str(symbol or "").strip().upper()
    s = re.sub(r"[^A-Za-z0-9._&-]+", "_", s)
    return s.strip("_") or "UNKNOWN"


def write_bars_csv(path: str, bars: list, *, is_daily: bool = False, use_gzip: bool = True) -> int:
    """Atomically write OHLCV bars to CSV or CSV.GZ with consistent schema."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    opener = (lambda p: gzip.open(p, "wt", encoding="utf-8", newline="")) if use_gzip else (lambda p: open(p, "w", encoding="utf-8", newline=""))
    count = 0
    with opener(tmp_path) as fh:
        w = csv.writer(fh)
        w.writerow(["date" if is_daily else "timestamp", "open", "high", "low", "close", "volume"])
        for b in (bars or []):
            dt = b.get("dt")
            if isinstance(dt, datetime):
                ts = dt.strftime("%Y-%m-%d") if is_daily else dt.strftime("%Y-%m-%d %H:%M:%S")
            else:
                sess = str(b.get("sess") or "")
                if is_daily:
                    ts = sess
                else:
                    m = int(b.get("min") or 0)
                    ts = f"{sess} {m // 60:02d}:{m % 60:02d}:00"
            w.writerow([
                ts,
                float(b.get("o") or 0.0),
                float(b.get("h") or 0.0),
                float(b.get("l") or 0.0),
                float(b.get("c") or 0.0),
                float(b.get("v") or 0.0),
            ])
            count += 1
    os.replace(tmp_path, path)
    return count


def read_bars_csv(path: str, *, is_daily: bool = False) -> list:
    """Read CSV or CSV.GZ written by write_bars_csv back into exact System7 candle dicts."""
    if not path or not os.path.isfile(path):
        return []
    is_gz = path.lower().endswith(".gz")
    opener = (lambda p: gzip.open(p, "rt", encoding="utf-8", newline="")) if is_gz else (lambda p: open(p, "r", encoding="utf-8", newline=""))
    out = []
    with opener(path) as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            return []
        for row in reader:
            if len(row) < 6:
                continue
            ts_raw = row[0].strip()
            try:
                if is_daily or len(ts_raw) <= 10:
                    dt = datetime.strptime(ts_raw[:10], "%Y-%m-%d")
                else:
                    dt = datetime.strptime(ts_raw[:19], "%Y-%m-%d %H:%M:%S")
                out.append({
                    "dt": dt,
                    "sess": dt.strftime("%Y-%m-%d"),
                    "min": 0 if is_daily else (dt.hour * 60 + dt.minute),
                    "o": float(row[1]),
                    "h": float(row[2]),
                    "l": float(row[3]),
                    "c": float(row[4]),
                    "v": float(row[5] or 0.0),
                })
            except Exception:
                continue
    out.sort(key=lambda x: x["dt"])
    return out


def _download_one_symbol(
    target: dict,
    *,
    fetch_from_1m,
    fetch_from_daily,
    end_dt,
    include_intraday: bool,
    out_dir: str,
    use_gzip: bool,
    resume: bool,
    manifest_info: dict = None,
) -> dict:
    sym = str(target.get("symbol") or "").strip().upper()
    ikey = str(target.get("instrument_key") or "").strip()
    stem = safe_symbol_filename(sym)
    ext = ".csv.gz" if use_gzip else ".csv"
    p_1m = os.path.join(out_dir, "1m", f"{stem}{ext}")
    p_day = os.path.join(out_dir, "daily", f"{stem}{ext}")

    # Fast resume check when existing manifest covers requested range and files exist
    if resume and isinstance(manifest_info, dict) and os.path.isfile(p_1m) and os.path.isfile(p_day):
        prev_sym = (manifest_info.get("symbols") or {}).get(sym) or {}
        prev_from = str(prev_sym.get("fetch_from_1m") or "")
        prev_to = str(prev_sym.get("end_dt") or "")
        if (
            prev_from and prev_to
            and prev_from <= fetch_from_1m.strftime("%Y-%m-%d")
            and prev_to >= end_dt.strftime("%Y-%m-%d")
            and int(prev_sym.get("bars_1m") or 0) > 0
        ):
            return {
                "symbol": sym,
                "status": "SKIPPED_RESUME",
                "bars_1m": int(prev_sym.get("bars_1m") or 0),
                "bars_daily": int(prev_sym.get("bars_daily") or 0),
                "file_1m": f"1m/{stem}{ext}",
                "file_daily": f"daily/{stem}{ext}",
                "sessions": int(prev_sym.get("sessions") or 0),
                "first_sess": prev_sym.get("first_sess") or "",
                "last_sess": prev_sym.get("last_sess") or "",
                "bytes": os.path.getsize(p_1m) + os.path.getsize(p_day),
            }

    b1m = s7.fetch_upstox_candles(ikey, "1minute", fetch_from_1m, end_dt, include_intraday=include_intraday) or []
    bday = s7.fetch_upstox_candles(ikey, "day", fetch_from_daily, end_dt, include_intraday=False) or []

    if not b1m:
        return {"symbol": sym, "status": "EMPTY", "bars_1m": 0, "bars_daily": len(bday)}

    n1m = write_bars_csv(p_1m, b1m, is_daily=False, use_gzip=use_gzip)
    nday = write_bars_csv(p_day, bday, is_daily=True, use_gzip=use_gzip) if bday else 0
    sessions = {b["sess"] for b in b1m}
    return {
        "symbol": sym,
        "instrument_key": ikey,
        "status": "OK",
        "bars_1m": n1m,
        "bars_daily": nday,
        "sessions": len(sessions),
        "first_sess": min(sessions) if sessions else "",
        "last_sess": max(sessions) if sessions else "",
        "fetch_from_1m": fetch_from_1m.strftime("%Y-%m-%d"),
        "end_dt": end_dt.strftime("%Y-%m-%d"),
        "file_1m": f"1m/{stem}{ext}",
        "file_daily": f"daily/{stem}{ext}" if nday else "",
        "bytes": os.path.getsize(p_1m) + (os.path.getsize(p_day) if nday and os.path.isfile(p_day) else 0),
    }


def run_download(args) -> int:
    if not s7.get_upstox_token():
        print(f"[F&O 1m Downloader] [ERROR] Set {s7.ENV_UPSTOX_TOKEN} (or {s7.ENV_FALLBACK_TOKEN}) before running.", flush=True)
        return 1

    now_ist = datetime.now(s7.IST)
    today_d = now_ist.date()
    end_dt = datetime.strptime(args.end_date, "%Y-%m-%d").date() if args.end_date else today_d
    if args.start_date:
        start_dt = datetime.strptime(args.start_date, "%Y-%m-%d").date()
    else:
        start_dt = end_dt - timedelta(days=max(1, int(args.days)))
    if start_dt > end_dt:
        start_dt, end_dt = end_dt, start_dt

    warmup_1m_days = max(0, int(args.warmup_days))
    fetch_from_1m = start_dt - timedelta(days=warmup_1m_days)
    fetch_from_daily = fetch_from_1m - timedelta(days=45)
    include_intraday = (end_dt >= today_d) and (now_ist.hour * 60 + now_ist.minute >= s7.SESSION_OPEN_MIN)

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    use_gzip = bool(args.gzip)

    manifest_path = os.path.join(out_dir, "manifest.json")
    prev_manifest = {}
    if args.resume and os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as mf:
                prev_manifest = json.load(mf)
        except Exception:
            prev_manifest = {}

    t0 = time.time()
    univ = s7.load_nse_universe(ref_date=end_dt)
    mode_u = str(args.mode or "STOCK_FNO").upper()
    if mode_u == "BOTH":
        targets = list(univ.get("stocks") or []) + list(univ.get("indices") or [])
    elif mode_u == "INDEX_OPTIONS":
        targets = list(univ.get("indices") or [])
    else:
        targets = list(univ.get("stocks") or [])

    if args.track:
        want = {x.strip().upper() for x in re.split(r"[,;\s]+", str(args.track)) if x.strip()}
        if want:
            targets = [
                t for t in targets
                if str(t.get("symbol") or "").upper() in want
                or any(w in str(t.get("symbol") or "").upper() for w in want)
            ]

    if args.max_stocks > 0:
        targets = targets[:args.max_stocks]

    if args.include_nifty and not any(str(t.get("symbol") or "").upper() == "_NIFTY50" for t in targets):
        targets.append({
            "symbol": "_NIFTY50",
            "instrument_key": s7.FNO_INDEX_NAMES["NIFTY"],
            "kind": "BENCHMARK",
        })

    print(
        f"[F&O 1m Downloader] Mode: {mode_u} | Targets: {len(targets)} | "
        f"Requested: {start_dt}..{end_dt} (with {warmup_1m_days}d 1m warmup from {fetch_from_1m}) | "
        f"Format: {'csv.gz' if use_gzip else 'csv'} | Workers: {args.workers}",
        flush=True,
    )

    results = []
    ok_cnt, skip_cnt, empty_cnt = 0, 0, 0
    total_bars_1m, total_bytes = 0, 0
    workers = max(1, min(int(args.workers or 8), len(targets) or 1))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [
            ex.submit(
                _download_one_symbol,
                t,
                fetch_from_1m=fetch_from_1m,
                fetch_from_daily=fetch_from_daily,
                end_dt=end_dt,
                include_intraday=include_intraday,
                out_dir=out_dir,
                use_gzip=use_gzip,
                resume=bool(args.resume),
                manifest_info=prev_manifest,
            )
            for t in targets
        ]
        done = 0
        for f in concurrent.futures.as_completed(futs):
            done += 1
            try:
                r = f.result()
            except Exception as e:
                r = {"symbol": "ERR", "status": f"ERROR:{e}", "bars_1m": 0, "bars_daily": 0}
            results.append(r)
            st = r.get("status")
            if st == "OK":
                ok_cnt += 1
            elif st == "SKIPPED_RESUME":
                skip_cnt += 1
            else:
                empty_cnt += 1
            total_bars_1m += int(r.get("bars_1m") or 0)
            total_bytes += int(r.get("bytes") or 0)
            if done % 25 == 0 or done == len(targets):
                mb = total_bytes / (1024 * 1024)
                print(
                    f"  [{done:>3}/{len(targets)}] Downloaded: {ok_cnt} | Resumed: {skip_cnt} | Empty/Err: {empty_cnt} "
                    f"| 1m Bars: {total_bars_1m:,} | Size: {mb:.1f} MB ({time.time() - t0:.1f}s)",
                    flush=True,
                )

    sym_map = dict(prev_manifest.get("symbols") or {})
    for r in results:
        if r.get("status") in ("OK", "SKIPPED_RESUME") and r.get("symbol"):
            sym_map[r["symbol"]] = r

    manifest = {
        "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        "mode": mode_u,
        "start_date": start_dt.strftime("%Y-%m-%d"),
        "end_date": end_dt.strftime("%Y-%m-%d"),
        "fetch_from_1m": fetch_from_1m.strftime("%Y-%m-%d"),
        "fetch_from_daily": fetch_from_daily.strftime("%Y-%m-%d"),
        "format": "csv.gz" if use_gzip else "csv",
        "symbol_count": len(sym_map),
        "total_1m_bars": sum(int(v.get("bars_1m") or 0) for v in sym_map.values()),
        "total_mb": round(sum(int(v.get("bytes") or 0) for v in sym_map.values()) / (1024 * 1024), 2),
        "symbols": sym_map,
    }
    with open(manifest_path, "w", encoding="utf-8") as mf:
        json.dump(manifest, mf, indent=2, sort_keys=True)

    print(
        f"\n[F&O 1m Downloader] DONE in {time.time() - t0:.1f}s -> {out_dir}\n"
        f"  Symbols Ready: {len(sym_map)} | Total 1m Bars: {manifest['total_1m_bars']:,} | "
        f"Disk Size: {manifest['total_mb']:.2f} MB | Manifest: {manifest_path}",
        flush=True,
    )
    return 0


def parse_args():
    p = argparse.ArgumentParser(description="Download 1-year 1-minute & Daily OHLCV data for all NSE F&O stocks via Upstox v2")
    p.add_argument("--mode", default="STOCK_FNO", choices=["STOCK_FNO", "INDEX_OPTIONS", "BOTH"], help="Universe to fetch (default: STOCK_FNO)")
    p.add_argument("--days", type=int, default=365, help="Calendar days back from --end-date when --start-date omitted (default: 365)")
    p.add_argument("--start-date", "--from", dest="start_date", default="", help="Start date YYYY-MM-DD")
    p.add_argument("--end-date", "--to", dest="end_date", default="", help="End date YYYY-MM-DD (default: today IST)")
    p.add_argument("--warmup-days", type=int, default=30, help="Extra calendar days fetched before start-date for RVOL/VPP 14d baselines (default: 30)")
    p.add_argument("--out-dir", default="data/fno_1m", help="Output dataset directory (default: data/fno_1m)")
    p.add_argument("--workers", type=int, default=8, help="Parallel symbol workers (default: 8 to respect Upstox rate limits)")
    p.add_argument("--max-stocks", type=int, default=0, help="Limit number of symbols (0 = all)")
    p.add_argument("--track", default="", help="Optional comma-separated symbols to download")
    p.add_argument("--gzip", dest="gzip", action="store_true", default=True, help="Compress CSV files as .csv.gz (default: ON)")
    p.add_argument("--no-gzip", dest="gzip", action="store_false", help="Write uncompressed plain .csv files")
    p.add_argument("--include-nifty", dest="include_nifty", action="store_true", default=True, help="Also save NIFTY 50 Spot benchmark (_NIFTY50)")
    p.add_argument("--no-include-nifty", dest="include_nifty", action="store_false", help="Skip NIFTY 50 Spot benchmark")
    p.add_argument("--resume", dest="resume", action="store_true", default=True, help="Skip symbols already downloaded for this range (default: ON)")
    p.add_argument("--no-resume", dest="resume", action="store_false", help="Force re-download all symbols")
    return p.parse_args()


if __name__ == "__main__":
    sys.exit(run_download(parse_args()))
