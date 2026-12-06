"""NIFTY SENSEX PRO - Algo Strategy V2 (paper-only).

Separate module: preserves backend/algo_strategy.py.
Routes:
  GET /api/algo/v2/health
  GET /api/algo/v2/signal?symbol=NIFTY
  GET /api/algo/v2/backtest?symbol=NIFTY&lookback_days=90
  GET /api/algo/v2/optimize?symbol=NIFTY&lookback_days=90

Backtest results are underlying-index points, not option-premium P&L.
No broker orders are placed.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, time as dt_time
from math import isfinite
from statistics import mean
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query

from market_data import get_historical_candles, get_index_futures_candles

router = APIRouter()
IST = ZoneInfo("Asia/Kolkata")
SESSION_START = dt_time(9, 15)
SESSION_END = dt_time(15, 30)
PAPER_ONLY = True
AUTO_ORDER = False

# These are deliberately different starting presets, not claimed optimised results.
SYMBOL_CONFIG = {
    "NIFTY": {
        "adx_min": 21.0, "volume_ratio_min": 1.10,
        "supertrend_period": 10, "supertrend_multiplier": 3.0,
        "ema_period": 20, "atr_period": 14,
        "sl_atr": 1.50, "target_atr": 2.60,
        "max_hold_bars": 26, "pullback_atr": 0.35,
    },
    "SENSEX": {
        "adx_min": 20.0, "volume_ratio_min": 1.05,
        "supertrend_period": 10, "supertrend_multiplier": 3.2,
        "ema_period": 20, "atr_period": 14,
        "sl_atr": 1.60, "target_atr": 2.80,
        "max_hold_bars": 26, "pullback_atr": 0.40,
    },
}

# Small, bounded search space. Selection uses training data only; test data is untouched.
OPTIMIZE_GRID = [
    {"adx_min": 18.0, "volume_ratio_min": 1.00, "sl_atr": 1.5, "target_atr": 2.5},
    {"adx_min": 20.0, "volume_ratio_min": 1.05, "sl_atr": 1.5, "target_atr": 2.8},
    {"adx_min": 22.0, "volume_ratio_min": 1.10, "sl_atr": 1.6, "target_atr": 2.8},
    {"adx_min": 24.0, "volume_ratio_min": 1.15, "sl_atr": 1.7, "target_atr": 3.0},
    {"adx_min": 20.0, "volume_ratio_min": 1.20, "sl_atr": 1.4, "target_atr": 2.4},
]


def _num(value, default=None):
    try:
        x = float(value)
        return x if isfinite(x) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_time(value):
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _clean_candles(raw):
    if isinstance(raw, dict):
        raw = raw.get("candles", [])
    out = []
    for c in raw or []:
        if not isinstance(c, dict):
            continue
        t = _parse_time(c.get("time") or c.get("timestamp") or c.get("datetime"))
        o, h, l, cl = (_num(c.get(k)) for k in ("open", "high", "low", "close"))
        v = _num(c.get("volume"), 0.0)
        if not t or None in (o, h, l, cl) or h < max(o, cl, l) or l > min(o, cl, h):
            continue
        out.append({"time": t, "open": o, "high": h, "low": l, "close": cl, "volume": max(0.0, v)})
    out.sort(key=lambda x: x["time"])
    dedup = {}
    for c in out:
        dedup[c["time"]] = c
    return list(dedup.values())


def _is_valid_15m(c):
    t = c["time"]
    return (
        t.weekday() < 5 and SESSION_START <= t.time() < SESSION_END
        and t.minute in (0, 15, 30, 45)
        and c["time"] + timedelta(minutes=15) <= datetime.now(IST)
    )


def _aggregate(candles, kind):
    buckets = defaultdict(list)
    for c in candles:
        t = c["time"]
        if kind == "hour":
            elapsed = t.hour * 60 + t.minute - (9 * 60 + 15)
            if elapsed < 0:
                continue
            start_minute = 9 * 60 + 15 + (elapsed // 60) * 60
            key = (t.date(), start_minute)
            expected = 4
        else:
            key = t.date()
            expected = 25
        buckets[key].append(c)
    result = []
    for key in sorted(buckets):
        group = sorted(buckets[key], key=lambda x: x["time"])
        if len(group) != expected:
            continue
        # Require exact 15-minute sequence, avoiding partial/missing bars.
        if any(group[i]["time"] - group[i-1]["time"] != timedelta(minutes=15) for i in range(1, len(group))):
            continue
        result.append({
            "time": group[0]["time"], "end": group[-1]["time"] + timedelta(minutes=15),
            "open": group[0]["open"], "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group), "close": group[-1]["close"],
            "volume": sum(x["volume"] for x in group),
        })
    return result


def _ema(values, period):
    out = [None] * len(values)
    if not values:
        return out
    alpha = 2.0 / (period + 1.0)
    value = values[0]
    out[0] = value
    for i in range(1, len(values)):
        value = alpha * values[i] + (1 - alpha) * value
        out[i] = value
    return out


def _atr(candles, period):
    tr = []
    for i, c in enumerate(candles):
        if i == 0:
            tr.append(c["high"] - c["low"])
        else:
            prev = candles[i-1]["close"]
            tr.append(max(c["high"] - c["low"], abs(c["high"] - prev), abs(c["low"] - prev)))
    return _ema(tr, period)


def _adx(candles, period=14):
    n = len(candles)
    result = [None] * n
    if n < period * 2 + 2:
        return result
    tr, plus_dm, minus_dm = [0.0], [0.0], [0.0]
    for i in range(1, n):
        cur, prev = candles[i], candles[i-1]
        up, down = cur["high"] - prev["high"], prev["low"] - cur["low"]
        tr.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"])))
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
    def smooth(vals):
        out = [None] * n
        total = sum(vals[1:period+1])
        out[period] = total
        for j in range(period+1, n):
            total = total - total / period + vals[j]
            out[j] = total
        return out
    st, sp, sm = smooth(tr), smooth(plus_dm), smooth(minus_dm)
    dx = [None] * n
    for i in range(period, n):
        if not st[i]:
            continue
        pdi, mdi = 100 * sp[i] / st[i], 100 * sm[i] / st[i]
        den = pdi + mdi
        dx[i] = 100 * abs(pdi - mdi) / den if den else 0.0
    valid = [x for x in dx[period:] if x is not None]
    if len(valid) < period:
        return result
    first = next(i for i in range(period, n) if dx[i] is not None)
    seed = [dx[i] for i in range(first, min(n, first + period)) if dx[i] is not None]
    if len(seed) < period:
        return result
    idx = first + period - 1
    result[idx] = sum(seed) / period
    for i in range(idx + 1, n):
        if dx[i] is not None:
            result[i] = ((result[i-1] * (period - 1)) + dx[i]) / period
    return result


def _supertrend(candles, period, multiplier):
    n = len(candles)
    atr = _atr(candles, period)
    trend = [None] * n
    direction = [0] * n
    upper_final, lower_final = [None] * n, [None] * n
    for i, c in enumerate(candles):
        if atr[i] is None:
            continue
        mid = (c["high"] + c["low"]) / 2
        upper, lower = mid + multiplier * atr[i], mid - multiplier * atr[i]
        if i == 0 or upper_final[i-1] is None:
            upper_final[i], lower_final[i], direction[i] = upper, lower, 1
        else:
            upper_final[i] = upper if upper < upper_final[i-1] or candles[i-1]["close"] > upper_final[i-1] else upper_final[i-1]
            lower_final[i] = lower if lower > lower_final[i-1] or candles[i-1]["close"] < lower_final[i-1] else lower_final[i-1]
            direction[i] = direction[i-1]
            if direction[i-1] == -1 and c["close"] > upper_final[i]:
                direction[i] = 1
            elif direction[i-1] == 1 and c["close"] < lower_final[i]:
                direction[i] = -1
        trend[i] = lower_final[i] if direction[i] == 1 else upper_final[i]
    return direction, trend


def _indicators(candles, cfg):
    closes = [c["close"] for c in candles]
    ema = _ema(closes, cfg["ema_period"])
    atr = _atr(candles, cfg["atr_period"])
    adx = _adx(candles, 14)
    st_dir, st_line = _supertrend(candles, cfg["supertrend_period"], cfg["supertrend_multiplier"])
    return {"ema": ema, "atr": atr, "adx": adx, "st_dir": st_dir, "st_line": st_line}


def _vwap_volume(candles, futures):
    # VWAP resets each session. Volume baseline compares the same 15m clock slot
    # across prior sessions to reduce open-vs-midday volume seasonality.
    fut_by_time = {x["time"]: x for x in futures}
    session_pv, session_vol, slot_hist = defaultdict(float), defaultdict(float), defaultdict(list)
    result = {}
    for c in candles:
        t = c["time"]
        day = t.date()
        typical = (c["high"] + c["low"] + c["close"]) / 3
        f = fut_by_time.get(t)
        vol = f["volume"] if f else 0.0
        session_pv[day] += typical * vol
        session_vol[day] += vol
        slot = (t.hour, t.minute)
        hist = slot_hist[slot]
        avg = mean(hist[-20:]) if hist else 0.0
        ratio = vol / avg if avg > 0 else None
        result[t] = {
            "vwap": session_pv[day] / session_vol[day] if session_vol[day] > 0 else None,
            "volume_ratio": ratio, "futures_volume": vol,
        }
        if f:
            hist.append(vol)
    return result


def _build_context(candles, futures):
    hourly = _aggregate(candles, "hour")
    daily = _aggregate(candles, "day")
    h_ind = _indicators(hourly, {**BASE_INDICATORS, "ema_period": 20, "atr_period": 14, "supertrend_period": 10, "supertrend_multiplier": 3.0})
    d_ind = _indicators(daily, {**BASE_INDICATORS, "ema_period": 20, "atr_period": 14, "supertrend_period": 10, "supertrend_multiplier": 3.0})
    return hourly, daily, h_ind, d_ind, _vwap_volume(candles, futures)


BASE_INDICATORS = {"ema_period": 20, "atr_period": 14, "supertrend_period": 10, "supertrend_multiplier": 3.0}



def _trend_at(bars, inds, when):
    """
    HTF trend from completed candle using EMA + Supertrend.
    ADX is not mandatory for HTF trend readiness.
    """
    eligible = [
        i for i, bar in enumerate(bars)
        if bar["end"] <= when
    ]

    if not eligible:
        return None

    i = eligible[-1]

    ema_values = inds.get("ema", [])
    st_directions = inds.get("st_dir", [])

    if i >= len(ema_values) or i >= len(st_directions):
        return None

    ema = ema_values[i]
    st_dir = st_directions[i]
    close = bars[i]["close"]

    if ema is None or st_dir not in (1, -1):
        return None

    if close > ema and st_dir == 1:
        return "CALL"

    if close < ema and st_dir == -1:
        return "PUT"

    return "NEUTRAL"



def _make_signal(candles, ctx, ind, i, cfg):
    c = candles[i]
    when = c["time"] + timedelta(minutes=15)
    hourly, daily, hi, di, vwap_data = ctx
    htrend = _trend_at(hourly, hi, when)
    dtrend = _trend_at(daily, di, when)
    v = vwap_data.get(c["time"], {})
    required = (ind["ema"][i], ind["atr"][i], ind["adx"][i], ind["st_dir"][i], v.get("vwap"), v.get("volume_ratio"))
    if any(x is None for x in required):
        return None, "indicators_not_ready"
    if htrend is None or dtrend is None:
        return None, "higher_timeframe_not_ready"
    if htrend != dtrend or htrend not in ("CALL", "PUT"):
        return None, "timeframes_not_aligned"
    if ind["adx"][i] < cfg["adx_min"]:
        return None, "adx_below_minimum"
    if v["volume_ratio"] < cfg["volume_ratio_min"]:
        return None, "volume_below_minimum"
    side = htrend
    if side == "CALL":
        pullback = c["low"] <= ind["ema"][i] + cfg["pullback_atr"] * ind["atr"][i]
        if not pullback or c["close"] <= ind["ema"][i] or c["close"] <= v["vwap"] or ind["st_dir"][i] != 1:
            return None, "bullish_pullback_or_vwap_missing"
    else:
        pullback = c["high"] >= ind["ema"][i] - cfg["pullback_atr"] * ind["atr"][i]
        if not pullback or c["close"] >= ind["ema"][i] or c["close"] >= v["vwap"] or ind["st_dir"][i] != -1:
            return None, "bearish_pullback_or_vwap_missing"
    return {
        "side": side, "signal_time": c["time"].isoformat(),
        "signal_close": c["close"], "atr": ind["atr"][i],
        "adx": ind["adx"][i], "ema": ind["ema"][i],
        "vwap": v["vwap"], "volume_ratio": v["volume_ratio"],
        "daily_trend": dtrend, "hourly_trend": htrend,
        "entry_rule": "NEXT_15M_CANDLE_OPEN",
    }, "confirmed"


def _load_data(symbol):
    idx_resp = get_historical_candles(symbol, timeframe="15m")
    fut_resp = get_index_futures_candles(symbol, timeframe="15m")
    idx = _clean_candles(idx_resp)
    fut = _clean_candles(fut_resp)
    idx = [c for c in idx if _is_valid_15m(c)]
    fut = [c for c in fut if _is_valid_15m(c)]
    if not idx:
        raise HTTPException(status_code=503, detail=f"{symbol} 15m historical candles unavailable")
    return idx, fut, idx_resp, fut_resp


def _trade_sim(candles, i, signal, cfg, costs_points=0.0):
    if i + 1 >= len(candles):
        return None
    entry_i = i + 1
    entry = candles[entry_i]["open"]
    atr = signal["atr"]
    side = signal["side"]
    sl_dist, target_dist = cfg["sl_atr"] * atr, cfg["target_atr"] * atr
    if side == "CALL":
        sl, target = entry - sl_dist, entry + target_dist
    else:
        sl, target = entry + sl_dist, entry - target_dist
    end_i = min(len(candles) - 1, entry_i + cfg["max_hold_bars"] - 1)
    exit_price, exit_i, reason = candles[end_i]["close"], end_i, "TIME_EXIT"
    for j in range(entry_i, end_i + 1):
        bar = candles[j]
        if side == "CALL":
            if bar["open"] <= sl:
                exit_price, exit_i, reason = bar["open"], j, "STOP_GAP"
                break
            if bar["open"] >= target:
                exit_price, exit_i, reason = target, j, "TARGET_GAP"
                break
            hit_sl, hit_target = bar["low"] <= sl, bar["high"] >= target
        else:
            if bar["open"] >= sl:
                exit_price, exit_i, reason = bar["open"], j, "STOP_GAP"
                break
            if bar["open"] <= target:
                exit_price, exit_i, reason = target, j, "TARGET_GAP"
                break
            hit_sl, hit_target = bar["high"] >= sl, bar["low"] <= target
        if hit_sl:  # conservative if both levels touched in one OHLC candle
            exit_price, exit_i, reason = sl, j, "STOP_LOSS"
            break
        if hit_target:
            exit_price, exit_i, reason = target, j, "TARGET"
            break
    gross = (exit_price - entry) if side == "CALL" else (entry - exit_price)
    net = gross - max(0.0, costs_points)
    return {
        "side": side, "entry_time": candles[entry_i]["time"].isoformat(),
        "entry_price": round(entry, 2), "stop_loss": round(sl, 2),
        "target": round(target, 2), "exit_time": candles[exit_i]["time"].isoformat(),
        "exit_price": round(exit_price, 2), "exit_reason": reason,
        "gross_points": round(gross, 2), "net_points": round(net, 2),
        "bars_held": exit_i - entry_i + 1,
    }


def _run_backtest(candles, futures, cfg, costs_points=0.0, start=0, end=None):
    end = len(candles) if end is None else min(end, len(candles))
    work = candles[:end]
    ind = _indicators(work, cfg)
    ctx = _build_context(work, futures)
    counts = defaultdict(int)
    trades, next_allowed = [], start
    for i in range(max(start, 1), end - 1):
        if i < next_allowed:
            continue
        signal, reason = _make_signal(work, ctx, ind, i, cfg)
        counts[reason] += 1
        if signal:
            trade = _trade_sim(work, i, signal, cfg, costs_points)
            if trade:
                trades.append(trade)
                # Prevent overlapping trades; after exit, wait for a new signal.
                exit_dt = _parse_time(trade["exit_time"])
                next_allowed = next((k for k in range(i + 1, end) if work[k]["time"] > exit_dt), end)
    wins = [t for t in trades if t["net_points"] > 0]
    losses = [t for t in trades if t["net_points"] <= 0]
    gp = sum(t["net_points"] for t in wins)
    gl = abs(sum(t["net_points"] for t in losses))
    return {
        "total_trades": len(trades), "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate_pct": round(100 * len(wins) / len(trades), 2) if trades else 0.0,
        "gross_profit_points": round(gp, 2), "gross_loss_points": round(gl, 2),
        "net_points": round(sum(t["net_points"] for t in trades), 2),
        "profit_factor": round(gp / gl, 3) if gl else (None if not gp else "INF"),
        "stage_counts": dict(counts), "trades": trades,
    }


def _config(symbol, overrides=None):
    cfg = dict(SYMBOL_CONFIG[symbol])
    if overrides:
        for k in ("adx_min", "volume_ratio_min", "sl_atr", "target_atr"):
            if k in overrides:
                cfg[k] = float(overrides[k])
    return cfg


def _trim_days(candles, days):
    if not candles:
        return candles
    cutoff = candles[-1]["time"] - timedelta(days=days)
    return [c for c in candles if c["time"] >= cutoff]


@router.get("/api/algo/v2/health")
def algo_v2_health():
    return {
        "status": "ok", "strategy": "MTF Supertrend + VWAP + ADX + EMA20 Pullback + Futures Volume",
        "version": "V2", "paper_only": PAPER_ONLY, "auto_order": AUTO_ORDER,
        "symbols": list(SYMBOL_CONFIG), "symbol_specific_parameters": True,
    }


@router.get("/api/algo/v2/signal")
def algo_v2_signal(symbol: str = Query("NIFTY")):
    symbol = symbol.upper()
    if symbol not in SYMBOL_CONFIG:
        raise HTTPException(status_code=400, detail="symbol must be NIFTY or SENSEX")
    candles, futures, _, fut_resp = _load_data(symbol)
    cfg = _config(symbol)
    ind = _indicators(candles, cfg)
    ctx = _build_context(candles, futures)
    for i in range(len(candles) - 1, 0, -1):
        sig, reason = _make_signal(candles, ctx, ind, i, cfg)
        if reason == "confirmed":
            return {
                "status": "SUCCESS", "symbol": symbol, "strategy": "Algo V2",
                "data_label": "PREVIOUS SESSION DATA" if candles[-1]["time"].date() < datetime.now(IST).date() or datetime.now(IST).time() >= SESSION_END else "LATEST COMPLETED CANDLE",
                "signal": sig["side"], "details": sig,
                "parameters": cfg, "paper_only": True,
                "futures_data_status": fut_resp.get("status") if isinstance(fut_resp, dict) else None,
                "warning": "Signal is based on completed index candles; it is not an option-premium quote.",
            }
        if reason not in ("higher_timeframe_not_ready", "indicators_not_ready"):
            break
    last = candles[-1]
    return {
        "status": "SUCCESS", "symbol": symbol, "strategy": "Algo V2",
        "data_label": "PREVIOUS SESSION DATA" if last["time"].date() < datetime.now(IST).date() or datetime.now(IST).time() >= SESSION_END else "LATEST COMPLETED CANDLE",
        "signal": "WAIT", "reason": reason,
        "last_candle_time": last["time"].isoformat(), "last_close": last["close"],
        "parameters": cfg, "paper_only": True,
        "message": "No fully confirmed multi-timeframe setup. Do not force a trade.",
    }


@router.get("/api/algo/v2/backtest")
def algo_v2_backtest(
    symbol: str = Query("NIFTY"),
    lookback_days: int = Query(90, ge=30, le=365),
    costs_points: float = Query(0.0, ge=0.0, le=100.0),
):
    symbol = symbol.upper()
    if symbol not in SYMBOL_CONFIG:
        raise HTTPException(status_code=400, detail="symbol must be NIFTY or SENSEX")
    candles, futures, _, _ = _load_data(symbol)
    candles = _trim_days(candles, lookback_days)
    if len(candles) < 300:
        raise HTTPException(status_code=503, detail=f"Insufficient candles: {len(candles)}")
    result = _run_backtest(candles, futures, _config(symbol), costs_points)
    return {
        "status": "SUCCESS", "symbol": symbol, "strategy": "Algo V2",
        "lookback_days": lookback_days, "candles_15m": len(candles),
        "futures_matched": sum(1 for c in candles if any(f["time"] == c["time"] for f in futures)),
        "parameters": _config(symbol), "costs_points_per_trade": costs_points,
        **result,
        "warning": "Underlying index points, not options P&L. Brokerage, taxes, spread, slippage and overnight gap execution may differ. Same-candle SL/target uses conservative stop-first logic.",
    }


@router.get("/api/algo/v2/optimize")
def algo_v2_optimize(
    symbol: str = Query("NIFTY"),
    lookback_days: int = Query(90, ge=60, le=365),
    costs_points: float = Query(0.0, ge=0.0, le=100.0),
):
    symbol = symbol.upper()
    if symbol not in SYMBOL_CONFIG:
        raise HTTPException(status_code=400, detail="symbol must be NIFTY or SENSEX")
    candles, futures, _, _ = _load_data(symbol)
    candles = _trim_days(candles, lookback_days)
    if len(candles) < 500:
        raise HTTPException(status_code=503, detail=f"Need at least 500 completed candles; received {len(candles)}")
    split = int(len(candles) * 0.65)
    base = _config(symbol)
    candidates = []
    for grid in OPTIMIZE_GRID:
        cfg = _config(symbol, grid)
        train = _run_backtest(candles[:split], futures, cfg, costs_points)
        # Do not select a candidate with too few training trades.
        score = train["net_points"] if train["total_trades"] >= 5 else -1e12
        candidates.append({"parameters": cfg, "training": {k: train[k] for k in ("total_trades", "win_rate_pct", "net_points", "profit_factor")}, "_score": score})
    candidates.sort(key=lambda x: x["_score"], reverse=True)
    selected = candidates[0]
    enough_train = selected["_score"] > -1e11
    chosen_cfg = selected["parameters"] if enough_train else base
    # Evaluate only once on the chronologically later holdout segment.
    test = _run_backtest(candles, futures, chosen_cfg, costs_points, start=split, end=len(candles))
    for item in candidates:
        item.pop("_score", None)
    return {
        "status": "SUCCESS", "symbol": symbol, "strategy": "Algo V2 walk-forward parameter check",
        "lookback_days": lookback_days, "candles_15m": len(candles),
        "split": {"training_candles": split, "out_of_sample_candles": len(candles) - split, "training_fraction": 0.65},
        "baseline_parameters": base,
        "selected_parameters": chosen_cfg,
        "selection_status": "TRAINING_WINNER" if enough_train else "INSUFFICIENT_TRAINING_TRADES_BASELINE_RETAINED",
        "training_candidates": candidates,
        "out_of_sample": {k: test[k] for k in ("total_trades", "winning_trades", "losing_trades", "win_rate_pct", "gross_profit_points", "gross_loss_points", "net_points", "profit_factor", "stage_counts", "trades")},
        "note": "The later 35% segment is not used to choose parameters. Treat it as a holdout, not a guarantee. Do not deploy a parameter set from a tiny sample; paper-test it on fresh sessions.",
        "paper_only": True,
    }
