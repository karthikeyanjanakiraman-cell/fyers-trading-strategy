#!/usr/bin/env python3
"""
Historical Backtest & Win-Rate Runner for System7_RVOL_ORB.py (System 7 v3 Engine)
Runs strictly causal 2-phase historical simulation (zero look-ahead) using System7_RVOL_ORB.py's
exact latest 10-Pillar Empirical Cascade + Dual Top-5 + Buy-Only Intraday Positive BSM Payoff +
Deep-ITM IV Shield + Pure Option Value / Live Alpha + 14-Day UOA Option-Chain engine across a
date range using your existing UPSTOX_ACCESS_TOKEN environment variable (no emails sent).

How Causal 2-Phase Backtesting Works (Zero Look-Ahead):
  - Phase 1 (--scan-time, default 10:00 IST):
      Slices all 1-minute candles strictly up to --scan-time, evaluates Stage-1 + Market Regime +
      Playability Funnel + Stage-2 UOA & Buy-Only Intraday BSM Payoff + Pillar-8 Cascade Ranking,
      and locks in the exact Top-N Dual-List picks you would have seen live at --scan-time.
  - Phase 2 (--eod-time, default 15:30 IST):
      Plays those locked-in picks forward through --eod-time on full session 1m bars (and directly
      on real 1m option contract bars whenever available) to measure true win rate, Net R, Peak R,
      MAE R, Profit Factor, Max Drawdown, real Option % Return, and INR P&L.

Usage:
  python3 backtest_system7.py --mode STOCK_FNO --start-date 2026-11-17 --end-date 2026-12-11
  python3 backtest_system7.py --mode STOCK_FNO --start-date 2026-12-01 --end-date 2026-12-11 --scan-time 10:00 --list-filter both
  python3 backtest_system7.py --mode INDEX_OPTIONS --start-date 2026-12-01 --end-date 2026-12-11 --expiry current
  python3 backtest_system7.py --mode INDEX_OPTIONS --start-date 2026-12-01 --end-date 2026-12-11 --track BANKNIFTY --all-strikes
  python3 backtest_system7.py --mode CASH_EQUITY --start-date 2026-12-01 --end-date 2026-12-11 --csv-out cash_bt.csv
"""
import os
import re
import sys
import csv
import time
import argparse
import importlib.util
import concurrent.futures
from datetime import datetime, timedelta

# Ensure same directory is importable and auto-locate System 7 v3 engine even if renamed or in a subfolder
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)


def _load_system7_engine():
    """
    Locate and import the System 7 v3 engine module automatically:
      1) Checks optional SYSTEM7_ENGINE_FILE env var.
      2) Tries standard `import System7_RVOL_ORB`.
      3) Scans repo root and subfolders (e.g. public/, scripts/) for any .py file
         containing System 7 v3's signature (evaluate_symbol_session + build_dual_top5_lists),
         so it works even if renamed (e.g., System5.py, System7.py, scanner.py).
    """
    env_path = str(os.environ.get("SYSTEM7_ENGINE_FILE") or "").strip()
    if env_path and os.path.isfile(env_path):
        spec = importlib.util.spec_from_file_location("System7_RVOL_ORB", env_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["System7_RVOL_ORB"] = mod
        spec.loader.exec_module(mod)
        print(f"[System 7 Backtest] Loaded engine from SYSTEM7_ENGINE_FILE: {env_path}", flush=True)
        return mod

    try:
        import System7_RVOL_ORB as mod
        return mod
    except ModuleNotFoundError:
        pass

    self_path = os.path.abspath(__file__)
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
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
                    head = fh.read()
                if "def evaluate_symbol_session(" in head and "def build_dual_top5_lists(" in head:
                    # Prefer exact name or latest Buy-Only version if multiple copies exist
                    prio = (
                        0 if fn == "System7_RVOL_ORB.py" else 1,
                        0 if "intraday_positive_ok" in head else 1,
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
        print(f"[System 7 Backtest] Auto-detected System 7 v3 engine: {best_rel}", flush=True)
        return mod

    raise ModuleNotFoundError(
        "Could not find System7_RVOL_ORB.py (or any System 7 v3 engine file containing "
        "'def evaluate_symbol_session' and 'def build_dual_top5_lists') in the repository.\n"
        f"Searched under: {SCRIPT_DIR}\n"
        f"Python files found: {found_py or '(none)'}\n"
        "Fix: Commit/upload System7_RVOL_ORB.py to your repository root (or set SYSTEM7_ENGINE_FILE)."
    )


s7 = _load_system7_engine()


def _parse_date(s: str):
    return datetime.strptime(s.strip(), "%Y-%m-%d").date()


def _parse_hhmm_min(s: str, default_min: int = 600) -> int:
    try:
        h, m = str(s).strip().split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:
        return default_min


def _slice_bars_causal(bars_1m, target_sess: str, cutoff_min: int):
    """Strictly causal 1m bar slice: all prior sessions + current session up to cutoff_min."""
    if not bars_1m:
        return []
    return [
        b for b in bars_1m
        if (b["sess"] < target_sess) or (b["sess"] == target_sess and int(b["min"]) <= cutoff_min)
    ]


def _get_causal_spot_px(tmeta: dict, target_sess: str, cutoff_min: int, fallback_px: float = 0.0) -> float:
    """Strictly causal Cash Index Spot close at (target_sess, cutoff_min) — eliminates end-of-period spot leakage."""
    spot_bars = (tmeta or {}).get("spot_1m") or []
    if spot_bars:
        s_slice = _slice_bars_causal(spot_bars, target_sess, cutoff_min)
        if s_slice:
            px = float(s_slice[-1].get("c") or 0.0)
            if px > 0.0:
                return px
    return float(fallback_px or (tmeta or {}).get("spot_ref_px") or 0.0)


def _resolve_scan_and_audit_times(raw_scan_time: str, mode: str):
    """Resolve mode-aware causal scan_time and audit_start ('auto' -> 09:35 STOCK_FNO/CASH_EQUITY, 10:00 INDEX_OPTIONS)."""
    if hasattr(s7, "resolve_mode_time"):
        scan_str = s7.resolve_mode_time(raw_scan_time, mode, kind="start")
        audit_str = s7.resolve_mode_time("auto", mode, kind="audit")
    else:
        is_idx = (str(mode or "").upper() == "INDEX_OPTIONS")
        raw_s = str(raw_scan_time or "").strip()
        scan_str = ("10:00" if is_idx else "09:35") if ((not raw_s) or raw_s.lower() == "auto") else raw_s
        audit_str = "09:45" if is_idx else "09:35"
    return scan_str, audit_str


def _slice_nifty_ctx_causal(nifty_b1m, nifty_daily_ctx, target_sess: str, cutoff_min: int):
    """Build strictly causal NIFTY 50 benchmark context up to (target_sess, cutoff_min)."""
    if not nifty_b1m:
        return {}
    causal_nb = _slice_bars_causal(nifty_b1m, target_sess, cutoff_min)
    return s7.build_nifty_benchmark_ctx(causal_nb, nifty_daily_ctx)


def _median_positive(vals):
    clean = sorted(float(x) for x in vals if x is not None and float(x) > 0.0)
    if not clean:
        return 0.0
    mid = len(clean) // 2
    if len(clean) % 2 == 1:
        return clean[mid]
    return 0.5 * (clean[mid - 1] + clean[mid])


def compute_vpp_metrics(
    bars_1m,
    target_sess: str,
    scan_min: int,
    *,
    daily_atr14: float = 0.0,
    min_rvol: float = 1.5,
    lookback_days: int = 14,
) -> dict:
    """
    Strictly causal Volume-Per-Paise (VPP / Inverse Kyle's Lambda) & Paise-to-1.5x-RVOL analyzer.
    Uses ONLY strictly prior completed sessions (sess < target_sess, min <= scan_min) for the 14-day
    clock-matched book-depth baseline and today's bars strictly up to scan_min (zero look-ahead):
      - vpp_today: shares eaten per 1 paise of today's price range through scan_min.
      - rel_vpp:   vpp_today / vpp_14d_median (<0.72 = thin ask/bid vacuum; >1.85 = heavy wall/climax).
      - rupees_for_15x / atr_mult_for_15x: how many rupees (and % of Daily ATR) price would have to
        travel at today's VPP to accumulate `min_rvol` (1.5x) volume.
      - is_vacuum_candidate: catches early stealth movers (like ANGELONE) whose thin book makes
        fixed 1.5x RVOL unreachable before ATR exhaustion, guarded by directional smoothness &
        pullback absorption asymmetry.
      - is_climax_wall: flags late RVOL>=1.5x spikes where ATR is already burned (>=68%) and
        VPP spikes (>=1.85x normal), indicating distribution/exhaustion.
    """
    empty = {
        "ready": False,
        "vpp_sh_per_paise": 0.0,
        "vpp_14d_median": 0.0,
        "rel_vpp": 1.0,
        "rvol_cum": 0.0,
        "paise_for_15x": 0.0,
        "rupees_for_15x": 0.0,
        "atr_mult_for_15x": 0.0,
        "atr_used_pct": 0.0,
        "up_vpp": 0.0,
        "dn_vpp": 0.0,
        "pullback_absorb_ratio": 1.0,
        "counter_bar_pct": 0.5,
        "er_today": 0.0,
        "impulse_rel_vpp": 1.0,
        "dynamic_rvol_floor": float(min_rvol or 1.5),
        "is_vacuum_candidate": False,
        "is_climax_wall": False,
        "vpp_tag": "VPP_NORMAL",
    }
    if not bars_1m or not target_sess:
        return empty

    by_sess = {}
    for b in bars_1m:
        bs = str(b.get("sess") or "")
        bm = int(b.get("min") or 0)
        if not bs or bm > scan_min:
            continue
        if bs > target_sess:
            continue
        by_sess.setdefault(bs, []).append(b)

    today_bars = by_sess.get(target_sess) or []
    if len(today_bars) < 5:
        return empty

    prior_sessions = sorted(s for s in by_sess.keys() if s < target_sess)[-max(5, int(lookback_days or 14)):]
    if len(prior_sessions) < 4:
        return empty

    prior_vpps = []
    prior_vols = []
    for ps in prior_sessions:
        pb = by_sess[ps]
        if not pb:
            continue
        p_vol = sum(float(x.get("v") or 0.0) for x in pb)
        p_hi = max(float(x.get("h") or 0.0) for x in pb)
        p_lo = min(float(x.get("l") or 0.0) for x in pb if float(x.get("l") or 0.0) > 0.0) if any(float(x.get("l") or 0.0) > 0.0 for x in pb) else 0.0
        if p_vol <= 0.0 or p_hi <= 0.0 or p_lo <= 0.0:
            continue
        p_rng_paise = max((p_hi - p_lo) * 100.0, 5.0)
        prior_vpps.append(p_vol / p_rng_paise)
        prior_vols.append(p_vol)

    if len(prior_vpps) < 4 or not prior_vols:
        return empty

    vpp_14d = _median_positive(prior_vpps)
    avg_vol_14d = sum(prior_vols) / len(prior_vols)
    if vpp_14d <= 0.0 or avg_vol_14d <= 0.0:
        return empty

    t_vol = sum(float(x.get("v") or 0.0) for x in today_bars)
    t_open = float(today_bars[0].get("o") or today_bars[0].get("c") or 0.0)
    t_close = float(today_bars[-1].get("c") or 0.0)
    t_hi = max(float(x.get("h") or 0.0) for x in today_bars)
    t_lo = min(float(x.get("l") or 0.0) for x in today_bars if float(x.get("l") or 0.0) > 0.0) if any(float(x.get("l") or 0.0) > 0.0 for x in today_bars) else 0.0
    if t_vol <= 0.0 or t_open <= 0.0 or t_close <= 0.0 or t_hi <= 0.0 or t_lo <= 0.0:
        return empty

    day_rng_rs = max(t_hi - t_lo, 0.05)
    day_rng_paise = max(day_rng_rs * 100.0, 5.0)
    vpp_today = t_vol / day_rng_paise
    rel_vpp = vpp_today / vpp_14d
    rvol_cum = t_vol / avg_vol_14d

    target_vol_15x = float(min_rvol or 1.5) * avg_vol_14d
    paise_for_15x = target_vol_15x / max(vpp_today, 1e-6)
    rupees_for_15x = paise_for_15x / 100.0

    # Fallback ATR estimate from prior session ranges if daily_atr14 wasn't passed
    atr_val = float(daily_atr14 or 0.0)
    if atr_val <= 0.0:
        atr_val = max(t_close * 0.02, day_rng_rs)
    atr_mult_for_15x = rupees_for_15x / max(atr_val, s7.EPS)
    atr_used_pct = (day_rng_rs / max(atr_val, s7.EPS)) * 100.0

    # Directional VPP asymmetry (Up-bar VPP vs Down-bar VPP) & Directional Efficiency Ratio
    up_vol, up_paise, up_cnt = 0.0, 0.0, 0
    dn_vol, dn_paise, dn_cnt = 0.0, 0.0, 0
    abs_body_sum = 0.0
    for b in today_bars:
        bo = float(b.get("o") or 0.0)
        bc = float(b.get("c") or 0.0)
        bv = float(b.get("v") or 0.0)
        body = bc - bo
        abs_body_sum += abs(body)
        if body > 0.0:
            up_vol += bv
            up_paise += max(body * 100.0, 5.0)
            up_cnt += 1
        elif body < 0.0:
            dn_vol += bv
            dn_paise += max(abs(body) * 100.0, 5.0)
            dn_cnt += 1

    up_vpp = (up_vol / up_paise) if up_paise > 0.0 else 0.0
    dn_vpp = (dn_vol / dn_paise) if dn_paise > 0.0 else 0.0
    is_bull = (t_close >= t_open)
    dir_bars = max(1, up_cnt + dn_cnt)
    if is_bull:
        counter_bar_pct = dn_cnt / dir_bars
        pullback_absorb_ratio = (dn_vpp / max(up_vpp, 1e-6)) if (up_vpp > 0.0 and dn_vpp > 0.0) else (1.5 if dn_cnt == 0 else 1.0)
        impulse_vpp = up_vpp
    else:
        counter_bar_pct = up_cnt / dir_bars
        pullback_absorb_ratio = (up_vpp / max(dn_vpp, 1e-6)) if (dn_vpp > 0.0 and up_vpp > 0.0) else (1.5 if up_cnt == 0 else 1.0)
        impulse_vpp = dn_vpp

    # Late-window impulse VPP check (last 10 bars) to catch sudden buying/selling climax walls
    recent_bars = today_bars[-min(10, len(today_bars)):]
    rec_vol = sum(float(x.get("v") or 0.0) for x in recent_bars)
    rec_hi = max(float(x.get("h") or 0.0) for x in recent_bars)
    rec_lo = min(float(x.get("l") or 0.0) for x in recent_bars if float(x.get("l") or 0.0) > 0.0) if any(float(x.get("l") or 0.0) > 0.0 for x in recent_bars) else 0.0
    rec_vpp = (rec_vol / max((rec_hi - rec_lo) * 100.0, 5.0)) if (rec_hi > 0.0 and rec_lo > 0.0) else vpp_today
    impulse_rel_vpp = max(rec_vpp / vpp_14d, (impulse_vpp / vpp_14d) if impulse_vpp > 0.0 else 0.0)

    er_today = abs(t_close - t_open) / max(abs_body_sum, s7.EPS)
    eff_min_rvol = float(min_rvol or 1.5)
    dyn_floor = round(max(0.85, min(eff_min_rvol, eff_min_rvol * rel_vpp)), 2)

    # Rule A: Thin-Book Institutional Vacuum (catches ANGELONE-style stealth markup before ATR exhaustion)
    is_vacuum = (
        rvol_cum < eff_min_rvol
        and rvol_cum >= dyn_floor
        and rel_vpp <= 0.72
        and atr_mult_for_15x >= 0.75
        and atr_used_pct <= 65.0
        and er_today >= 0.38
        and (pullback_absorb_ratio >= 0.85 or counter_bar_pct <= 0.30)
    )

    # Rule B: Late Climax / Distribution Wall (blocks chasing after ATR burned + VPP spikes)
    is_climax = (
        rvol_cum >= eff_min_rvol
        and atr_used_pct >= 68.0
        and (rel_vpp >= 1.85 or impulse_rel_vpp >= 2.25)
    )

    tag = "VPP_VACUUM" if is_vacuum else ("VPP_CLIMAX_WALL" if is_climax else "VPP_NORMAL")
    return {
        "ready": True,
        "vpp_sh_per_paise": round(vpp_today, 1),
        "vpp_14d_median": round(vpp_14d, 1),
        "rel_vpp": round(rel_vpp, 2),
        "rvol_cum": round(rvol_cum, 2),
        "paise_for_15x": round(paise_for_15x, 0),
        "rupees_for_15x": round(rupees_for_15x, 2),
        "atr_mult_for_15x": round(atr_mult_for_15x, 2),
        "atr_used_pct": round(atr_used_pct, 1),
        "up_vpp": round(up_vpp, 1),
        "dn_vpp": round(dn_vpp, 1),
        "pullback_absorb_ratio": round(pullback_absorb_ratio, 2),
        "counter_bar_pct": round(counter_bar_pct, 2),
        "er_today": round(er_today, 2),
        "impulse_rel_vpp": round(impulse_rel_vpp, 2),
        "dynamic_rvol_floor": dyn_floor,
        "is_vacuum_candidate": bool(is_vacuum),
        "is_climax_wall": bool(is_climax),
        "vpp_tag": tag,
    }


def print_vpp_ab_report(base_trades, vacuum_extra_trades, args):
    """Print clean head-to-head A/B benchmark for VPP Vacuum Discovery & Climax Wall Rejection."""
    base_no_climax = [t for t in base_trades if t.get("vpp_tag") != "VPP_CLIMAX_WALL"]
    climax_blocked = [t for t in base_trades if t.get("vpp_tag") == "VPP_CLIMAX_WALL"]
    plus_vacuum = list(base_trades) + list(vacuum_extra_trades)
    full_vpp = list(base_no_climax) + list(vacuum_extra_trades)

    print("\n" + "=" * 112)
    print("VPP (VOLUME-PER-PAISE / KYLE'S LAMBDA) & PAISE-TO-1.5x-RVOL HEAD-TO-HEAD A/B BENCHMARK")
    print("=" * 112)
    hdr = (
        f"{'Strategy Arm':<28} {'Trades':>6} {'W/L/S':>9} {'Win%':>7} "
        f"{'Net R':>8} {'Avg R':>7} {'PF':>6} {'MaxDD':>7} {'OptAvg%':>8} {'Opt P&L INR':>13}"
    )
    print(hdr)
    print("-" * len(hdr))
    arms = [
        ("1. BASELINE (Fixed RVOL)", base_trades),
        ("2. +VPP VACUUM (Thin Book)", plus_vacuum),
        ("3. BASELINE - CLIMAX WALL", base_no_climax),
        ("4. FULL VPP (Vac + Climax)", full_vpp),
    ]
    for lbl, subset in arms:
        st = compute_stats(subset, win_r=args.win_r)
        wls = f"{st['wins']}/{st['losses']}/{st['scratches']}"
        opt_s = f"{st['opt_avg_ret_pct']:>+7.1f}%" if st["opt_count"] > 0 else "     n/a"
        inr_s = f"Rs.{st['opt_net_pnl_inr']:>+9,.0f}" if st["opt_count"] > 0 else "          n/a"
        print(
            f"{lbl:<28} {st['count']:>6} {wls:>9} {st['win_rate']:>6.1f}% "
            f"{st['net_r']:>+8.2f} {st['avg_r']:>+7.2f} {st['profit_factor']:>6.2f} "
            f"{-st['max_dd_r']:>+7.2f} {opt_s:>8} {inr_s:>13}"
        )

    if vacuum_extra_trades:
        st_v = compute_stats(vacuum_extra_trades, win_r=args.win_r)
        print(
            f"\n--- EXTRA VPP_VACUUM TRADES CAUGHT ({len(vacuum_extra_trades)} trades | "
            f"Win%: {st_v['win_rate']:.1f}% | Net R: {st_v['net_r']:+.2f}R | Opt P&L: Rs.{st_v['opt_net_pnl_inr']:+,.0f}) ---"
        )
        print(
            f"{'Date':<10} {'Symbol':<12} {'Side':<5} {'RVOL':>5} {'Sh/Ps':>7} {'RelVPP':>6} "
            f"{'Rs->1.5x':>9} {'ATR1.5x':>7} {'ATR%':>5} {'NetR':>7} {'Opt%':>7} {'Outcome'}"
        )
        for t in vacuum_extra_trades:
            opt_p = f"{t['opt_ret_pct']:>+6.1f}%" if t.get("opt_sim") == "REAL_OPT_1M" else "   n/a"
            print(
                f"{t['date']:<10} {t['symbol'][:12]:<12} {t['side'][:5]:<5} {t['rvol']:>5.2f} "
                f"{t.get('vpp_sh_per_paise', 0.0):>7.1f} {t.get('rel_vpp', 1.0):>5.2f}x "
                f"Rs.{t.get('rupees_for_15x', 0.0):>6.1f} {t.get('atr_mult_for_15x', 0.0):>6.2f}x "
                f"{t.get('atr_used_pct', 0.0):>4.0f}% {t['r_mult']:>+7.2f} {opt_p:>7} {t['exit_bucket']}"
            )
    else:
        print("\n--- EXTRA VPP_VACUUM TRADES CAUGHT: 0 (no additional stocks passed all 10 pillars + UOA + Buy-Only gates) ---")

    if climax_blocked:
        st_c = compute_stats(climax_blocked, win_r=args.win_r)
        print(
            f"\n--- VPP_CLIMAX_WALL TRADES BLOCKED ({len(climax_blocked)} trades | "
            f"Their actual Win%: {st_c['win_rate']:.1f}% | Their Net R: {st_c['net_r']:+.2f}R) ---"
        )
        for t in climax_blocked:
            print(
                f"  {t['date']} {t['symbol']:<12} {t['side']:<5} RVOL {t['rvol']:.2f}x | "
                f"RelVPP {t.get('rel_vpp', 1.0):.2f}x | ATR Used {t.get('atr_used_pct', 0.0):.0f}% | "
                f"Actual: {t['r_mult']:+.2f}R ({t['exit_bucket']})"
            )
    else:
        print("--- VPP_CLIMAX_WALL TRADES BLOCKED: 0 ---")
    print("=" * 112)


def _bucket_exit_reason(status: str, exit_reason: str, t1_booked: bool = False, t2_booked: bool = False) -> str:
    st = str(status or "").upper()
    r = str(exit_reason or "").upper()
    if st in ("PENDING", "EXPIRED") or "NO CONFIRMED SETUP" in r:
        return "UNTRIGGERED"
    if "TIME" in st or "TIME" in r or "STALL" in r:
        return "TIME_STOP"
    if "SL" in st or "STOP" in r:
        if t2_booked:
            return "T2+TRAIL_SL"
        if t1_booked:
            return "T1+BE/TRAIL_SL"
        return "SL_HIT"
    if "PROFIT" in st or "TARGET" in r:
        return "PROFIT_TARGET"
    if st in ("IN_TREND", "ACTIVE"):
        if t2_booked:
            return "EOD_T2_RUNNER"
        if t1_booked:
            return "EOD_T1_RUNNER"
        return "SURVIVED_EOD"
    return st[:24] or "OTHER"


def simulate_buy_only_option_trade(
    opt_bars_day,
    *,
    entry_min: int,
    opt_entry_px: float,
    opt_sl_px: float,
    opt_t1_px: float,
    opt_t2_px: float,
    eod_min: int = 925,
    exit_min_override: int = -1,
    underlying_exit_status: str = "",
    underlying_anchored_sl: bool = True,
    lot_size: int = 0,
    lots: int = 1,
    rt_friction_pct: float = 0.45,
):
    """
    Strictly causal 3-stage (50% T1 / 30% T2 / 20% Runner) Buy-Only Option replay on actual 1m option bars.
    Starts strictly from the causal entry_min candle through eod_min.
    Follows McMillan's underlying-anchored stop-loss discipline by default (underlying_anchored_sl=True):
      - Before T1 is booked: stop-loss is governed by the underlying structural exit (exit_min_override)
        rather than noisy 1-minute option bid-ask wicks, with a 2.0R closing-bar catastrophe guard.
      - After T1/T2 is booked: active_sl steps up to breakeven (after T1) and T1 floor (after T2)
        to lock in realized option gains on remaining runner lots.
    Returns dict with exact option entry/exit prices, net % return, net R-multiple, peak R, MAE R, and INR P&L.
    """
    if not opt_bars_day or entry_min < 0:
        return None
    post = [b for b in opt_bars_day if int(b["min"]) >= entry_min and int(b["min"]) <= eod_min]
    if not post:
        return None

    ent_px = float(post[0]["c"])
    if ent_px <= 0.0:
        ent_px = float(opt_entry_px or 0.0)
    if ent_px <= 0.0:
        return None

    # Scale SL / T1 / T2 offsets cleanly to the actual causal option entry fill price
    # Enforce a 4.0% minimum option risk floor so trailed breakeven stops can NEVER collapse risk_pts to ₹0.05
    base_ent = float(opt_entry_px or ent_px)
    min_risk_pts = max(0.05, ent_px * 0.04)
    raw_risk = (base_ent - float(opt_sl_px or 0.0)) if (opt_sl_px and base_ent > opt_sl_px) else ent_px * 0.12
    risk_pts = max(min_risk_pts, raw_risk)
    t1_pts = max(0.05, (float(opt_t1_px or 0.0) - base_ent) if (opt_t1_px and opt_t1_px > base_ent) else risk_pts * 1.2)
    t2_pts = max(t1_pts + 0.05, (float(opt_t2_px or 0.0) - base_ent) if (opt_t2_px and opt_t2_px > base_ent) else risk_pts * 2.0)

    sl_lv = max(0.05, ent_px - risk_pts)
    catastrophe_sl_lv = max(0.05, ent_px - (2.0 * risk_pts))
    t1_lv = ent_px + t1_pts
    t2_lv = ent_px + t2_pts
    rt_cost = max(0.05, ent_px * (float(rt_friction_pct or 0.45) / 100.0))
    net_risk = max(min_risk_pts, risk_pts + rt_cost)
    u_exit_st = str(underlying_exit_status or "").upper()

    rem = 1.0
    realized_pts = 0.0
    t1_hit = False
    t2_hit = False
    active_sl = sl_lv
    peak_px = ent_px
    trough_px = ent_px
    exit_px = ent_px
    exit_min = int(post[-1]["min"])
    exit_reason = "EOD_CLOSE"
    status = "ACTIVE"

    for idx_b, b in enumerate(post):
        bm = int(b["min"])
        hi = float(b["h"])
        lo = float(b["l"])
        cl = float(b["c"])
        if hi > peak_px:
            peak_px = hi
        if lo < trough_px:
            trough_px = lo

        # Skip entry bar itself for immediate SL/target fill (causal: fill happens at bar close)
        if idx_b == 0:
            continue

        # 1) Profit-lock trailing stop (post-T1 breakeven / post-T2 T1-floor), or raw option SL if anchored mode is disabled
        if (t1_hit or not underlying_anchored_sl) and lo <= active_sl:
            realized_pts += rem * (active_sl - ent_px)
            rem = 0.0
            exit_px = active_sl
            exit_min = bm
            exit_reason = "T2_TRAIL_SL" if t2_hit else ("T1_BE_SL" if t1_hit else "OPT_SL_HIT")
            status = "PROFIT_EXIT" if (realized_pts - rt_cost) > 0.0 else "SL_HIT"
            break

        # 2) Pre-T1 catastrophe closing guard under McMillan underlying-anchored SL (protects against severe IV collapse)
        if underlying_anchored_sl and (not t1_hit) and cl <= catastrophe_sl_lv:
            realized_pts += rem * (cl - ent_px)
            rem = 0.0
            exit_px = cl
            exit_min = bm
            exit_reason = "OPT_CATASTROPHE_SL"
            status = "SL_HIT"
            break

        # 3) 3-Stage Option Profit Booking (50% T1 / 30% T2 / 20% Runner)
        if (not t1_hit) and hi >= t1_lv:
            t1_hit = True
            realized_pts += 0.50 * (t1_lv - ent_px)
            rem -= 0.50
            active_sl = max(active_sl, ent_px)  # Move SL to breakeven after T1
            status = "IN_TREND"

        if (not t2_hit) and hi >= t2_lv:
            t2_hit = True
            realized_pts += 0.30 * (t2_lv - ent_px)
            rem -= 0.30
            active_sl = max(active_sl, t1_lv)  # Lock T1 floor on final 20% runner
            status = "IN_TREND"

        # 4) Underlying structural SL / time-stop / profit exit at exit_min_override (McMillan underlying anchor)
        if exit_min_override > 0 and bm >= exit_min_override and rem > 0.0:
            realized_pts += rem * (cl - ent_px)
            rem = 0.0
            exit_px = cl
            exit_min = bm
            net_now = realized_pts - rt_cost
            if "SL" in u_exit_st:
                exit_reason = "UNDERLYING_SL_HIT"
                status = "PROFIT_EXIT" if net_now > 0.0 else "SL_HIT"
            elif "TIME" in u_exit_st:
                exit_reason = "UNDERLYING_TIME_STOP"
                status = "PROFIT_EXIT" if net_now > 0.0 else "TIME_STOP"
            elif "PROFIT" in u_exit_st:
                exit_reason = "UNDERLYING_PROFIT"
                status = "PROFIT_EXIT" if net_now > 0.0 else "SL_HIT"
            else:
                exit_reason = "UNDERLYING_EXIT"
                status = "PROFIT_EXIT" if net_now > 0.0 else "TIME_STOP"
            break

    if rem > 0.0:
        last_c = float(post[-1]["c"])
        realized_pts += rem * (last_c - ent_px)
        exit_px = last_c
        exit_min = int(post[-1]["min"])
        exit_reason = "EOD_T2_RUNNER" if t2_hit else ("EOD_T1_RUNNER" if t1_hit else "EOD_CLOSE")
        status = "IN_TREND" if t1_hit else "ACTIVE"

    net_pts = realized_pts - rt_cost
    opt_net_r = round(net_pts / net_risk, 3)
    opt_ret_pct = round((net_pts / max(ent_px, s7.EPS)) * 100.0, 2)
    opt_peak_r = round(max(0.0, peak_px - ent_px) / net_risk, 3)
    opt_mae_r = round(max(0.0, ent_px - trough_px) / net_risk, 3)
    qty = max(1, int(lot_size or 0) * max(1, int(lots or 1))) if int(lot_size or 0) > 0 else 0
    opt_pnl_inr = round(net_pts * qty, 0) if qty > 0 else 0.0

    return {
        "opt_entry_px": round(ent_px, 2),
        "opt_exit_px": round(exit_px, 2),
        "opt_exit_time": s7._fmt_min(exit_min),
        "opt_net_pts": round(net_pts, 2),
        "opt_ret_pct": opt_ret_pct,
        "opt_net_r": opt_net_r,
        "opt_peak_r": opt_peak_r,
        "opt_mae_r": opt_mae_r,
        "opt_t1_hit": t1_hit,
        "opt_t2_hit": t2_hit,
        "opt_status": status,
        "opt_exit_reason": exit_reason,
        "opt_pnl_inr": opt_pnl_inr,
    }


def _dedupe_best_index_strikes_scan(rows, top_k: int = 5):
    """
    Strictly causal best-strike filter at scan_time for INDEX_OPTIONS:
    Rows are already ordered by System 7 v3 Empirical Cascade + Buy-Only Intraday Positive Priority.
    Keeps only the single #1 ranked strike per (underlying_symbol, opt_type).
    """
    seen = set()
    kept = []
    for r in rows:
        key = (str(r.get("underlying_symbol") or ""), str(r.get("opt_type") or ""))
        if key in seen:
            continue
        seen.add(key)
        kept.append(r)
        if len(kept) >= top_k:
            break
    return kept


def _select_picks_from_dual(dual_dict, list_filter: str, top_k: int):
    lf = str(list_filter or "list1").strip().lower()
    if lf == "both":
        picks = list(dual_dict.get("both_rows") or [])
    elif lf == "list2":
        picks = list(dual_dict.get("by_score") or [])
    elif lf == "combined":
        picks = list(dual_dict.get("combined_unique") or [])
    else:
        picks = list(dual_dict.get("by_pillars") or [])
    return picks[:top_k]


def _extract_lots_from_qty_label(qty_label: str) -> int:
    m = re.search(r"(\d+)\s+Lot", str(qty_label or ""))
    return int(m.group(1)) if m else 1


def compute_stats(trades, win_r: float = 0.10):
    n = len(trades)
    if n == 0:
        return {
            "count": 0, "wins": 0, "losses": 0, "scratches": 0,
            "win_rate": 0.0, "net_r": 0.0, "avg_r": 0.0, "avg_peak_r": 0.0,
            "avg_mae_r": 0.0, "profit_factor": 0.0, "max_dd_r": 0.0,
            "max_win_r": 0.0, "max_loss_r": 0.0,
            "opt_count": 0, "opt_avg_ret_pct": 0.0, "opt_net_pnl_inr": 0.0, "opt_inr_pf": 0.0,
        }
    rs = [float(t["r_mult"]) for t in trades]
    peaks = [float(t["peak_r"]) for t in trades]
    maes = [float(t.get("mae_r") or 0.0) for t in trades]
    wins = [r for r in rs if r >= win_r - 1e-9]
    losses = [r for r in rs if r < 0.0]
    scratches = [r for r in rs if 0.0 <= r < win_r - 1e-9]
    gross_win = sum(r for r in rs if r > 0.0)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (99.99 if gross_win > 0.0 else 0.0)

    # Max drawdown in R on chronological equity curve
    eq = 0.0
    eq_peak = 0.0
    max_dd = 0.0
    for r in rs:
        eq += r
        if eq > eq_peak:
            eq_peak = eq
        dd = eq_peak - eq
        if dd > max_dd:
            max_dd = dd

    opt_trades = [t for t in trades if t.get("opt_sim") == "REAL_OPT_1M"]
    opt_avg_ret = (sum(float(t.get("opt_ret_pct") or 0.0) for t in opt_trades) / len(opt_trades)) if opt_trades else 0.0
    opt_net_inr = sum(float(t.get("opt_pnl_inr") or 0.0) for t in opt_trades) if opt_trades else 0.0
    opt_gw_inr = sum(float(t.get("opt_pnl_inr") or 0.0) for t in opt_trades if float(t.get("opt_pnl_inr") or 0.0) > 0.0)
    opt_gl_inr = abs(sum(float(t.get("opt_pnl_inr") or 0.0) for t in opt_trades if float(t.get("opt_pnl_inr") or 0.0) < 0.0))
    opt_inr_pf = (opt_gw_inr / opt_gl_inr) if opt_gl_inr > 1e-9 else (99.99 if opt_gw_inr > 0.0 else 0.0)

    return {
        "count": n,
        "wins": len(wins),
        "losses": len(losses),
        "scratches": len(scratches),
        "win_rate": (len(wins) / n) * 100.0,
        "net_r": sum(rs),
        "avg_r": sum(rs) / n,
        "avg_peak_r": sum(peaks) / n,
        "avg_mae_r": sum(maes) / n,
        "profit_factor": pf,
        "max_dd_r": max_dd,
        "max_win_r": max(rs),
        "max_loss_r": min(rs),
        "opt_count": len(opt_trades),
        "opt_avg_ret_pct": opt_avg_ret,
        "opt_net_pnl_inr": opt_net_inr,
        "opt_inr_pf": opt_inr_pf,
    }


def _print_stats_table(title: str, grouped_items, win_r: float):
    non_empty = [(lbl, sub) for lbl, sub in grouped_items if sub]
    if not non_empty:
        return
    print(f"\n=== {title} ===")
    hdr = (
        f"{'Segment':<24} {'Trades':>6} {'Wins':>5} {'Loss':>5} {'Scr':>4} "
        f"{'Win%':>7} {'Net R':>8} {'Avg R':>7} {'Pk R':>6} {'MAE':>6} {'PF':>6}"
    )
    print(hdr)
    print("-" * len(hdr))
    for label, subset in non_empty:
        st = compute_stats(subset, win_r=win_r)
        print(
            f"{str(label)[:24]:<24} {st['count']:>6} {st['wins']:>5} {st['losses']:>5} {st['scratches']:>4} "
            f"{st['win_rate']:>6.1f}% {st['net_r']:>+8.2f} {st['avg_r']:>+7.2f} "
            f"{st['avg_peak_r']:>+6.2f} {st['avg_mae_r']:>6.2f} {st['profit_factor']:>6.2f}"
        )


def print_backtest_report(trades, untriggered_cnt: int, args, start_dt, end_dt, trading_days, day_regimes):
    overall = compute_stats(trades, win_r=args.win_r)
    uoa_txt = "UOA ON" if (args.mode == "STOCK_FNO" and args.uoa_filter) else "UOA OFF"
    pos_txt = "Buy-Only +ve Gate ON" if (args.mode != "CASH_EQUITY" and args.only_intraday_pos) else "Buy-Only +ve Gate OFF"
    stk_txt = " | Best-Strike-Only" if (args.mode == "INDEX_OPTIONS" and args.best_strike_only) else ""
    print("\n" + "=" * 102)
    print(
        f"SYSTEM 7 v3 HISTORICAL BACKTEST REPORT [{args.mode} | {args.strategy.upper()}] | "
        f"{start_dt} to {end_dt} ({len(trading_days)} trading days)"
    )
    print(
        f"Causal Scan: {args.scan_time} IST -> EOD: {args.eod_time} IST | List: {args.list_filter.upper()} (Top {args.top_n}) | "
        f"Win >= {args.win_r:+.2f}R | ORB: {args.orb_min}m | Expiry: {args.expiry} | {uoa_txt} | {pos_txt}{stk_txt}"
    )
    print(f"Cascade Order: {s7.PILLAR_CASCADE_LABEL}")
    print("=" * 102)

    if overall["count"] == 0:
        print(f"No executed qualifying trades found across the selected date range (Untriggered watchlist: {untriggered_cnt}).")
        return

    print(
        f"Executed Trades: {overall['count']} (Untriggered Watchlist: {untriggered_cnt}) | "
        f"Wins: {overall['wins']} | Losses: {overall['losses']} | Scratches: {overall['scratches']}\n"
        f"Win Rate:        {overall['win_rate']:.2f}% | Net R: {overall['net_r']:+.2f}R | "
        f"Avg R: {overall['avg_r']:+.2f}R | Profit Factor: {overall['profit_factor']:.2f} | Max DD: -{overall['max_dd_r']:.2f}R\n"
        f"Avg Peak R:      {overall['avg_peak_r']:+.2f}R | Avg MAE R: {overall['avg_mae_r']:.2f}R | "
        f"Best Trade: {overall['max_win_r']:+.2f}R | Worst Trade: {overall['max_loss_r']:+.2f}R"
    )
    if overall["opt_count"] > 0:
        print(
            f"Real Option 1m:  {overall['opt_count']}/{overall['count']} trades replayed on actual option candles | "
            f"Avg Opt Return: {overall['opt_avg_ret_pct']:+.2f}% | INR PF: {overall['opt_inr_pf']:.2f} | "
            f"Total Est. P&L: Rs.{overall['opt_net_pnl_inr']:+,.0f}"
        )

    _print_stats_table(
        "BREAKDOWN BY DUAL TOP-5 QUALIFICATION",
        [
            ("★ BOTH LISTS", [t for t in trades if t["in_both_lists"]]),
            ("LIST 1 ONLY (Cascade)", [t for t in trades if t["in_list1"] and not t["in_both_lists"]]),
            ("LIST 2 ONLY (Score)", [t for t in trades if t["in_list2"] and not t["in_both_lists"]]),
        ],
        args.win_r,
    )

    _print_stats_table(
        "BREAKDOWN BY 10-PILLAR SCORE TIER",
        [
            ("10/10 ELITE", [t for t in trades if int(t["pillars_good"]) >= 10]),
            ("9/10 STRONG", [t for t in trades if int(t["pillars_good"]) == 9]),
            ("8/10 SOLID", [t for t in trades if int(t["pillars_good"]) == 8]),
            ("<=7/10 WATCH", [t for t in trades if int(t["pillars_good"]) <= 7]),
        ],
        args.win_r,
    )

    if args.mode != "CASH_EQUITY":
        _print_stats_table(
            "BREAKDOWN BY BUY-ONLY INTRADAY FILTER",
            [
                ("INTRADAY +VE BUY", [t for t in trades if t["buy_only_pos_ok"]]),
                ("DEEP-ITM IV SHIELD", [t for t in trades if t["stepped_iv_shield"]]),
                ("SKIP/LOW INTRADAY", [t for t in trades if not t["buy_only_pos_ok"]]),
                ("SL STAYS ITM", [t for t in trades if t["sl_stays_itm"]]),
                ("SL GOES OTM", [t for t in trades if not t["sl_stays_itm"]]),
            ],
            args.win_r,
        )

    playbooks = sorted({t["playbook"] for t in trades if t.get("playbook")})
    _print_stats_table(
        "BREAKDOWN BY PLAYBOOK",
        [(pb, [t for t in trades if t["playbook"] == pb]) for pb in playbooks],
        args.win_r,
    )

    _print_stats_table(
        "BREAKDOWN BY DIRECTION & INSTRUMENT",
        [
            ("LONG (BUY CE)", [t for t in trades if t["side"] == "LONG"]),
            ("SHORT (BUY PE)", [t for t in trades if t["side"] == "SHORT"]),
            ("CE Options", [t for t in trades if t["opt_type"] == "CE"]),
            ("PE Options", [t for t in trades if t["opt_type"] == "PE"]),
            ("Cash Equity", [t for t in trades if t["opt_type"] == "EQ"]),
        ],
        args.win_r,
    )

    def _regime_align(t):
        rg = str(t.get("regime") or "").upper()
        sd = str(t.get("side") or "").upper()
        if ("BULL" in rg and sd == "LONG") or ("BEAR" in rg and sd == "SHORT"):
            return "WITH_TREND"
        if ("BULL" in rg and sd == "SHORT") or ("BEAR" in rg and sd == "LONG"):
            return "COUNTER_TREND"
        if "ROTATION" in rg:
            return "SECTOR_ROTATION"
        return "CHOP / SELECTIVE"

    _print_stats_table(
        "BREAKDOWN BY REGIME ALIGNMENT",
        [
            ("WITH_TREND", [t for t in trades if _regime_align(t) == "WITH_TREND"]),
            ("CHOP / SELECTIVE", [t for t in trades if _regime_align(t) == "CHOP / SELECTIVE"]),
            ("SECTOR_ROTATION", [t for t in trades if _regime_align(t) == "SECTOR_ROTATION"]),
            ("COUNTER_TREND", [t for t in trades if _regime_align(t) == "COUNTER_TREND"]),
        ],
        args.win_r,
    )

    buckets = sorted({t["exit_bucket"] for t in trades})
    _print_stats_table(
        "BREAKDOWN BY EXIT REASON",
        [(b, [t for t in trades if t["exit_bucket"] == b]) for b in buckets],
        args.win_r,
    )

    dates = sorted({t["date"] for t in trades})
    _print_stats_table(
        "DAY-BY-DAY SUMMARY",
        [(f"{d} ({day_regimes.get(d, '')[:10]})", [t for t in trades if t["date"] == d]) for d in dates],
        args.win_r,
    )


def save_trades_csv(trades, csv_path: str):
    if not csv_path:
        return
    fieldnames = [
        "date", "scan_time", "mode", "symbol", "sector", "side", "action", "playbook",
        "regime", "pillars_good", "pillar_total_50", "in_both_lists", "in_list1", "in_list2",
        "rvol", "contract", "opt_type", "moneyness", "est_delta", "dte",
        "intrinsic_pct", "sl_stays_itm", "buy_only_pos_ok", "stepped_iv_shield",
        "bsm_proj_t1_pct", "bsm_proj_rr", "bsm_drag_pct", "pure_alpha_pct", "uoa_verdict",
        "entry_time", "entry_px", "exit_time", "exit_px", "status", "exit_bucket", "exit_reason",
        "r_mult", "underlying_r", "peak_r", "mae_r", "move_pct",
        "opt_sim", "opt_entry_px", "opt_exit_px", "opt_ret_pct", "opt_net_r", "opt_pnl_inr",
        "vpp_sh_per_paise", "rel_vpp", "rupees_for_15x", "atr_mult_for_15x", "atr_used_pct", "vpp_tag",
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(trades)
    print(f"\nSaved {len(trades)} executed trades to: {csv_path}")


def _build_trade_record(
    sess: str,
    scan_row: dict,
    eod_row: dict,
    *,
    args,
    regime_bias: str,
    in_both: bool,
    in_l1: bool,
    in_l2: bool,
    opt_sim_res=None,
    scan_min: int = -1,
    u_scan_ltp: float = 0.0,
):
    """Combine causal scan-time selection metadata with EOD forward outcome into one normalized trade dict."""
    si = scan_row.get("strike_info") or {}
    po = si.get("payoff_opt") if isinstance(si.get("payoff_opt"), dict) else {}
    pa = si.get("pure_alpha") if isinstance(si.get("pure_alpha"), dict) else {}
    uoa = scan_row.get("uoa_ctx") if isinstance(scan_row.get("uoa_ctx"), dict) else {}

    # Underlying outcome from EOD evaluation — exclude PENDING / EXPIRED / never-triggered setups
    eod_status = str(eod_row.get("status") or "PENDING").upper()
    entry_time_str = str(eod_row.get("entry_time") or "").strip()
    if eod_status in ("PENDING", "EXPIRED") or not entry_time_str:
        return None  # Never triggered by EOD (untriggered watchlist, NOT an executed trade)

    # Strict Zero Look-Ahead Causal Entry Enforcement:
    # A trader scanning at scan_time CANNOT enter retroactively before scan_time or enter a trade already closed!
    ent_m = _parse_hhmm_min(entry_time_str, -1)
    ext_t_raw = str(eod_row.get("exit_time") or "").strip()
    ext_m = _parse_hhmm_min(ext_t_raw, -1) if ext_t_raw else -1
    if scan_min > 0 and ext_m > 0 and ext_m <= scan_min:
        return None  # Already exited before scan_time

    is_opt_mode = (args.mode != "CASH_EQUITY")
    opt_type = str(si.get("opt_type") or ("CE" if scan_row.get("side") == "LONG" else "PE")).upper() if is_opt_mode else "EQ"
    raw_side = str(scan_row.get("side") or "").upper()
    norm_side = ("LONG" if opt_type == "CE" else "SHORT") if (is_opt_mode and opt_type in ("CE", "PE")) else raw_side

    risk_pct_u = max(float(eod_row.get("risk_pct") or 0.5), 0.10)
    fric_r = float(args.friction_pct or s7.DEFAULT_FRICTION_PCT) / risk_pct_u
    if scan_min > 0 and ent_m >= 0 and ent_m < scan_min:
        # Causal fill happens at scan_time (not retroactive breakout price!) -> re-anchor underlying_r from scan_time underlying LTP
        causal_entry_time = s7._fmt_min(scan_min)
        u_fill_px = float(u_scan_ltp or 0.0)
        if u_fill_px <= 0.0:
            u_fill_px = float(scan_row.get("spot_ref_px") if scan_row.get("is_option_strike") else (scan_row.get("ltp") or 0.0))
        if u_fill_px <= 0.0:
            u_fill_px = float(eod_row.get("entry_px") or 0.0)
        u_exit_px = float(eod_row.get("exit_px") or eod_row.get("ltp") or u_fill_px)
        u_risk_dist = max(float(eod_row.get("risk_dist") or 0.0), u_fill_px * (risk_pct_u / 100.0), s7.EPS)
        u_sgn = 1.0 if norm_side == "LONG" else -1.0
        raw_u_r = ((u_exit_px - u_fill_px) * u_sgn) / u_risk_dist
        causal_entry_px = round(u_fill_px, 2)
    else:
        causal_entry_time = entry_time_str
        causal_entry_px = round(float(eod_row.get("entry_px") or scan_row.get("entry_px") or 0.0), 2)
        raw_u_r = float(
            eod_row.get("realized_r")
            if eod_status in ("PROFIT_EXIT", "TIME_STOP", "SL_HIT", "TRAIL_EXIT", "TIME_VWAP_EXIT", "EOD_EXIT")
            else eod_row.get("move_r", 0.0)
        )
    u_net_r = round(raw_u_r - fric_r, 3)

    if isinstance(opt_sim_res, dict):
        primary_r = float(opt_sim_res["opt_net_r"])
        peak_r = float(opt_sim_res["opt_peak_r"])
        mae_r = float(opt_sim_res["opt_mae_r"])
        move_pct = float(opt_sim_res["opt_ret_pct"])
        final_status = str(opt_sim_res["opt_status"])
        final_exit_t = str(opt_sim_res["opt_exit_time"])
        final_exit_px = float(opt_sim_res["opt_exit_px"])
        final_reason = str(opt_sim_res["opt_exit_reason"])
        exit_bkt = _bucket_exit_reason(
            final_status, final_reason,
            t1_booked=bool(opt_sim_res.get("opt_t1_hit")),
            t2_booked=bool(opt_sim_res.get("opt_t2_hit")),
        )
        opt_sim_lbl = "REAL_OPT_1M"
    else:
        primary_r = u_net_r
        peak_r = round(float(eod_row.get("mfe_r") or eod_row.get("peak_r") or 0.0), 3)
        mae_r = round(float(eod_row.get("mae_r") or 0.0), 3)
        move_pct = round(float(eod_row.get("move_pct") or 0.0), 2)
        final_status = eod_status
        final_exit_t = str(eod_row.get("exit_time") or args.eod_time)
        final_exit_px = round(float(eod_row.get("exit_px") or eod_row.get("ltp") or 0.0), 2)
        final_reason = str(eod_row.get("exit_reason") or f"EOD {args.eod_time}")
        exit_bkt = _bucket_exit_reason(
            eod_status, final_reason,
            t1_booked=bool(eod_row.get("t1_booked")),
            t2_booked=bool(eod_row.get("t2_booked")),
        )
        opt_sim_lbl = "UNDERLYING"

    return {
        "date": sess,
        "scan_time": args.scan_time,
        "mode": args.mode,
        "symbol": str(scan_row.get("symbol") or ""),
        "sector": str(scan_row.get("sector") or ""),
        "side": norm_side,
        "action": str(scan_row.get("action_label") or ""),
        "playbook": str(scan_row.get("playbook") or ""),
        "regime": str(regime_bias or ""),
        "pillars_good": int(scan_row.get("pillars_good_10") or scan_row.get("pillars_good_9") or 0),
        "pillar_total_50": int(scan_row.get("pillar_total_50") or scan_row.get("pillar_total_45") or 0),
        "in_both_lists": bool(in_both),
        "in_list1": bool(in_l1),
        "in_list2": bool(in_l2),
        "rvol": round(float(scan_row.get("rvol") or 0.0), 2),
        "contract": str(si.get("contract") or "CASH"),
        "opt_type": opt_type,
        "moneyness": str(si.get("moneyness") or ""),
        "est_delta": round(float(si.get("est_delta") or 0.0), 2),
        "dte": int(si.get("dte") or 0),
        "intrinsic_pct": round(float(si.get("intrinsic_pct") or 0.0), 1),
        "sl_stays_itm": bool(si.get("sl_stays_itm") is True),
        "buy_only_pos_ok": bool(po.get("intraday_positive_ok")) if po.get("ready") else (args.mode == "CASH_EQUITY"),
        "stepped_iv_shield": bool(si.get("stepped_for_intraday_pos")),
        "bsm_proj_t1_pct": round(float(po.get("naked_roc_t1_pct") or 0.0), 1) if po.get("ready") else 0.0,
        "bsm_proj_rr": round(float(po.get("naked_rr_t1") or 0.0), 2) if po.get("ready") else 0.0,
        "bsm_drag_pct": round(float(po.get("theta_iv_drag_pct") or 0.0), 1) if po.get("ready") else 0.0,
        "pure_alpha_pct": round(float(pa.get("opt_alpha_pct") or 0.0), 1) if pa.get("has_live_alpha") else 0.0,
        "uoa_verdict": str(uoa.get("verdict") or ""),
        "entry_time": causal_entry_time,
        "entry_px": causal_entry_px,
        "exit_time": final_exit_t,
        "exit_px": final_exit_px,
        "status": final_status,
        "exit_bucket": exit_bkt,
        "exit_reason": final_reason,
        "r_mult": round(primary_r, 3),
        "underlying_r": u_net_r,
        "peak_r": round(peak_r, 3),
        "mae_r": round(mae_r, 3),
        "move_pct": round(move_pct, 2),
        "opt_sim": opt_sim_lbl,
        "opt_entry_px": round(float(opt_sim_res["opt_entry_px"]), 2) if opt_sim_res else 0.0,
        "opt_exit_px": round(float(opt_sim_res["opt_exit_px"]), 2) if opt_sim_res else 0.0,
        "opt_ret_pct": round(float(opt_sim_res["opt_ret_pct"]), 2) if opt_sim_res else 0.0,
        "opt_net_r": round(float(opt_sim_res["opt_net_r"]), 3) if opt_sim_res else 0.0,
        "opt_pnl_inr": round(float(opt_sim_res["opt_pnl_inr"]), 0) if opt_sim_res else 0.0,
        "vpp_sh_per_paise": round(float((scan_row.get("vpp_ctx") or {}).get("vpp_sh_per_paise") or 0.0), 1),
        "rel_vpp": round(float((scan_row.get("vpp_ctx") or {}).get("rel_vpp") or 1.0), 2),
        "rupees_for_15x": round(float((scan_row.get("vpp_ctx") or {}).get("rupees_for_15x") or 0.0), 2),
        "atr_mult_for_15x": round(float((scan_row.get("vpp_ctx") or {}).get("atr_mult_for_15x") or 0.0), 2),
        "atr_used_pct": round(float((scan_row.get("vpp_ctx") or {}).get("atr_used_pct") or 0.0), 1),
        "vpp_tag": str((scan_row.get("vpp_ctx") or {}).get("vpp_tag") or "VPP_NORMAL"),
    }


def run_backtest(args):
    if not s7.get_upstox_token():
        print(f"[!] Missing {s7.ENV_UPSTOX_TOKEN} / {s7.ENV_FALLBACK_TOKEN} environment variable.")
        return 1

    now_d = datetime.now(s7.IST).date()
    end_dt = _parse_date(args.end_date) if args.end_date else now_d
    start_dt = _parse_date(args.start_date) if args.start_date else (end_dt - timedelta(days=max(1, args.days)))
    eff_scan_str, eff_audit_str = _resolve_scan_and_audit_times(args.scan_time, args.mode)
    args.scan_time = eff_scan_str
    default_scan_m = 600 if args.mode == "INDEX_OPTIONS" else (9 * 60 + 35)
    scan_min = _parse_hhmm_min(args.scan_time, default_scan_m)
    eod_min = _parse_hhmm_min(args.eod_time, 930)
    if eod_min < scan_min:
        eod_min = scan_min

    min_p_score = int(args.min_pillar_score)
    top_k = max(1, int(args.top_n))
    uoa_lookback = max(5, int(args.uoa_lookback))
    use_uoa = bool(args.uoa_filter) and (args.mode == "STOCK_FNO")
    eff_min_rvol = (
        float(args.min_rvol)
        if args.min_rvol is not None
        else (s7.DEFAULT_SIP_MIN_RVOL if use_uoa else s7.DEFAULT_MIN_RVOL)
    )
    eff_max_gap_atr = (
        s7.DEFAULT_BREAKAWAY_MAX_GAP_ATR
        if (args.mode == "STOCK_FNO" and args.strategy != "classic")
        else s7.DEFAULT_MAX_GAP_ATR
    )
    profs = s7.CLASSIC_SL_PROFILES if args.strategy == "classic" else s7.SL_PROFILES
    ex_style = args.exit_style or profs[args.mode]["default_exit"]
    audit_start_min = _parse_hhmm_min(eff_audit_str, s7.SESSION_OPEN_MIN + (30 if args.mode == "INDEX_OPTIONS" else 20))
    expiry_choice = str(args.expiry or s7.DEFAULT_EXPIRY_CHOICE).strip()
    strike_steps = max(1, min(s7.DEFAULT_INDEX_STRIKE_WINDOW, int(args.strike_steps)))

    t0 = time.time()
    univ = s7.load_nse_universe(ref_date=end_dt)
    targets = list(univ["indices"] if args.mode == "INDEX_OPTIONS" else univ["stocks"])
    if args.track:
        raw_tokens = [x.strip().upper() for x in re.split(r"[,;\s]+", str(args.track)) if x.strip()]
        want = {x for x in raw_tokens if x not in ("NONE", "ALL", "*", "-", "NULL")}
        if want:
            filtered = [
                t for t in targets
                if str(t.get("symbol") or "").upper() in want
                or any(w in str(t.get("symbol") or "").upper() for w in want)
            ]
            if filtered:
                targets = filtered
                print(
                    f"[System 7 Backtest] --track matched {len(targets)} {args.mode} symbol(s): "
                    f"{', '.join(str(t.get('symbol')) for t in targets[:10])}",
                    flush=True,
                )
            else:
                print(
                    f"[System 7 Backtest] [info] --track matched 0 instruments in {args.mode} universe "
                    f"-> scanning full {args.mode} universe ({len(targets)} symbols).",
                    flush=True,
                )
    if args.max_stocks > 0:
        targets = targets[:args.max_stocks]

    fetch_from = start_dt - timedelta(days=max(24, int(uoa_lookback * 2.0)))
    inc_intra = (end_dt >= now_d)
    print(
        f"[System 7 v3 Backtest | {args.mode} | {args.strategy.upper()}] "
        f"Loading 1m + Daily history for {len(targets)} symbols + NIFTY 50 ({start_dt} .. {end_dt})...",
        flush=True,
    )

    # 1. Fetch NIFTY 50 benchmark once for the entire range
    nifty_b1m = []
    nifty_daily_ctx = None
    try:
        nifty_b1m = s7.fetch_upstox_candles(
            s7.FNO_INDEX_NAMES["NIFTY"], "1minute", fetch_from, end_dt, include_intraday=inc_intra
        ) or []
        ndaily = s7.fetch_upstox_candles(
            s7.FNO_INDEX_NAMES["NIFTY"], "day", fetch_from - timedelta(days=45), end_dt, include_intraday=False
        ) or []
        nifty_daily_ctx = s7.compute_daily_atr_by_session(ndaily) if ndaily else None
    except Exception:
        nifty_b1m = []

    # 2. Fetch all target underlying bundles once in parallel
    bundles = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(args.workers, max(1, len(targets)))) as ex:
        futs = [ex.submit(s7._fetch_symbol_bundle, t, fetch_from, end_dt, inc_intra, None) for t in targets]
        for f in concurrent.futures.as_completed(futs):
            try:
                res = f.result()
                if res:
                    bundles[res[0]] = res
            except Exception:
                continue

    if not bundles:
        print("[!] No historical candle bundles fetched. Check UPSTOX_ACCESS_TOKEN or date range.")
        return 1

    # For INDEX_OPTIONS market regime breadth, preload a lightweight breadth basket once
    breadth_bundles = {}
    if args.mode == "INDEX_OPTIONS" and univ.get("stocks"):
        b_sample = list(univ["stocks"][:24])
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(args.workers, 12)) as ex_b:
            futs_b = [ex_b.submit(s7._fetch_symbol_bundle, t, fetch_from, end_dt, inc_intra, None) for t in b_sample]
            for fb in concurrent.futures.as_completed(futs_b):
                try:
                    bres = fb.result()
                    if bres:
                        breadth_bundles[bres[0]] = bres
                except Exception:
                    continue

    f_str, t_str = start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d")
    all_sessions = sorted({
        b["sess"] for (_, b1m, _, _) in bundles.values() for b in b1m
        if f_str <= b["sess"] <= t_str
    })
    if not all_sessions:
        print(f"[!] No trading sessions found between {f_str} and {t_str}.")
        return 1

    print(
        f"[System 7 v3 Backtest] Loaded {len(bundles)} symbols across {len(all_sessions)} trading sessions "
        f"in {time.time() - t0:.1f}s. Running causal {args.scan_time} -> {args.eod_time} replay...",
        flush=True,
    )

    # Shared option 1m bar cache across sessions (fetches each unique option key at most ONCE!)
    opt_bars_cache = {}

    def _ensure_opt_bars(opt_keys):
        missing = [ok for ok in opt_keys if ok and ok not in opt_bars_cache]
        if not missing:
            return

        def _fetch_one(ok):
            try:
                return ok, (
                    s7.fetch_upstox_candles(ok, "1minute", fetch_from, end_dt, include_intraday=inc_intra) or []
                )
            except Exception:
                return ok, []

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, max(1, len(missing)))) as ex_o:
            for ok, obars in ex_o.map(_fetch_one, missing):
                opt_bars_cache[ok] = obars

    all_trades = []
    all_vpp_vacuum_trades = []
    untriggered_total = 0
    day_regimes = {}

    for sess in all_sessions:
        # ------------------------------------------------------------------
        # PHASE 1: STRICTLY CAUSAL SCAN AT --scan-time (ZERO LOOK-AHEAD!)
        # ------------------------------------------------------------------
        nifty_ctx_scan = _slice_nifty_ctx_causal(nifty_b1m, nifty_daily_ctx, sess, scan_min)
        day_all_scan = []
        day_quals_scan = []
        causal_b1m_by_sym = {}

        for sym, (_, b1m, dctx, tmeta) in bundles.items():
            b_scan = _slice_bars_causal(b1m, sess, scan_min)
            if not any(b["sess"] == sess for b in b_scan):
                continue
            causal_b1m_by_sym[sym] = b_scan
            ev = s7.evaluate_symbol_session(
                sym, b_scan, sess, mode=args.mode, orb_min=args.orb_min,
                exit_style=ex_style, daily_ctx=dctx, target_meta=tmeta,
                capital=args.capital, risk_pct_cap=args.risk_pct,
                min_rvol=eff_min_rvol, min_atr_pct=args.min_atr_pct,
                audit_action="report", audit_start_min=audit_start_min,
                live_audit=False, nifty_ctx=nifty_ctx_scan,
                max_reentries=args.max_reentries, rvol_mode=args.rvol_mode,
                strategy=args.strategy, time_stop_min=args.time_stop_min,
                allow_trap_reversal=args.allow_trap_reversal,
                min_pillar_score=min_p_score, friction_pct=args.friction_pct,
                expiry_choice=expiry_choice, max_gap_atr=eff_max_gap_atr,
            )
            if ev:
                if args.mode == "INDEX_OPTIONS":
                    c_spot = _get_causal_spot_px(tmeta, sess, scan_min, fallback_px=float(ev.get("ltp") or 0.0))
                    if c_spot > 0.0:
                        ev["spot_ref_px"] = c_spot
                elif tmeta.get("spot_ref_px"):
                    ev["spot_ref_px"] = float(tmeta["spot_ref_px"])
                day_all_scan.append(ev)
                if ev.get("qualified"):
                    day_quals_scan.append(ev)

        # Causal Market Regime at scan_time
        regime_source = day_all_scan
        if args.mode == "INDEX_OPTIONS" and breadth_bundles:
            bw_rows = []
            for bsym, (_, bb1m, bdctx, btmeta) in breadth_bundles.items():
                bb_scan = _slice_bars_causal(bb1m, sess, scan_min)
                if not any(b["sess"] == sess for b in bb_scan):
                    continue
                bev = s7.evaluate_symbol_session(
                    bsym, bb_scan, sess, mode="STOCK_FNO", orb_min=args.orb_min,
                    daily_ctx=bdctx, target_meta=btmeta, min_rvol=0.5, min_atr_pct=0.5,
                    live_audit=False, nifty_ctx=nifty_ctx_scan, strategy=args.strategy,
                    min_pillar_score=min_p_score, friction_pct=args.friction_pct,
                )
                if bev:
                    bw_rows.append(bev)
            if len(bw_rows) >= 4:
                regime_source = bw_rows

        regime_ctx = s7.compute_market_regime(regime_source, nifty_ctx_scan, sess)
        day_regimes[sess] = str(regime_ctx.get("regime_bias") or "")

        # Re-score Stage-1 qualified symbols in-memory with causal regime_ctx
        if args.strategy != "classic" and day_quals_scan:
            rescored = []
            for qrow in day_quals_scan:
                sym = qrow["symbol"]
                _, _, dctx, tmeta = bundles[sym]
                b_scan = causal_b1m_by_sym.get(sym) or []
                ev_r = s7.evaluate_symbol_session(
                    sym, b_scan, sess, mode=args.mode, orb_min=args.orb_min,
                    exit_style=ex_style, daily_ctx=dctx, target_meta=tmeta,
                    capital=args.capital, risk_pct_cap=args.risk_pct,
                    min_rvol=eff_min_rvol, min_atr_pct=args.min_atr_pct,
                    audit_action="report", audit_start_min=audit_start_min,
                    live_audit=False, nifty_ctx=nifty_ctx_scan, regime_ctx=regime_ctx,
                    max_reentries=args.max_reentries, rvol_mode=args.rvol_mode,
                    strategy=args.strategy, time_stop_min=args.time_stop_min,
                    allow_trap_reversal=args.allow_trap_reversal,
                    min_pillar_score=min_p_score, friction_pct=args.friction_pct,
                    expiry_choice=expiry_choice, max_gap_atr=eff_max_gap_atr,
                )
                out_q = ev_r or qrow
                if args.mode == "INDEX_OPTIONS":
                    c_spot = _get_causal_spot_px(tmeta, sess, scan_min, fallback_px=float(out_q.get("ltp") or 0.0))
                    if c_spot > 0.0:
                        out_q["spot_ref_px"] = c_spot
                elif tmeta.get("spot_ref_px"):
                    out_q["spot_ref_px"] = float(tmeta["spot_ref_px"])
                rescored.append(out_q)
            day_quals_scan = rescored

        # Compute strictly causal VPP (Volume-Per-Paise) & Paise-to-1.5x-RVOL metrics for STOCK_FNO / CASH_EQUITY
        vpp_by_sym = {}
        if args.mode in ("STOCK_FNO", "CASH_EQUITY"):
            ev_atr_by_sym = {str(r.get("symbol") or ""): float(r.get("daily_atr14") or 0.0) for r in day_all_scan}
            for sym, b_scan in causal_b1m_by_sym.items():
                _, _, dctx_s, _ = bundles[sym]
                atr_d = ev_atr_by_sym.get(sym, 0.0)
                if atr_d <= 0.0 and isinstance(dctx_s, dict):
                    atr_d = float((dctx_s.get(sess) or {}).get("atr14") or 0.0)
                vpp_by_sym[sym] = compute_vpp_metrics(
                    b_scan, sess, scan_min, daily_atr14=atr_d, min_rvol=eff_min_rvol,
                )
            for qrow in day_quals_scan:
                sym = str(qrow.get("symbol") or "")
                if sym in vpp_by_sym:
                    qrow["vpp_ctx"] = vpp_by_sym[sym]

        day_trades = []
        day_untrig = 0

        # ------------------------------------------------------------------
        # BRANCH A: STOCK_FNO & CASH_EQUITY
        # ------------------------------------------------------------------
        if args.mode in ("STOCK_FNO", "CASH_EQUITY"):
            def _run_stock_stage2_and_eod(cand_rows, rvol_floor_by_sym=None):
                if not cand_rows:
                    return [], 0
                if args.strategy != "classic":
                    pre_cap = max(s7.DEFAULT_UOA_PRE_POOL, top_k * 4) if use_uoa else max(top_k * 3, 20)
                    sel_rows, _ = s7.select_stage2_playable_pool(
                        cand_rows, max_pool=pre_cap, enforce_playability=True,
                    )
                else:
                    sel_rows = s7.select_top_stocks_in_play(
                        cand_rows, top_n=max(top_k * 3, 15), rvol_mode=args.rvol_mode,
                        strategy=args.strategy, regime_ctx=regime_ctx, min_pillar_score=min_p_score,
                    )

                if use_uoa and sel_rows:
                    needed_keys = []
                    row_band_map = {}
                    for row in sel_rows:
                        sym = row["symbol"]
                        si = row.get("strike_info") or {}
                        _, _, _, tmeta = bundles[sym]
                        otype = str(si.get("opt_type") or ("CE" if row.get("side") == "LONG" else "PE"))
                        band = s7.select_active_option_band(
                            tmeta, float(row.get("ltp") or 0.0), otype,
                            expiry_str=str(si.get("expiry") or ""), expiry_choice=expiry_choice,
                            ref_sess=sess, band_steps=s7.DEFAULT_UOA_BAND_STEPS,
                        )
                        if not band and si.get("opt_key"):
                            band = [(float(si.get("strike") or 0.0), str(si["opt_key"]))]
                        row_band_map[sym] = band
                        for _, ok in band:
                            needed_keys.append(ok)
                        if si.get("opt_key"):
                            needed_keys.append(str(si["opt_key"]))
                    _ensure_opt_bars(needed_keys)

                    for row in sel_rows:
                        sym = row["symbol"]
                        si = row.get("strike_info") or {}
                        b_scan = causal_b1m_by_sym.get(sym) or []
                        band = row_band_map.get(sym) or []
                        if band:
                            bars_by_k = {
                                kv: _slice_bars_causal(opt_bars_cache.get(ok, []), sess, scan_min)
                                for kv, ok in band if opt_bars_cache.get(ok)
                            }
                            row["uoa_ctx"] = s7.compute_intraday_uoa_metrics(
                                bars_by_k, b_scan, sess,
                                spot_px=float(row.get("ltp") or 0.0),
                                strike=float(si.get("strike") or 0.0),
                                dte=int(si.get("dte") or 15),
                                opt_type=str(si.get("opt_type") or ("CE" if row.get("side") == "LONG" else "PE")),
                                cutoff_min=scan_min, lookback_days=uoa_lookback,
                            )
                        ok_sel = str(si.get("opt_key") or "")
                        if ok_sel and opt_bars_cache.get(ok_sel):
                            ob_scan = _slice_bars_causal(opt_bars_cache[ok_sel], sess, scan_min)
                            day_ob_scan = [b for b in ob_scan if b["sess"] == sess and float(b.get("c") or 0.0) > 0.0]
                            if day_ob_scan:
                                real_ltp = float(day_ob_scan[-1]["c"])
                                otype = str(si.get("opt_type") or ("CE" if row.get("side") == "LONG" else "PE"))
                                ie_r = s7.compute_intrinsic_extrinsic_metrics(
                                    spot_px=float(row.get("ltp") or 0.0), strike_px=float(si.get("strike") or 0.0),
                                    opt_type=otype, opt_ltp=real_ltp, daily_atr14=float(row.get("daily_atr14") or 0.0),
                                    bsm_abs_delta=float(si.get("est_delta") or 0.64), dte_days=int(si.get("dte") or 15),
                                    entry_px=float(row.get("entry_px") or 0.0), sl_px=float(row.get("initial_sl") or row.get("spot_sl") or 0.0),
                                    t1_px=float(row.get("target_1") or 0.0), t2_px=float(row.get("target_2") or 0.0),
                                )
                                for k_ie in (
                                    "intrinsic_val", "extrinsic_val", "intrinsic_pct", "extrinsic_pct",
                                    "extrinsic_atr_burden", "breakeven_px", "opt_px_used", "high_extrinsic_burden",
                                    "intr_ladder_ready", "intr_at_entry", "intr_at_sl", "intr_at_t1", "intr_at_t2",
                                    "sl_stays_itm", "intr_t1_cover_pct", "intr_t2_cover_pct",
                                    "intr_t1_covers_px", "intr_t2_covers_px",
                                ):
                                    si[k_ie] = ie_r[k_ie]
                                si["intrinsic_theoretical"] = False
                                rv_s = s7.underlying_annualized_rv(float(row.get("daily_atr_pct") or 2.0))
                                t_s = max(float(si.get("dte") or 15), 0.5) / 365.0
                                iv_s = s7.bsm_implied_vol(
                                    real_ltp, float(row.get("ltp") or 0.0), float(si.get("strike") or 0.0),
                                    t_s, otype, r=s7.NSE_RISK_FREE_RATE,
                                )
                                day_ub_scan = [b for b in b_scan if b["sess"] == sess and float(b.get("c") or 0.0) > 0.0]
                                si["pure_alpha"] = s7.compute_pure_option_alpha(
                                    spot_now=float(row.get("ltp") or 0.0), strike_px=float(si.get("strike") or 0.0),
                                    opt_type=otype, dte_days=int(si.get("dte") or 15), opt_ltp_now=real_ltp,
                                    spot_open=float(row.get("open_px") or 0.0), iv_now=iv_s, rv_ann=rv_s,
                                    opt_bars_day=day_ob_scan, underlying_bars_day=day_ub_scan,
                                )
                                si["payoff_opt"] = s7.compute_bsm_stressed_payoff_optimizer(
                                    spot_px=float(row.get("ltp") or 0.0), strike_px=float(si.get("strike") or 0.0),
                                    opt_type=otype, entry_px=float(row.get("entry_px") or 0.0),
                                    sl_px=float(row.get("initial_sl") or row.get("spot_sl") or 0.0), t1_px=float(row.get("target_1") or 0.0),
                                    t2_px=float(row.get("target_2") or 0.0), opt_ltp=real_ltp,
                                    dte_days=int(si.get("dte") or 15), iv_ann=(iv_s if iv_s is not None else rv_s),
                                    rv_ann=rv_s, high_extrinsic_burden=ie_r["high_extrinsic_burden"],
                                    min_rr_t1=getattr(s7, "DEFAULT_BUY_ONLY_MIN_RR_STOCK", 0.85),
                                )
                                _pa_r = si.get("pure_alpha") or {}
                                _po_r = si.get("payoff_opt") or {}
                                _trap_r = bool(_pa_r.get("is_iv_crush_trap") and float(_pa_r.get("opt_alpha_pct") or 0.0) <= -4.0)
                                _s53_ok = bool(_po_r.get("intraday_positive_ok")) and (not _trap_r) if _po_r.get("ready") else (not _trap_r)
                                _sc_r = row.get("scorecard_10p") or row.get("scorecard_9p")
                                if isinstance(_sc_r, dict):
                                    for _p in (_sc_r.get("pillars") or []):
                                        if int(_p.get("id") or 0) == 5:
                                            for _sol in (_p.get("solutions") or []):
                                                if _sol.get("id") == "S5.3":
                                                    _sol["pass"] = _s53_ok
                                            _p["score"] = sum(1 for _s in (_p.get("solutions") or []) if _s.get("pass"))
                                            _p["good"] = (_p["score"] >= min_p_score)
                                            break
                                    _pls = _sc_r.get("pillars") or []
                                    _sc_r["pillars_good"] = sum(1 for _p in _pls if _p.get("good"))
                                    _sc_r["total_score"] = sum(int(_p.get("score") or 0) for _p in _pls)
                                    _sc_r["all_good"] = (_sc_r["pillars_good"] == len(_pls))
                                    row["pillars_good_10"] = _sc_r["pillars_good"]
                                    row["pillar_total_50"] = _sc_r["total_score"]
                                    row["all_10_pillars_good"] = _sc_r["all_good"]

                    sel_rows, _ = s7.apply_uoa_entry_filter(sel_rows, enforce_filter=True)

                if args.strategy != "classic" and sel_rows:
                    sel_rows = s7.apply_portfolio_pillar8_and_rank(
                        sel_rows, regime_ctx=regime_ctx, min_pillar_score=min_p_score,
                    )
                enforce_all10 = args.only_all_10 or (args.mode == "STOCK_FNO" and args.strategy != "classic" and not args.allow_sub_10)
                if enforce_all10:
                    sel_rows = [r for r in sel_rows if r.get("all_10_pillars_good", r.get("all_9_pillars_good"))]
                if args.mode == "STOCK_FNO" and args.only_intraday_pos:
                    sel_rows = [
                        r for r in sel_rows
                        if not ((r.get("strike_info") or {}).get("payoff_opt") or {}).get("ready")
                        or bool(((r.get("strike_info") or {}).get("payoff_opt") or {}).get("intraday_positive_ok"))
                    ]

                dual = s7.build_dual_top5_lists(sel_rows, top_k=top_k, min_pillar_score=min_p_score)
                picks = _select_picks_from_dual(dual, args.list_filter, top_k)
                l1_uids = {s7._row_uid(x) for x in dual["by_pillars"]}
                l2_uids = {s7._row_uid(x) for x in dual["by_score"]}
                both_uids = set(dual["both_keys"])

                out_trades = []
                untrig_cnt = 0
                nifty_ctx_eod = _slice_nifty_ctx_causal(nifty_b1m, nifty_daily_ctx, sess, eod_min)
                for pick in picks:
                    sym = pick["symbol"]
                    _, full_b1m, dctx, tmeta = bundles[sym]
                    b_eod = _slice_bars_causal(full_b1m, sess, eod_min)
                    eod_rvol_fl = (rvol_floor_by_sym or {}).get(sym, eff_min_rvol)
                    eod_ev = s7.evaluate_symbol_session(
                        sym, b_eod, sess, mode=args.mode, orb_min=args.orb_min,
                        exit_style=ex_style, daily_ctx=dctx, target_meta=tmeta,
                        capital=args.capital, risk_pct_cap=args.risk_pct,
                        min_rvol=eod_rvol_fl, min_atr_pct=args.min_atr_pct,
                        audit_action="report", audit_start_min=audit_start_min,
                        live_audit=False, nifty_ctx=nifty_ctx_eod, regime_ctx=regime_ctx,
                        max_reentries=args.max_reentries, rvol_mode=args.rvol_mode,
                        strategy=args.strategy, time_stop_min=args.time_stop_min,
                        allow_trap_reversal=args.allow_trap_reversal,
                        min_pillar_score=min_p_score, friction_pct=args.friction_pct,
                        expiry_choice=expiry_choice, max_gap_atr=eff_max_gap_atr,
                    )
                    if not eod_ev:
                        untrig_cnt += 1
                        continue

                    opt_sim_res = None
                    si_p = pick.get("strike_info") or {}
                    po_p = si_p.get("payoff_opt") if isinstance(si_p.get("payoff_opt"), dict) else {}
                    ok_p = str(si_p.get("opt_key") or "")
                    ent_t_str = str(eod_ev.get("entry_time") or "").strip()
                    ent_m = _parse_hhmm_min(ent_t_str, -1) if ent_t_str else -1
                    ext_m = _parse_hhmm_min(str(eod_ev.get("exit_time") or ""), -1) if eod_ev.get("exit_time") else -1
                    if ext_m > 0 and ext_m <= scan_min:
                        untrig_cnt += 1
                        continue
                    exec_ent_m = max(ent_m, scan_min) if ent_m >= 0 else -1
                    if args.mode == "STOCK_FNO" and ok_p and opt_bars_cache.get(ok_p) and exec_ent_m >= 0:
                        day_ob_eod = [b for b in opt_bars_cache[ok_p] if b["sess"] == sess and int(b["min"]) <= eod_min]
                        opt_sim_res = simulate_buy_only_option_trade(
                            day_ob_eod,
                            entry_min=exec_ent_m,
                            opt_entry_px=float(po_p.get("p_entry_bsm") or si_p.get("opt_px_used") or 0.0),
                            opt_sl_px=float(po_p.get("p_sl_bsm") or 0.0),
                            opt_t1_px=float(po_p.get("p_t1_bsm") or 0.0),
                            opt_t2_px=float(po_p.get("p_t2_bsm") or 0.0),
                            eod_min=eod_min,
                            exit_min_override=ext_m,
                            underlying_exit_status=str(eod_ev.get("status") or ""),
                            underlying_anchored_sl=True,
                            lot_size=int(si_p.get("lot_size") or 0),
                            lots=_extract_lots_from_qty_label(pick.get("qty_label") or ""),
                        )

                    uid = s7._row_uid(pick)
                    tr = _build_trade_record(
                        sess, pick, eod_ev, args=args, regime_bias=day_regimes[sess],
                        in_both=(uid in both_uids), in_l1=(uid in l1_uids), in_l2=(uid in l2_uids),
                        opt_sim_res=opt_sim_res, scan_min=scan_min,
                        u_scan_ltp=float(pick.get("ltp") or 0.0),
                    )
                    if tr is None:
                        untrig_cnt += 1
                        continue
                    if (not args.include_open_eod) and tr["status"] in ("ACTIVE", "IN_TREND"):
                        continue
                    out_trades.append(tr)
                return out_trades, untrig_cnt

            day_trades, day_untrig = _run_stock_stage2_and_eod(day_quals_scan)

            # Optional Head-to-Head VPP Vacuum A/B Arm (strictly causal thin-book stealth discovery)
            if args.vpp_test:
                base_qual_syms = {str(r.get("symbol") or "") for r in day_quals_scan}
                vac_cands = []
                vac_floor_map = {}
                for sym, vctx in vpp_by_sym.items():
                    if sym in base_qual_syms or not vctx.get("is_vacuum_candidate"):
                        continue
                    _, _, dctx, tmeta = bundles[sym]
                    b_scan = causal_b1m_by_sym.get(sym) or []
                    dyn_fl = float(vctx.get("dynamic_rvol_floor") or 0.85)
                    ev_v = s7.evaluate_symbol_session(
                        sym, b_scan, sess, mode=args.mode, orb_min=args.orb_min,
                        exit_style=ex_style, daily_ctx=dctx, target_meta=tmeta,
                        capital=args.capital, risk_pct_cap=args.risk_pct,
                        min_rvol=dyn_fl, min_atr_pct=args.min_atr_pct,
                        audit_action="report", audit_start_min=audit_start_min,
                        live_audit=False, nifty_ctx=nifty_ctx_scan, regime_ctx=regime_ctx,
                        max_reentries=args.max_reentries, rvol_mode=args.rvol_mode,
                        strategy=args.strategy, time_stop_min=args.time_stop_min,
                        allow_trap_reversal=args.allow_trap_reversal,
                        min_pillar_score=min_p_score, friction_pct=args.friction_pct,
                        expiry_choice=expiry_choice, max_gap_atr=eff_max_gap_atr,
                    )
                    if ev_v and ev_v.get("qualified"):
                        if tmeta.get("spot_ref_px"):
                            ev_v["spot_ref_px"] = float(tmeta["spot_ref_px"])
                        ev_v["vpp_ctx"] = vctx
                        vac_cands.append(ev_v)
                        vac_floor_map[sym] = dyn_fl
                if vac_cands:
                    vac_trades, _ = _run_stock_stage2_and_eod(vac_cands, rvol_floor_by_sym=vac_floor_map)
                    base_traded_syms = {t["symbol"] for t in day_trades}
                    for vt in vac_trades:
                        if vt["symbol"] not in base_traded_syms:
                            all_vpp_vacuum_trades.append(vt)

        # ------------------------------------------------------------------
        # BRANCH B: INDEX_OPTIONS (±5 Directional Strikes + Real Option Replay)
        # ------------------------------------------------------------------
        else:
            idx_cands = day_quals_scan if day_quals_scan else [r for r in day_all_scan if float(r.get("ltp") or 0.0) > 0.0]
            target_by_sym = {t["symbol"]: t for t in targets}
            idx_eval_by_sym = {str(ir.get("symbol") or ""): ir for ir in idx_cands}

            strike_targets = []
            for ir in idx_cands:
                isym = str(ir.get("symbol") or "")
                tmeta = target_by_sym.get(isym)
                spot_v = float(ir.get("spot_ref_px") or ir.get("ltp") or 0.0)
                if not tmeta or spot_v <= 0.0:
                    continue
                ok_s1, _ = s7.elder_triple_screen_allows_underlying(ir, regime_ctx=regime_ctx, min_underlying_pillars=7)
                if not ok_s1:
                    continue
                s_targs, _ = s7.build_index_option_strike_targets(
                    tmeta, spot_px=spot_v, expiry_choice=expiry_choice,
                    max_steps=strike_steps, ref_sess=sess,
                    underlying_atr_pct=float(ir.get("daily_atr_pct") or 0.0),
                    allowed_side=str(ir.get("side") or ""),
                )
                strike_targets.extend(s_targs)

            _ensure_opt_bars([st.get("instrument_key") for st in strike_targets if st.get("instrument_key")])

            strike_rows = []
            for st_meta in strike_targets:
                ok = str(st_meta.get("instrument_key") or "")
                sb_full = opt_bars_cache.get(ok) or []
                sb_scan = _slice_bars_causal(sb_full, sess, scan_min)
                if not any(b["sess"] == sess for b in sb_scan):
                    continue
                usym = str(st_meta.get("underlying_symbol") or "")
                uev = idx_eval_by_sym.get(usym)
                sev = s7.evaluate_index_option_strike(
                    uev, st_meta, sb_scan, sess,
                    regime_ctx=regime_ctx, capital=args.capital,
                    risk_pct_cap=args.risk_pct, min_pillar_score=min_p_score,
                )
                if sev and sev.get("qualified"):
                    strike_rows.append(sev)

            if strike_rows and args.strategy != "classic":
                strike_rows = s7.apply_portfolio_pillar8_and_rank(
                    strike_rows, regime_ctx=regime_ctx, min_pillar_score=min_p_score,
                )
            if args.only_all_10:
                strike_rows = [r for r in strike_rows if r.get("all_10_pillars_good", r.get("all_9_pillars_good"))]
            if args.only_intraday_pos:
                strike_rows = [
                    r for r in strike_rows
                    if bool(((r.get("strike_info") or {}).get("payoff_opt") or {}).get("intraday_positive_ok"))
                ]

            dual = s7.build_dual_top5_lists(strike_rows, top_k=top_k, min_pillar_score=min_p_score)
            picks = _select_picks_from_dual(dual, args.list_filter, top_k)
            if args.best_strike_only and picks:
                picks = _dedupe_best_index_strikes_scan(picks, top_k=top_k)

            l1_uids = {s7._row_uid(x) for x in dual["by_pillars"]}
            l2_uids = {s7._row_uid(x) for x in dual["by_score"]}
            both_uids = set(dual["both_keys"])

            # PHASE 2: Forward EOD Resolution on Real Option 1m Candles
            nifty_ctx_eod = _slice_nifty_ctx_causal(nifty_b1m, nifty_daily_ctx, sess, eod_min)
            u_eod_cache = {}
            for pick in picks:
                usym = str(pick.get("underlying_symbol") or "")
                if usym not in u_eod_cache and usym in bundles:
                    _, u_full, u_dctx, u_tmeta = bundles[usym]
                    u_b_eod = _slice_bars_causal(u_full, sess, eod_min)
                    u_eod_cache[usym] = s7.evaluate_symbol_session(
                        usym, u_b_eod, sess, mode="INDEX_OPTIONS", orb_min=args.orb_min,
                        exit_style=ex_style, daily_ctx=u_dctx, target_meta=u_tmeta,
                        capital=args.capital, risk_pct_cap=args.risk_pct,
                        min_rvol=eff_min_rvol, min_atr_pct=args.min_atr_pct,
                        audit_action="report", audit_start_min=audit_start_min,
                        live_audit=False, nifty_ctx=nifty_ctx_eod, regime_ctx=regime_ctx,
                        max_reentries=args.max_reentries, rvol_mode=args.rvol_mode,
                        strategy=args.strategy, time_stop_min=args.time_stop_min,
                        allow_trap_reversal=args.allow_trap_reversal,
                        min_pillar_score=min_p_score, friction_pct=args.friction_pct,
                        expiry_choice=expiry_choice,
                    )
                u_eod = u_eod_cache.get(usym)
                u_st = str((u_eod or {}).get("status") or "PENDING").upper()
                u_et = str((u_eod or {}).get("entry_time") or "").strip()
                if not u_eod or u_st in ("PENDING", "EXPIRED") or not u_et:
                    day_untrig += 1
                    continue

                si_p = pick.get("strike_info") or {}
                po_idx = si_p.get("payoff_opt") if isinstance(si_p.get("payoff_opt"), dict) else {}
                ok_p = str(si_p.get("opt_key") or "")
                day_ob_eod = [b for b in (opt_bars_cache.get(ok_p) or []) if b["sess"] == sess and int(b["min"]) <= eod_min]
                ent_m = _parse_hhmm_min(u_et, -1)
                ext_m = _parse_hhmm_min(str(u_eod.get("exit_time") or ""), -1) if u_eod.get("exit_time") else -1
                if ext_m > 0 and ext_m <= scan_min:
                    day_untrig += 1
                    continue
                exec_ent_m = max(ent_m, scan_min) if ent_m >= 0 else -1
                opt_sim_res = simulate_buy_only_option_trade(
                    day_ob_eod,
                    entry_min=exec_ent_m,
                    opt_entry_px=float(po_idx.get("p_entry_bsm") or pick.get("entry_px") or 0.0),
                    opt_sl_px=float(po_idx.get("p_sl_bsm") or pick.get("initial_sl") or pick.get("spot_sl") or 0.0),
                    opt_t1_px=float(po_idx.get("p_t1_bsm") or pick.get("target_1") or 0.0),
                    opt_t2_px=float(po_idx.get("p_t2_bsm") or pick.get("target_2") or 0.0),
                    eod_min=eod_min,
                    exit_min_override=ext_m,
                    underlying_exit_status=u_st,
                    underlying_anchored_sl=True,
                    lot_size=int(si_p.get("lot_size") or 0),
                    lots=_extract_lots_from_qty_label(pick.get("qty_label") or ""),
                )
                uid = s7._row_uid(pick)
                u_scan_ev = idx_eval_by_sym.get(usym) or {}
                tr = _build_trade_record(
                    sess, pick, u_eod, args=args, regime_bias=day_regimes[sess],
                    in_both=(uid in both_uids), in_l1=(uid in l1_uids), in_l2=(uid in l2_uids),
                    opt_sim_res=opt_sim_res, scan_min=scan_min,
                    u_scan_ltp=float(u_scan_ev.get("ltp") or 0.0),
                )
                if tr is None:
                    day_untrig += 1
                    continue
                if (not args.include_open_eod) and tr["status"] in ("ACTIVE", "IN_TREND"):
                    continue
                day_trades.append(tr)

        st_d = compute_stats(day_trades, win_r=args.win_r)
        opt_part = f" | Opt Avg: {st_d['opt_avg_ret_pct']:+.1f}%" if st_d["opt_count"] > 0 else ""
        print(
            f"  [{sess}] Regime: {day_regimes[sess]:<16} -> {st_d['count']} trades "
            f"(Untrig: {day_untrig}) | Win%: {st_d['win_rate']:5.1f}% | Net R: {st_d['net_r']:+6.2f}R{opt_part}",
            flush=True,
        )
        all_trades.extend(day_trades)
        untriggered_total += day_untrig

    print_backtest_report(all_trades, untriggered_total, args, start_dt, end_dt, all_sessions, day_regimes)
    if args.vpp_test and args.mode in ("STOCK_FNO", "CASH_EQUITY"):
        print_vpp_ab_report(all_trades, all_vpp_vacuum_trades, args)
    if args.csv_out and all_trades:
        save_trades_csv(all_trades, args.csv_out)
        if args.vpp_test and all_vpp_vacuum_trades:
            vpp_csv = re.sub(r"\.csv$", "_vpp_vacuum.csv", args.csv_out, flags=re.IGNORECASE)
            if vpp_csv == args.csv_out:
                vpp_csv = args.csv_out + "_vpp_vacuum.csv"
            save_trades_csv(all_vpp_vacuum_trades, vpp_csv)
    print(f"\nBacktest finished in {time.time() - t0:.2f}s.")
    return 0


def parse_args():
    p = argparse.ArgumentParser(
        description="Historical Causal Win-Rate Backtest Runner for System7_RVOL_ORB.py (System 7 v3 Buy-Only Engine)"
    )
    p.add_argument("--mode", choices=list(s7.VALID_MODES), default="STOCK_FNO", help="Trading mode (default: STOCK_FNO)")
    p.add_argument("--strategy", choices=list(s7.VALID_STRATEGIES), default=s7.DEFAULT_STRATEGY, help="Strategy engine (default: hybrid)")
    p.add_argument("--start-date", "--from", dest="start_date", type=str, default=None, help="Start date YYYY-MM-DD")
    p.add_argument("--end-date", "--to", dest="end_date", type=str, default=None, help="End date YYYY-MM-DD (default: today IST)")
    p.add_argument("--days", type=int, default=10, help="Lookback calendar days when --start-date is omitted (default: 10)")
    p.add_argument("--scan-time", type=str, default="auto",
                   help="Causal point-in-time decision snapshot HH:MM IST, or 'auto' (default: 09:35 STOCK_FNO/CASH_EQUITY, 10:00 INDEX_OPTIONS)")
    p.add_argument("--eod-time", type=str, default="15:30", help="Forward EOD resolution cutoff HH:MM IST (default: 15:30)")
    p.add_argument("--list-filter", choices=["list1", "list2", "both", "combined"], default="list1",
                   help="Which Dual Top-5 list to trade: list1 (Cascade, default), list2 (Score), both (★ BOTH LISTS), or combined")
    p.add_argument("--top-n", type=int, default=s7.DEFAULT_TOP_LIST_N, help="Max picks per day from chosen list (default: 5)")
    p.add_argument("--win-r", type=float, default=0.10, help="Minimum Net R-multiple to count as a win (default: 0.10)")
    p.add_argument("--closed-only", dest="include_open_eod", action="store_false", default=True, help="Exclude trades still open at EOD")
    p.add_argument("--only-all-10", action="store_true", default=False, help="Strictly backtest 10/10 pillar picks only (default ON for STOCK_FNO)")
    p.add_argument("--allow-sub-10", dest="allow_sub_10", action="store_true", default=False,
                   help="Allow <=9/10 pillar stocks in STOCK_FNO backtest (default: OFF — STOCK_FNO enforces 10/10 ELITE)")
    p.add_argument("--only-intraday-pos", dest="only_intraday_pos", action="store_true", default=True,
                   help="Strictly trade Buy-Only strikes passing Intraday +ve BSM payoff gate (default: ON)")
    p.add_argument("--allow-neg-opt", dest="only_intraday_pos", action="store_false",
                   help="Include Buy-Only strikes that fail the Intraday +ve BSM gate (for comparison)")
    p.add_argument("--uoa-filter", dest="uoa_filter", action="store_true", default=True,
                   help="Enable Stage-2 14d UOA option-chain filter & real 1m option replay in STOCK_FNO (default: ON)")
    p.add_argument("--no-uoa-filter", dest="uoa_filter", action="store_false",
                   help="Disable Stage-2 UOA option fetches (faster underlying-only backtest)")
    p.add_argument("--uoa-lookback", type=int, default=s7.DEFAULT_UOA_LOOKBACK_DAYS, help="UOA lookback trading sessions (default: 14)")
    p.add_argument("--expiry", type=str, default=s7.DEFAULT_EXPIRY_CHOICE,
                   help="Expiry choice: current (default), next, next2, monthly, or YYYY-MM-DD")
    p.add_argument("--strike-steps", type=int, default=s7.DEFAULT_INDEX_STRIKE_WINDOW,
                   help="Index option ±strike window (max 5; default: 5)")
    p.add_argument("--best-strike-only", dest="best_strike_only", action="store_true", default=True,
                   help="Keep only #1 Buy-Only strike per index & direction (default: True)")
    p.add_argument("--all-strikes", dest="best_strike_only", action="store_false",
                   help="Evaluate all Top-N index option strikes separately")
    p.add_argument("--track", type=str, default="", help="Optional comma-separated symbol filter (e.g. SENSEX,BANKNIFTY or NYKAA,BPCL)")
    p.add_argument("--orb-min", type=int, default=s7.DEFAULT_ORB_MIN, choices=[5, 15], help="ORB minutes: 15 (default) or 5")
    p.add_argument("--exit-style", type=str, default="", choices=["", "options", "eod"], help="Exit style override")
    p.add_argument("--min-pillar-score", type=int, default=s7.DEFAULT_MIN_PILLAR_SCORE, choices=[3, 4, 5], help="Min score /5 per pillar (default: 4)")
    p.add_argument("--min-rvol", type=float, default=None, help="Override minimum RVOL threshold")
    p.add_argument("--rvol-mode", type=str, default=s7.DEFAULT_RVOL_MODE, choices=list(s7.VALID_RVOL_MODES), help="RVOL mode (default: both)")
    p.add_argument("--min-atr-pct", type=float, default=s7.DEFAULT_MIN_ATR_PCT, help="Minimum Daily ATR %% (default: 1.2)")
    p.add_argument("--max-reentries", type=int, default=s7.DEFAULT_MAX_REENTRIES, choices=[0, 1], help="Max causal re-entries (default: 1)")
    p.add_argument("--time-stop-min", type=int, default=s7.DEFAULT_TIME_STOP_MIN, help="Options time-stop minutes (default: 45)")
    p.add_argument("--no-trap-reversal", dest="allow_trap_reversal", action="store_false", default=True, help="Disable trap reversal flips")
    p.add_argument("--friction-pct", type=float, default=s7.DEFAULT_FRICTION_PCT, help="Round-trip NSE friction %% (default: 0.12)")
    p.add_argument("--capital", type=float, default=s7.DEFAULT_CAPITAL, help="Trading capital in INR (default: 500000)")
    p.add_argument("--risk-pct", type=float, default=s7.DEFAULT_RISK_PCT, help="Account risk %% per trade (default: 1.0)")
    p.add_argument("--max-stocks", type=int, default=0, help="Limit scanned universe size (0 = ALL)")
    p.add_argument("--workers", type=int, default=s7.DEFAULT_WORKERS, help="Parallel fetch workers (default: 12)")
    p.add_argument("--vpp-test", dest="vpp_test", action="store_true", default=False,
                   help="Run head-to-head A/B benchmark for VPP (Volume-Per-Paise) Vacuum Discovery & Climax Wall Rejection")
    p.add_argument("--no-vpp-test", dest="vpp_test", action="store_false",
                   help="Disable VPP head-to-head A/B benchmark")
    p.add_argument("--csv-out", type=str, default="backtest_system7_trades.csv", help="CSV output path for trade-by-trade log")
    return p.parse_args()


if __name__ == "__main__":
    sys.exit(run_backtest(parse_args()))
