
"""NIFTY SENSEX PRO - Algo Strategy V2
Multi-Timeframe Supertrend + VWAP + ADX + EMA Pullback + Futures Volume

Paper-only. No broker orders are placed.
Backtest results are underlying index points, not options premium P&L.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, time as dt_time
from math import isfinite
from statistics import mean
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from market_data import (
    get_historical_candles,
    get_index_futures_candles,
)

router = APIRouter()
IST = ZoneInfo("Asia/Kolkata")
SESSION_START = dt_time(9, 15)
SESSION_END = dt_time(15, 30)

PAPER_ONLY = True
AUTO_ORDER = False

SYMBOL_CONFIG = {
    "NIFTY": {
        "adx_min": 21.0,
        "volume_ratio_min": 1.10,
        "supertrend_period": 10,
        "supertrend_multiplier": 3.0,
        "ema_period": 20,
        "atr_period": 14,
        "sl_atr": 1.50,
        "target_atr": 2.60,
        "max_hold_bars": 26,
        "pullback_atr": 0.35,
    },
    "SENSEX": {
        "adx_min": 20.0,
        "volume_ratio_min": 1.05,
        "supertrend_period": 10,
        "supertrend_multiplier": 3.2,
        "ema_period": 20,
        "atr_period": 14,
        "sl_atr": 1.60,
        "target_atr": 2.80,
        "max_hold_bars": 26,
        "pullback_atr": 0.40,
    },
}

BASE_INDICATORS = {
    "ema_period": 20,
    "atr_period": 14,
    "supertrend_period": 10,
    "supertrend_multiplier": 3.0,
}

OPTIMIZE_GRID = [
    {"adx_min": 18.0, "volume_ratio_min": 1.00, "sl_atr": 1.5, "target_atr": 2.5},
    {"adx_min": 20.0, "volume_ratio_min": 1.05, "sl_atr": 1.5, "target_atr": 2.8},
    {"adx_min": 22.0, "volume_ratio_min": 1.10, "sl_atr": 1.6, "target_atr": 2.8},
    {"adx_min": 24.0, "volume_ratio_min": 1.15, "sl_atr": 1.7, "target_atr": 3.0},
    {"adx_min": 20.0, "volume_ratio_min": 1.20, "sl_atr": 1.4, "target_atr": 2.4},
]


# ---------------------------------------------------------
# DATA CLEANING
# ---------------------------------------------------------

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
            dt = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)

    return dt.astimezone(IST)


def _clean_candles(raw):
    if isinstance(raw, dict):
        raw = raw.get("candles", [])

    result = []

    for candle in raw or []:
        if not isinstance(candle, dict):
            continue

        t = _parse_time(
            candle.get("time")
            or candle.get("timestamp")
            or candle.get("datetime")
        )

        o = _num(candle.get("open"))
        h = _num(candle.get("high"))
        low = _num(candle.get("low"))
        close = _num(candle.get("close"))
        volume = _num(candle.get("volume"), 0.0)

        if not t or None in (o, h, low, close):
            continue

        if min(o, h, low, close) <= 0:
            continue

        if h < max(o, low, close):
            continue

        if low > min(o, h, close):
            continue

        result.append({
            "time": t,
            "open": o,
            "high": h,
            "low": low,
            "close": close,
            "volume": max(0.0, volume),
        })

    result.sort(key=lambda x: x["time"])

    unique = {}
    for candle in result:
        unique[candle["time"]] = candle

    return list(unique.values())


def _is_valid_15m(candle):
    t = candle["time"]

    return (
        t.weekday() < 5
        and SESSION_START <= t.time() < SESSION_END
        and t.minute in (0, 15, 30, 45)
        and t + timedelta(minutes=15) <= datetime.now(IST)
    )


def _load_data(symbol):
    # These calls match the supplied market_data.py.
    index_response = get_historical_candles(
        symbol,
        timeframe="15m",
    )

    futures_response = get_index_futures_candles(
        symbol,
        timeframe="15m",
    )

    index_candles = _clean_candles(index_response)
    futures_candles = _clean_candles(futures_response)

    index_candles = [
        c for c in index_candles if _is_valid_15m(c)
    ]

    futures_candles = [
        c for c in futures_candles if _is_valid_15m(c)
    ]

    if not index_candles:
        raise HTTPException(
            status_code=503,
            detail=f"{symbol} 15m historical candles unavailable",
        )

    return (
        index_candles,
        futures_candles,
        index_response,
        futures_response,
    )


# ---------------------------------------------------------
# HIGHER TIMEFRAME AGGREGATION
# ---------------------------------------------------------

def _aggregate(candles, kind):
    buckets = defaultdict(list)

    for candle in candles:
        t = candle["time"]

        if kind == "hour":
            elapsed = (
                t.hour * 60 + t.minute - (9 * 60 + 15)
            )

            if elapsed < 0:
                continue

            start_minute = (
                9 * 60 + 15 + (elapsed // 60) * 60
            )

            key = (t.date(), start_minute)
            expected = 4

        else:
            key = t.date()
            expected = 25

        buckets[key].append(candle)

    result = []

    for key in sorted(buckets):
        group = sorted(
            buckets[key],
            key=lambda x: x["time"],
        )

        # Only complete hourly/daily candles are accepted.
        if len(group) != expected:
            continue

        consecutive = all(
            group[i]["time"] - group[i - 1]["time"]
            == timedelta(minutes=15)
            for i in range(1, len(group))
        )

        if not consecutive:
            continue

        result.append({
            "time": group[0]["time"],
            "end": group[-1]["time"] + timedelta(minutes=15),
            "open": group[0]["open"],
            "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group),
            "close": group[-1]["close"],
            "volume": sum(x["volume"] for x in group),
        })

    return result


# ---------------------------------------------------------
# INDICATORS
# ---------------------------------------------------------

def _ema(values, period):
    result = [None] * len(values)

    if not values:
        return result

    alpha = 2.0 / (period + 1.0)
    value = values[0]
    result[0] = value

    for i in range(1, len(values)):
        value = alpha * values[i] + (1 - alpha) * value
        result[i] = value

    return result


def _atr(candles, period):
    tr = []

    for i, candle in enumerate(candles):
        if i == 0:
            tr.append(candle["high"] - candle["low"])
        else:
            previous_close = candles[i - 1]["close"]

            tr.append(max(
                candle["high"] - candle["low"],
                abs(candle["high"] - previous_close),
                abs(candle["low"] - previous_close),
            ))

    return _ema(tr, period)


def _adx(candles, period=14):
    n = len(candles)
    result = [None] * n

    if n < period * 2 + 2:
        return result

    tr = [0.0]
    plus_dm = [0.0]
    minus_dm = [0.0]

    for i in range(1, n):
        current = candles[i]
        previous = candles[i - 1]

        up = current["high"] - previous["high"]
        down = previous["low"] - current["low"]

        tr.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))

        plus_dm.append(
            up if up > down and up > 0 else 0.0
        )

        minus_dm.append(
            down if down > up and down > 0 else 0.0
        )

    def smooth(values):
        output = [None] * n
        total = sum(values[1:period + 1])
        output[period] = total

        for j in range(period + 1, n):
            total = total - total / period + values[j]
            output[j] = total

        return output

    smoothed_tr = smooth(tr)
    smoothed_plus = smooth(plus_dm)
    smoothed_minus = smooth(minus_dm)

    dx = [None] * n

    for i in range(period, n):
        if not smoothed_tr[i]:
            continue

        pdi = 100 * smoothed_plus[i] / smoothed_tr[i]
        mdi = 100 * smoothed_minus[i] / smoothed_tr[i]
        denominator = pdi + mdi

        dx[i] = (
            100 * abs(pdi - mdi) / denominator
            if denominator else 0.0
        )

    first = next(
        (i for i in range(period, n) if dx[i] is not None),
        None,
    )

    if first is None:
        return result

    seed = [
        dx[i]
        for i in range(first, min(n, first + period))
        if dx[i] is not None
    ]

    if len(seed) < period:
        return result

    index = first + period - 1
    result[index] = sum(seed) / period

    for i in range(index + 1, n):
        if dx[i] is not None:
            result[i] = (
                result[i - 1] * (period - 1) + dx[i]
            ) / period

    return result


def _supertrend(candles, period, multiplier):
    n = len(candles)
    atr = _atr(candles, period)

    direction = [0] * n
    line = [None] * n
    upper_final = [None] * n
    lower_final = [None] * n

    for i, candle in enumerate(candles):
        if atr[i] is None:
            continue

        middle = (candle["high"] + candle["low"]) / 2
        upper = middle + multiplier * atr[i]
        lower = middle - multiplier * atr[i]

        if i == 0 or upper_final[i - 1] is None:
            upper_final[i] = upper
            lower_final[i] = lower
            direction[i] = 1

        else:
            upper_final[i] = (
                upper
                if upper < upper_final[i - 1]
                or candles[i - 1]["close"] > upper_final[i - 1]
                else upper_final[i - 1]
            )

            lower_final[i] = (
                lower
                if lower > lower_final[i - 1]
                or candles[i - 1]["close"] < lower_final[i - 1]
                else lower_final[i - 1]
            )

            direction[i] = direction[i - 1]

            if (
                direction[i - 1] == -1
                and candle["close"] > upper_final[i]
            ):
                direction[i] = 1

            elif (
                direction[i - 1] == 1
                and candle["close"] < lower_final[i]
            ):
                direction[i] = -1

        line[i] = (
            lower_final[i]
            if direction[i] == 1
            else upper_final[i]
        )

    return direction, line


def _indicators(candles, cfg):
    closes = [c["close"] for c in candles]

    ema = _ema(closes, cfg["ema_period"])
    atr = _atr(candles, cfg["atr_period"])
    adx = _adx(candles, 14)

    st_direction, st_line = _supertrend(
        candles,
        cfg["supertrend_period"],
        cfg["supertrend_multiplier"],
    )

    return {
        "ema": ema,
        "atr": atr,
        "adx": adx,
        "st_dir": st_direction,
        "st_line": st_line,
    }


# ---------------------------------------------------------
# VWAP AND FUTURES VOLUME
# ---------------------------------------------------------

def _vwap_volume(candles, futures):
    futures_by_time = {
        x["time"]: x for x in futures
    }

    session_pv = defaultdict(float)
    session_volume = defaultdict(float)
    slot_history = defaultdict(list)

    result = {}

    for candle in candles:
        t = candle["time"]
        day = t.date()

        typical = (
            candle["high"]
            + candle["low"]
            + candle["close"]
        ) / 3

        future = futures_by_time.get(t)
        volume = future["volume"] if future else 0.0

        session_pv[day] += typical * volume
        session_volume[day] += volume

        slot = (t.hour, t.minute)
        history = slot_history[slot]

        average_volume = (
            mean(history[-20:]) if history else 0.0
        )

        volume_ratio = (
            volume / average_volume
            if average_volume > 0 else None
        )

        result[t] = {
            "vwap": (
                session_pv[day] / session_volume[day]
                if session_volume[day] > 0 else None
            ),
            "volume_ratio": volume_ratio,
            "futures_volume": volume,
        }

        if future:
            history.append(volume)

    return result


# ---------------------------------------------------------
# HTF CONTEXT AND TREND
# ---------------------------------------------------------

def _build_context(candles, futures):
    hourly = _aggregate(candles, "hour")
    daily = _aggregate(candles, "day")

    htf_cfg = {
        **BASE_INDICATORS,
        "ema_period": 20,
        "atr_period": 14,
        "supertrend_period": 10,
        "supertrend_multiplier": 3.0,
    }

    hourly_indicators = _indicators(hourly, htf_cfg)
    daily_indicators = _indicators(daily, htf_cfg)

    vwap_data = _vwap_volume(candles, futures)

    return (
        hourly,
        daily,
        hourly_indicators,
        daily_indicators,
        vwap_data,
    )


def _trend_detail_at(bars, indicators, when):
    eligible = [
        i for i, bar in enumerate(bars)
        if bar["end"] <= when
    ]

    if not eligible:
        return {
            "trend": None,
            "reason": "NO_COMPLETED_HTF_CANDLE",
            "candle_time": None,
        }

    i = eligible[-1]

    ema_values = indicators.get("ema", [])
    st_directions = indicators.get("st_dir", [])

    if i >= len(ema_values) or i >= len(st_directions):
        return {
            "trend": None,
            "reason": "HTF_INDICATOR_INDEX_MISSING",
            "candle_time": bars[i]["time"].isoformat(),
        }

    ema = ema_values[i]
    st_direction = st_directions[i]
    close = bars[i]["close"]

    if ema is None or st_direction not in (1, -1):
        return {
            "trend": None,
            "reason": "HTF_INDICATORS_NOT_READY",
            "candle_time": bars[i]["time"].isoformat(),
        }

    if close > ema and st_direction == 1:
        trend = "CALL"
    elif close < ema and st_direction == -1:
        trend = "PUT"
    else:
        trend = "NEUTRAL"

    return {
        "trend": trend,
        "reason": "READY",
        "candle_time": bars[i]["time"].isoformat(),
        "close": close,
        "ema": ema,
        "supertrend_direction": st_direction,
    }


def _trend_at(bars, indicators, when):
    """Use only completed hourly/daily candles. HTF ADX is not mandatory."""
    return _trend_detail_at(
        bars,
        indicators,
        when,
    )["trend"]


def _htf_diagnostics(candles, context):
    hourly, daily, hourly_ind, daily_ind, _ = context

    counts = {
        "checked_candles": 0,
        "hourly_not_ready": 0,
        "daily_not_ready": 0,
        "both_not_ready": 0,
        "timeframes_aligned_call": 0,
        "timeframes_aligned_put": 0,
        "timeframes_conflicting": 0,
        "hourly_neutral": 0,
        "daily_neutral": 0,
    }

    for candle in candles:
        when = candle["time"] + timedelta(minutes=15)

        h = _trend_detail_at(hourly, hourly_ind, when)
        d = _trend_detail_at(daily, daily_ind, when)

        counts["checked_candles"] += 1

        if h["trend"] is None:
            counts["hourly_not_ready"] += 1

        if d["trend"] is None:
            counts["daily_not_ready"] += 1

        if h["trend"] is None and d["trend"] is None:
            counts["both_not_ready"] += 1

        if h["trend"] == "NEUTRAL":
            counts["hourly_neutral"] += 1

        if d["trend"] == "NEUTRAL":
            counts["daily_neutral"] += 1

        if h["trend"] == d["trend"] == "CALL":
            counts["timeframes_aligned_call"] += 1

        elif h["trend"] == d["trend"] == "PUT":
            counts["timeframes_aligned_put"] += 1

        elif (
            h["trend"] in ("CALL", "PUT")
            and d["trend"] in ("CALL", "PUT")
            and h["trend"] != d["trend"]
        ):
            counts["timeframes_conflicting"] += 1

    return {
        "hourly_completed_candles": len(hourly),
        "daily_completed_candles": len(daily),
        "counts": counts,
        "trend_rule": "Completed HTF candle + EMA20 + Supertrend direction",
        "adx_required_for_htf": False,
    }


# ---------------------------------------------------------
# SIGNAL ENGINE
# ---------------------------------------------------------

def _make_signal(candles, context, indicators, i, cfg):
    candle = candles[i]
    when = candle["time"] + timedelta(minutes=15)

    hourly, daily, hourly_ind, daily_ind, vwap_data = context

    htrend = _trend_at(hourly, hourly_ind, when)
    dtrend = _trend_at(daily, daily_ind, when)

    v = vwap_data.get(candle["time"], {})

    required = (
        indicators["ema"][i],
        indicators["atr"][i],
        indicators["adx"][i],
        indicators["st_dir"][i],
        v.get("vwap"),
        v.get("volume_ratio"),
    )

    if any(x is None for x in required):
        return None, "indicators_not_ready"

    if htrend is None or dtrend is None:
        return None, "higher_timeframe_not_ready"

    if htrend != dtrend or htrend not in ("CALL", "PUT"):
        return None, "timeframes_not_aligned"

    if indicators["adx"][i] < cfg["adx_min"]:
        return None, "adx_below_minimum"

    if v["volume_ratio"] < cfg["volume_ratio_min"]:
        return None, "volume_below_minimum"

    side = htrend
    ema = indicators["ema"][i]
    atr = indicators["atr"][i]
    st_direction = indicators["st_dir"][i]

    if side == "CALL":
        pullback = (
            candle["low"]
            <= ema + cfg["pullback_atr"] * atr
        )

        if (
            not pullback
            or candle["close"] <= ema
            or candle["close"] <= v["vwap"]
            or st_direction != 1
        ):
            return None, "bullish_pullback_or_vwap_missing"

    else:
        pullback = (
            candle["high"]
            >= ema - cfg["pullback_atr"] * atr
        )

        if (
            not pullback
            or candle["close"] >= ema
            or candle["close"] >= v["vwap"]
            or st_direction != -1
        ):
            return None, "bearish_pullback_or_vwap_missing"

    return {
        "side": side,
        "signal_time": candle["time"].isoformat(),
        "signal_close": candle["close"],
        "atr": atr,
        "adx": indicators["adx"][i],
        "ema": ema,
        "vwap": v["vwap"],
        "volume_ratio": v["volume_ratio"],
        "daily_trend": dtrend,
        "hourly_trend": htrend,
        "entry_rule": "NEXT_15M_CANDLE_OPEN",
    }, "confirmed"


# ---------------------------------------------------------
# TRADE SIMULATION
# ---------------------------------------------------------

def _trade_sim(candles, i, signal, cfg, costs_points=0.0):
    if i + 1 >= len(candles):
        return None

    entry_i = i + 1
    entry = candles[entry_i]["open"]

    atr = signal["atr"]
    side = signal["side"]

    sl_distance = cfg["sl_atr"] * atr
    target_distance = cfg["target_atr"] * atr

    if side == "CALL":
        sl = entry - sl_distance
        target = entry + target_distance
    else:
        sl = entry + sl_distance
        target = entry - target_distance

    end_i = min(
        len(candles) - 1,
        entry_i + cfg["max_hold_bars"] - 1,
    )

    exit_price = candles[end_i]["close"]
    exit_i = end_i
    reason = "TIME_EXIT"

    for j in range(entry_i, end_i + 1):
        bar = candles[j]

        if side == "CALL":
            if bar["open"] <= sl:
                exit_price, exit_i, reason = bar["open"], j, "STOP_GAP"
                break

            if bar["open"] >= target:
                exit_price, exit_i, reason = target, j, "TARGET_GAP"
                break

            hit_sl = bar["low"] <= sl
            hit_target = bar["high"] >= target

        else:
            if bar["open"] >= sl:
                exit_price, exit_i, reason = bar["open"], j, "STOP_GAP"
                break

            if bar["open"] <= target:
                exit_price, exit_i, reason = target, j, "TARGET_GAP"
                break

            hit_sl = bar["high"] >= sl
            hit_target = bar["low"] <= target

        # Conservative rule if both levels are touched in one candle.
        if hit_sl:
            exit_price, exit_i, reason = sl, j, "STOP_LOSS"
            break

        if hit_target:
            exit_price, exit_i, reason = target, j, "TARGET"
            break

    gross = (
        exit_price - entry
        if side == "CALL"
        else entry - exit_price
    )

    net = gross - max(0.0, costs_points)

    return {
        "side": side,
        "entry_time": candles[entry_i]["time"].isoformat(),
        "entry_price": round(entry, 2),
        "stop_loss": round(sl, 2),
        "target": round(target, 2),
        "exit_time": candles[exit_i]["time"].isoformat(),
        "exit_price": round(exit_price, 2),
        "exit_reason": reason,
        "gross_points": round(gross, 2),
        "net_points": round(net, 2),
        "bars_held": exit_i - entry_i + 1,
    }


# ---------------------------------------------------------
# BACKTEST ENGINE
# ---------------------------------------------------------

def _run_backtest(
    candles,
    futures,
    cfg,
    costs_points=0.0,
    start=0,
    end=None,
):
    end = len(candles) if end is None else min(end, len(candles))
    work = candles[:end]

    indicators = _indicators(work, cfg)
    context = _build_context(work, futures)

    counts = defaultdict(int)
    trades = []
    next_allowed = start

    for i in range(max(start, 1), end - 1):
        if i < next_allowed:
            continue

        signal, reason = _make_signal(
            work,
            context,
            indicators,
            i,
            cfg,
        )

        counts[reason] += 1

        if signal:
            trade = _trade_sim(
                work,
                i,
                signal,
                cfg,
                costs_points,
            )

            if trade:
                trades.append(trade)

                exit_time = _parse_time(trade["exit_time"])

                next_allowed = next(
                    (
                        k for k in range(i + 1, end)
                        if work[k]["time"] > exit_time
                    ),
                    end,
                )

    wins = [
        t for t in trades
        if t["net_points"] > 0
    ]

    losses = [
        t for t in trades
        if t["net_points"] <= 0
    ]

    gross_profit = sum(
        t["net_points"] for t in wins
    )

    gross_loss = abs(sum(
        t["net_points"] for t in losses
    ))

    return {
        "total_trades": len(trades),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate_pct": round(
            100 * len(wins) / len(trades), 2
        ) if trades else 0.0,
        "gross_profit_points": round(gross_profit, 2),
        "gross_loss_points": round(gross_loss, 2),
        "net_points": round(
            sum(t["net_points"] for t in trades), 2
        ),
        "profit_factor": (
            round(gross_profit / gross_loss, 3)
            if gross_loss
            else (None if not gross_profit else "INF")
        ),
        "stage_counts": dict(counts),
        "htf_diagnostics": _htf_diagnostics(work, context),
        "trades": trades,
    }


def _config(symbol, overrides=None):
    cfg = dict(SYMBOL_CONFIG[symbol])

    if overrides:
        allowed = (
            "adx_min",
            "volume_ratio_min",
            "sl_atr",
            "target_atr",
        )

        for key in allowed:
            if key in overrides:
                value = _num(overrides[key])

                if value is not None and value > 0:
                    cfg[key] = value

    return cfg


def _trim_days(candles, days):
    if not candles:
        return candles

    cutoff = candles[-1]["time"] - timedelta(days=days)

    return [
        c for c in candles
        if c["time"] >= cutoff
    ]


def _validate_symbol(symbol):
    symbol = str(symbol).upper().strip()

    if symbol not in SYMBOL_CONFIG:
        raise HTTPException(
            status_code=400,
            detail="symbol must be NIFTY or SENSEX",
        )

    return symbol


# ---------------------------------------------------------
# API: HEALTH
# ---------------------------------------------------------

@router.get("/api/algo/v2/health")
def algo_v2_health():
    return {
        "status": "ok",
        "strategy": (
            "MTF Supertrend + VWAP + ADX + EMA20 "
            "+ Pullback + Futures Volume"
        ),
        "version": "V2",
        "paper_only": PAPER_ONLY,
        "auto_order": AUTO_ORDER,
        "symbols": list(SYMBOL_CONFIG),
        "timeframes": ["15m", "1h", "1d"],
        "htf_enabled": True,
        "htf_rule": "Completed 1H and Daily candles must agree",
        "symbol_specific_parameters": True,
    }


# ---------------------------------------------------------
# API: LIVE SIGNAL (COMPLETED CANDLES ONLY)
# ---------------------------------------------------------

@router.get("/api/algo/v2/signal")
def algo_v2_signal(
    symbol: str = Query("NIFTY"),
):
    symbol = _validate_symbol(symbol)

    candles, futures, _, futures_response = _load_data(symbol)

    cfg = _config(symbol)
    indicators = _indicators(candles, cfg)
    context = _build_context(candles, futures)

    last = candles[-1]
    last_reason = "no_confirmed_signal"

    # Only the latest completed candle is considered.
    for i in range(len(candles) - 1, 0, -1):
        signal, reason = _make_signal(
            candles,
            context,
            indicators,
            i,
            cfg,
        )

        last_reason = reason

        if reason == "confirmed":
            return {
                "status": "SUCCESS",
                "symbol": symbol,
                "strategy": "Algo V2",
                "data_label": (
                    "PREVIOUS SESSION DATA"
                    if last["time"].date() < datetime.now(IST).date()
                    or datetime.now(IST).time() >= SESSION_END
                    else "LATEST COMPLETED CANDLE"
                ),
                "signal": signal["side"],
                "details": signal,
                "parameters": cfg,
                "paper_only": True,
                "htf_enabled": True,
                "futures_data_status": (
                    futures_response.get("status")
                    if isinstance(futures_response, dict)
                    else None
                ),
                "warning": (
                    "Signal is based on completed index candles. "
                    "It is not an option-premium quote."
                ),
            }

        # Do not search older candles for a fresh live signal.
        break

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": "Algo V2",
        "data_label": (
            "PREVIOUS SESSION DATA"
            if last["time"].date() < datetime.now(IST).date()
            or datetime.now(IST).time() >= SESSION_END
            else "LATEST COMPLETED CANDLE"
        ),
        "signal": "WAIT",
        "reason": last_reason,
        "last_candle_time": last["time"].isoformat(),
        "last_close": last["close"],
        "parameters": cfg,
        "paper_only": True,
        "htf_enabled": True,
        "message": (
            "No fully confirmed multi-timeframe setup. "
            "Do not force a trade."
        ),
    }


# ---------------------------------------------------------
# API: BACKTEST
# ---------------------------------------------------------

@router.get("/api/algo/v2/backtest")
def algo_v2_backtest(
    symbol: str = Query("NIFTY"),
    lookback_days: int = Query(90, ge=30, le=365),
    costs_points: float = Query(0.0, ge=0.0, le=100.0),
):
    symbol = _validate_symbol(symbol)

    candles, futures, _, _ = _load_data(symbol)
    candles = _trim_days(candles, lookback_days)

    if len(candles) < 300:
        raise HTTPException(
            status_code=503,
            detail=f"Insufficient candles: {len(candles)}",
        )

    cfg = _config(symbol)

    result = _run_backtest(
        candles,
        futures,
        cfg,
        costs_points,
    )

    matched = {
        f["time"] for f in futures
    }

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": "Algo V2",
        "lookback_days": lookback_days,
        "candles_15m": len(candles),
        "futures_matched": sum(
            1 for c in candles
            if c["time"] in matched
        ),
        "parameters": cfg,
        "costs_points_per_trade": costs_points,
        **result,
        "warning": (
            "Underlying index points, not options P&L. "
            "Brokerage, taxes, spread, slippage and overnight "
            "gap execution may differ. Same-candle SL/target "
            "uses conservative stop-first logic."
        ),
    }


# ---------------------------------------------------------
# API: WALK-FORWARD OPTIMIZATION
# ---------------------------------------------------------

@router.get("/api/algo/v2/optimize")
def algo_v2_optimize(
    symbol: str = Query("NIFTY"),
    lookback_days: int = Query(90, ge=60, le=365),
    costs_points: float = Query(0.0, ge=0.0, le=100.0),
):
    symbol = _validate_symbol(symbol)

    candles, futures, _, _ = _load_data(symbol)
    candles = _trim_days(candles, lookback_days)

    if len(candles) < 500:
        raise HTTPException(
            status_code=503,
            detail=(
                "Need at least 500 completed candles; "
                f"received {len(candles)}"
            ),
        )

    split = int(len(candles) * 0.65)
    baseline = _config(symbol)
    candidates = []

    for grid in OPTIMIZE_GRID:
        cfg = _config(symbol, grid)

        training = _run_backtest(
            candles[:split],
            futures,
            cfg,
            costs_points,
        )

        score = (
            training["net_points"]
            if training["total_trades"] >= 5
            else -1e12
        )

        candidates.append({
            "parameters": cfg,
            "training": {
                "total_trades": training["total_trades"],
                "win_rate_pct": training["win_rate_pct"],
                "net_points": training["net_points"],
                "profit_factor": training["profit_factor"],
            },
            "_score": score,
        })

    candidates.sort(
        key=lambda x: x["_score"],
        reverse=True,
    )

    selected = candidates[0]
    enough_training = selected["_score"] > -1e11

    chosen_cfg = (
        selected["parameters"]
        if enough_training
        else baseline
    )

    # Later 35% is evaluated separately as holdout data.
    test = _run_backtest(
        candles,
        futures,
        chosen_cfg,
        costs_points,
        start=split,
        end=len(candles),
    )

    for candidate in candidates:
        candidate.pop("_score", None)

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": "Algo V2 walk-forward parameter check",
        "lookback_days": lookback_days,
        "candles_15m": len(candles),
        "split": {
            "training_candles": split,
            "out_of_sample_candles": len(candles) - split,
            "training_fraction": 0.65,
        },
        "baseline_parameters": baseline,
        "selected_parameters": chosen_cfg,
        "selection_status": (
            "TRAINING_WINNER"
            if enough_training
            else "INSUFFICIENT_TRAINING_TRADES_BASELINE_RETAINED"
        ),
        "training_candidates": candidates,
        "out_of_sample": {
            "total_trades": test["total_trades"],
            "winning_trades": test["winning_trades"],
            "losing_trades": test["losing_trades"],
            "win_rate_pct": test["win_rate_pct"],
            "gross_profit_points": test["gross_profit_points"],
            "gross_loss_points": test["gross_loss_points"],
            "net_points": test["net_points"],
            "profit_factor": test["profit_factor"],
            "stage_counts": test["stage_counts"],
            "htf_diagnostics": test["htf_diagnostics"],
            "trades": test["trades"],
        },
        "note": (
            "The later 35% segment is not used to choose parameters. "
            "Treat it as a holdout, not a guarantee. Paper-test "
            "fresh sessions before considering any live use."
        ),
        "paper_only": True,
    }
