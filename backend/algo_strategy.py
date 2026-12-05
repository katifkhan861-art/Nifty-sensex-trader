
"""
NIFTY SENSEX PRO
Multi-Timeframe Supertrend + VWAP + ADX + EMA20 Pullback

Routes:
    GET /api/algo/health
    GET /api/algo/signal?symbol=NIFTY
    GET /api/algo/backtest?symbol=NIFTY&lookback_days=90

This module is paper-only. It does not place broker orders.
Backtest results are underlying index points, not option P&L.
"""

from datetime import datetime, timedelta, time as dt_time
from collections import defaultdict
from bisect import bisect_right
from zoneinfo import ZoneInfo
from math import isfinite

from fastapi import APIRouter, HTTPException, Query

from market_data import (
    get_historical_candles,
    get_index_futures_candles,
)


# ============================================================
# CONFIGURATION
# ============================================================

router = APIRouter()

IST = ZoneInfo("Asia/Kolkata")

STRATEGY_NAME = (
    "MTF Supertrend + VWAP + ADX + EMA20 Pullback + Volume"
)

SESSION_START = dt_time(9, 15)
SESSION_END = dt_time(15, 30)

ADX_MIN = 20.0
VOLUME_RATIO_MIN = 1.0

ATR_PERIOD = 14
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 3.0
EMA_PERIOD = 20

SL_ATR_MULTIPLIER = 1.5
TARGET_ATR_MULTIPLIER = 3.0

PAPER_ONLY = True
AUTO_ORDER = False


# ============================================================
# BASIC HELPERS
# ============================================================

def parse_time(value):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None

    try:
        if result.tzinfo is None:
            result = result.replace(tzinfo=IST)

        return result.astimezone(IST)

    except (TypeError, ValueError, OverflowError, OSError):
        return None


def number(value, default=None):
    try:
        result = float(value)

        if not isfinite(result):
            return default

        return result

    except (TypeError, ValueError, OverflowError):
        return default


def clean_candles(raw):
    if isinstance(raw, dict):
        raw = raw.get("candles", [])

    if not isinstance(raw, list):
        return []

    result = []
    seen = set()

    for item in raw:
        if not isinstance(item, dict):
            continue

        candle_time = parse_time(
            item.get("time")
            or item.get("timestamp")
            or item.get("datetime")
        )

        if candle_time is None:
            continue

        o = number(item.get("open"))
        h = number(item.get("high"))
        low = number(item.get("low"))
        c = number(item.get("close"))
        v = number(item.get("volume"), 0.0)

        if None in (o, h, low, c):
            continue

        if min(o, h, low, c) <= 0 or v < 0:
            continue

        if h < max(o, c, low):
            continue

        if low > min(o, c, h):
            continue

        key = candle_time.isoformat()

        if key in seen:
            continue

        seen.add(key)

        result.append({
            "time": candle_time,
            "open": o,
            "high": h,
            "low": low,
            "close": c,
            "volume": v,
        })

    result.sort(key=lambda x: x["time"])

    return result


def candle_end(candle, minutes):
    return candle["time"] + timedelta(minutes=minutes)


def closed_15m_candles(candles, now=None):
    now = now or datetime.now(IST)

    result = []

    for candle in candles:
        start = candle["time"]
        end = start + timedelta(minutes=15)

        if start.time() < SESSION_START:
            continue

        if start.time() >= SESSION_END:
            continue

        if end <= now:
            result.append(candle)

    return result


# ============================================================
# EMA
# ============================================================

def ema(values, period):
    output = [None] * len(values)

    if period <= 0 or len(values) < period:
        return output

    previous = sum(values[:period]) / period
    output[period - 1] = previous

    alpha = 2.0 / (period + 1.0)

    for i in range(period, len(values)):
        previous = (
            values[i] * alpha
            + previous * (1.0 - alpha)
        )

        output[i] = previous

    return output


# ============================================================
# ATR
# ============================================================

def atr_values(candles, period=ATR_PERIOD):
    count = len(candles)
    output = [None] * count

    if count < period + 1:
        return output

    true_ranges = [None] * count

    for i in range(1, count):
        high = candles[i]["high"]
        low = candles[i]["low"]
        previous_close = candles[i - 1]["close"]

        true_ranges[i] = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        )

    previous = sum(
        true_ranges[1:period + 1]
    ) / period

    output[period] = previous

    for i in range(period + 1, count):
        previous = (
            previous * (period - 1)
            + true_ranges[i]
        ) / period

        output[i] = previous

    return output


# ============================================================
# ADX AND DIRECTIONAL INDICATORS
# ============================================================

def adx_values(candles, period=14):
    count = len(candles)

    adx = [None] * count
    plus_di = [None] * count
    minus_di = [None] * count

    if count < (period * 2) + 1:
        return adx, plus_di, minus_di

    tr = [0.0] * count
    plus_dm = [0.0] * count
    minus_dm = [0.0] * count

    for i in range(1, count):
        up_move = (
            candles[i]["high"]
            - candles[i - 1]["high"]
        )

        down_move = (
            candles[i - 1]["low"]
            - candles[i]["low"]
        )

        if up_move > down_move and up_move > 0:
            plus_dm[i] = up_move

        if down_move > up_move and down_move > 0:
            minus_dm[i] = down_move

        tr[i] = max(
            candles[i]["high"] - candles[i]["low"],
            abs(
                candles[i]["high"]
                - candles[i - 1]["close"]
            ),
            abs(
                candles[i]["low"]
                - candles[i - 1]["close"]
            ),
        )

    smooth_tr = sum(tr[1:period + 1])
    smooth_plus = sum(plus_dm[1:period + 1])
    smooth_minus = sum(minus_dm[1:period + 1])

    dx = [None] * count

    for i in range(period, count):
        if i > period:
            smooth_tr = (
                smooth_tr
                - smooth_tr / period
                + tr[i]
            )

            smooth_plus = (
                smooth_plus
                - smooth_plus / period
                + plus_dm[i]
            )

            smooth_minus = (
                smooth_minus
                - smooth_minus / period
                + minus_dm[i]
            )

        if smooth_tr <= 0:
            continue

        pdi = 100.0 * smooth_plus / smooth_tr
        mdi = 100.0 * smooth_minus / smooth_tr

        plus_di[i] = pdi
        minus_di[i] = mdi

        denominator = pdi + mdi

        if denominator > 0:
            dx[i] = (
                100.0
                * abs(pdi - mdi)
                / denominator
            )

    valid_indices = [
        i for i in range(period, count)
        if dx[i] is not None
    ]

    if len(valid_indices) < period:
        return adx, plus_di, minus_di

    seed_indices = valid_indices[:period]
    seed_index = seed_indices[-1]

    previous_adx = sum(
        dx[i] for i in seed_indices
    ) / period

    adx[seed_index] = previous_adx

    for i in range(seed_index + 1, count):
        if dx[i] is None:
            continue

        previous_adx = (
            previous_adx * (period - 1)
            + dx[i]
        ) / period

        adx[i] = previous_adx

    return adx, plus_di, minus_di


# ============================================================
# SUPERTREND
# ============================================================

def supertrend(
    candles,
    period=SUPERTREND_PERIOD,
    multiplier=SUPERTREND_MULTIPLIER,
):
    count = len(candles)

    direction = [None] * count
    line = [None] * count

    atr = atr_values(candles, period)

    final_upper = [None] * count
    final_lower = [None] * count

    first_valid = None

    for i in range(count):
        if atr[i] is None:
            continue

        midpoint = (
            candles[i]["high"]
            + candles[i]["low"]
        ) / 2.0

        basic_upper = midpoint + multiplier * atr[i]
        basic_lower = midpoint - multiplier * atr[i]

        if first_valid is None:
            first_valid = i

            final_upper[i] = basic_upper
            final_lower[i] = basic_lower

            direction[i] = "BULLISH"
            line[i] = basic_lower

            continue

        previous_close = candles[i - 1]["close"]

        if (
            basic_upper < final_upper[i - 1]
            or previous_close > final_upper[i - 1]
        ):
            final_upper[i] = basic_upper
        else:
            final_upper[i] = final_upper[i - 1]

        if (
            basic_lower > final_lower[i - 1]
            or previous_close < final_lower[i - 1]
        ):
            final_lower[i] = basic_lower
        else:
            final_lower[i] = final_lower[i - 1]

        previous_direction = direction[i - 1]

        if previous_direction == "BULLISH":
            if candles[i]["close"] < final_lower[i]:
                current_direction = "BEARISH"
            else:
                current_direction = "BULLISH"
        else:
            if candles[i]["close"] > final_upper[i]:
                current_direction = "BULLISH"
            else:
                current_direction = "BEARISH"

        direction[i] = current_direction

        if current_direction == "BULLISH":
            line[i] = final_lower[i]
        else:
            line[i] = final_upper[i]

    return direction, line, atr


# ============================================================
# INDICATOR COLLECTION
# ============================================================

def make_indicators(candles):
    closes = [c["close"] for c in candles]

    adx, plus_di, minus_di = adx_values(
        candles, 14
    )

    st_direction, st_line, atr = supertrend(
        candles
    )

    return {
        "ema20": ema(closes, EMA_PERIOD),
        "adx": adx,
        "plus_di": plus_di,
        "minus_di": minus_di,
        "supertrend_direction": st_direction,
        "supertrend_line": st_line,
        "atr": atr,
    }


# ============================================================
# HOURLY CANDLE AGGREGATION
# ============================================================

def aggregate_hourly(candles):
    grouped = defaultdict(list)

    for candle in candles:
        t = candle["time"]

        minutes_from_open = (
            t.hour * 60
            + t.minute
            - (9 * 60 + 15)
        )

        if minutes_from_open < 0:
            continue

        bucket = minutes_from_open // 60

        grouped[(t.date(), bucket)].append(candle)

    result = []

    for (session_date, bucket), bars in sorted(
        grouped.items()
    ):
        bars.sort(key=lambda x: x["time"])

        if len(bars) != 4:
            continue

        expected_start = datetime.combine(
            session_date,
            SESSION_START,
            tzinfo=IST,
        ) + timedelta(minutes=bucket * 60)

        expected_times = [
            expected_start + timedelta(minutes=15 * i)
            for i in range(4)
        ]

        if [b["time"] for b in bars] != expected_times:
            continue

        result.append({
            "time": bars[0]["time"],
            "open": bars[0]["open"],
            "high": max(b["high"] for b in bars),
            "low": min(b["low"] for b in bars),
            "close": bars[-1]["close"],
            "volume": sum(b["volume"] for b in bars),
        })

    return result


# ============================================================
# DAILY CANDLE AGGREGATION
# ============================================================

def aggregate_daily(candles):
    grouped = defaultdict(list)

    for candle in candles:
        grouped[candle["time"].date()].append(candle)

    result = []

    for session_date, bars in sorted(grouped.items()):
        bars.sort(key=lambda x: x["time"])

        if len(bars) != 25:
            continue

        expected_times = [
            datetime.combine(
                session_date,
                SESSION_START,
                tzinfo=IST,
            ) + timedelta(minutes=15 * i)
            for i in range(25)
        ]

        if [b["time"] for b in bars] != expected_times:
            continue

        result.append({
            "time": bars[0]["time"],
            "open": bars[0]["open"],
            "high": max(b["high"] for b in bars),
            "low": min(b["low"] for b in bars),
            "close": bars[-1]["close"],
            "volume": sum(b["volume"] for b in bars),
        })

    return result


# ============================================================
# FUTURES VWAP AND VOLUME CONFIRMATION
# ============================================================

def session_vwap_and_volume(candles, futures):
    future_map = {
        c["time"].isoformat(): c
        for c in futures
    }

    vwap_values = [None] * len(candles)
    volume_ratios = [None] * len(candles)

    cumulative_pv = 0.0
    cumulative_volume = 0.0

    current_date = None
    previous_volumes = []

    for i, candle in enumerate(candles):
        candle_date = candle["time"].date()

        if candle_date != current_date:
            current_date = candle_date
            cumulative_pv = 0.0
            cumulative_volume = 0.0
            previous_volumes = []

        future = future_map.get(
            candle["time"].isoformat()
        )

        if future is None:
            continue

        volume = future["volume"]

        typical_price = (
            future["high"]
            + future["low"]
            + future["close"]
        ) / 3.0

        if volume > 0:
            cumulative_pv += typical_price * volume
            cumulative_volume += volume

        if cumulative_volume > 0:
            vwap_values[i] = (
                cumulative_pv / cumulative_volume
            )

        if len(previous_volumes) >= 20:
            average_volume = (
                sum(previous_volumes[-20:]) / 20.0
            )

            if average_volume > 0:
                volume_ratios[i] = volume / average_volume

        previous_volumes.append(volume)

    return vwap_values, volume_ratios, future_map


# ============================================================
# MULTI-TIMEFRAME CONTEXT
# ============================================================

def build_context(candles, futures):
    hourly = aggregate_hourly(candles)
    daily = aggregate_daily(candles)

    hourly_indicators = make_indicators(hourly)
    daily_indicators = make_indicators(daily)

    hourly_end_times = [
        candle_end(c, 60)
        for c in hourly
    ]

    daily_end_times = [
        candle_end(c, 25 * 15)
        for c in daily
    ]

    vwap_values, volume_ratios, _ = (
        session_vwap_and_volume(candles, futures)
    )

    context = []

    for i, candle in enumerate(candles):
        current_end = candle_end(candle, 15)

        h_index = (
            bisect_right(hourly_end_times, current_end) - 1
        )

        d_index = (
            bisect_right(daily_end_times, current_end) - 1
        )

        hourly_direction = None
        daily_direction = None

        hourly_adx = None
        daily_adx = None

        if h_index >= 0:
            hourly_direction = hourly_indicators[
                "supertrend_direction"
            ][h_index]

            hourly_adx = hourly_indicators["adx"][h_index]

        if d_index >= 0:
            daily_direction = daily_indicators[
                "supertrend_direction"
            ][d_index]

            daily_adx = daily_indicators["adx"][d_index]

        context.append({
            "hourly_direction": hourly_direction,
            "daily_direction": daily_direction,
            "hourly_adx": hourly_adx,
            "daily_adx": daily_adx,
            "vwap": vwap_values[i],
            "volume_ratio": volume_ratios[i],
        })

    return context, make_indicators(candles)


# ============================================================
# SIGNAL GENERATION
# ============================================================

def make_signal(candles, context, indicators, i):
    if i < 1 or i >= len(candles):
        return None

    candle = candles[i]
    previous = candles[i - 1]

    ema_now = indicators["ema20"][i]
    ema_previous = indicators["ema20"][i - 1]

    atr = indicators["atr"][i]
    adx = indicators["adx"][i]

    st_direction = indicators[
        "supertrend_direction"
    ][i]

    ctx = context[i]

    required = [
        ema_now,
        ema_previous,
        atr,
        adx,
        ctx["vwap"],
        ctx["volume_ratio"],
        ctx["hourly_direction"],
        ctx["daily_direction"],
    ]

    if any(value is None for value in required):
        return None

    if atr <= 0:
        return None

    if adx < ADX_MIN:
        return None

    if ctx["volume_ratio"] < VOLUME_RATIO_MIN:
        return None

    bullish = (
        st_direction == "BULLISH"
        and ctx["hourly_direction"] == "BULLISH"
        and ctx["daily_direction"] == "BULLISH"
    )

    bearish = (
        st_direction == "BEARISH"
        and ctx["hourly_direction"] == "BEARISH"
        and ctx["daily_direction"] == "BEARISH"
    )

    bullish_pullback = (
        candle["close"] > ema_now
        and (
            previous["low"] <= ema_previous
            or candle["low"] <= ema_now
        )
    )

    bearish_pullback = (
        candle["close"] < ema_now
        and (
            previous["high"] >= ema_previous
            or candle["high"] >= ema_now
        )
    )

    if (
        bullish
        and bullish_pullback
        and candle["close"] > ctx["vwap"]
    ):
        side = "CALL"
        direction = "BULLISH"

    elif (
        bearish
        and bearish_pullback
        and candle["close"] < ctx["vwap"]
    ):
        side = "PUT"
        direction = "BEARISH"

    else:
        return None

    reference_entry = candle["close"]

    if side == "CALL":
        stop_loss = (
            reference_entry
            - SL_ATR_MULTIPLIER * atr
        )

        target = (
            reference_entry
            + TARGET_ATR_MULTIPLIER * atr
        )

    else:
        stop_loss = (
            reference_entry
            + SL_ATR_MULTIPLIER * atr
        )

        target = (
            reference_entry
            - TARGET_ATR_MULTIPLIER * atr
        )

    return {
        "signal": side,
        "direction": direction,
        "reference_entry": round(reference_entry, 2),
        "stop_loss": round(stop_loss, 2),
        "target": round(target, 2),
        "risk_reward": 2.0,
        "atr": round(atr, 2),
        "adx": round(adx, 2),
        "ema20": round(ema_now, 2),
        "vwap": round(ctx["vwap"], 2),
        "volume_ratio": round(ctx["volume_ratio"], 2),
        "daily_trend": ctx["daily_direction"],
        "hourly_trend": ctx["hourly_direction"],
        "fifteen_minute_trend": st_direction,
    }


# ============================================================
# MARKET DATA LOADING
# ============================================================

def load_data(symbol):
    symbol = str(symbol).upper()

    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(
            status_code=400,
            detail="symbol NIFTY ya SENSEX hona chahiye",
        )

    try:
        index_response = get_historical_candles(
            symbol,
            timeframe="15m",
        )

        futures_response = get_index_futures_candles(
            symbol,
            timeframe="15m",
        )

    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Market data fetch failed: {str(exc)}",
        )

    if not isinstance(index_response, dict):
        raise HTTPException(
            status_code=503,
            detail="Index candle data unavailable",
        )

    if not isinstance(futures_response, dict):
        raise HTTPException(
            status_code=503,
            detail="Futures candle data unavailable",
        )

    if index_response.get("status") != "SUCCESS":
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Index historical data unavailable",
                "source": index_response,
            },
        )

    if futures_response.get("status") != "SUCCESS":
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Index futures data unavailable",
                "source": futures_response,
            },
        )

    index_candles = closed_15m_candles(
        clean_candles(index_response)
    )

    futures_candles = closed_15m_candles(
        clean_candles(futures_response)
    )

    if len(index_candles) < 150:
        raise HTTPException(
            status_code=503,
            detail=(
                "15-minute index candles insufficient. "
                f"Available: {len(index_candles)}, required: 150"
            ),
        )

    if not futures_candles:
        raise HTTPException(
            status_code=503,
            detail="Futures candles unavailable after validation",
        )

    return index_candles, futures_candles


# ============================================================
# DATA LABEL
# ============================================================

def get_data_label(candles, now=None):
    now = now or datetime.now(IST)

    if not candles:
        return "DATA_UNAVAILABLE"

    latest_date = candles[-1]["time"].date()

    market_day = now.weekday() < 5
    in_session = (
        SESSION_START <= now.time() < SESSION_END
    )

    if (
        latest_date == now.date()
        and market_day
        and in_session
    ):
        return "LATEST CLOSED CANDLE"

    return "PREVIOUS SESSION DATA"


def wait_response(symbol, candles, reason, data_label):
    latest = candles[-1] if candles else None

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": STRATEGY_NAME,
        "signal": "WAIT",
        "direction": "NEUTRAL",
        "entry": None,
        "entry_price": None,
        "stop_loss": None,
        "target": None,
        "risk_reward": None,
        "reason": reason,
        "data_label": data_label,
        "latest_candle_time": (
            latest["time"].isoformat()
            if latest else None
        ),
        "paper_only": PAPER_ONLY,
        "auto_order": AUTO_ORDER,
    }


# ============================================================
# API: HEALTH
# ============================================================

@router.get("/api/algo/health")
def algo_health():
    return {
        "status": "ok",
        "strategy": STRATEGY_NAME,
        "mode": "PAPER_ONLY",
        "paper_only": True,
        "auto_order": False,
        "supported_symbols": ["NIFTY", "SENSEX"],
        "timeframes": ["15m", "1h", "Daily"],
        "entry_rule": "Next 15-minute candle open in backtest",
    }


# ============================================================
# API: LIVE / LATEST SIGNAL
# ============================================================

@router.get("/api/algo/signal")
def algo_signal(
    symbol: str = Query("NIFTY"),
):
    symbol = str(symbol).upper()

    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(
            status_code=400,
            detail="symbol NIFTY ya SENSEX hona chahiye",
        )

    candles, futures = load_data(symbol)

    context, indicators = build_context(
        candles,
        futures,
    )

    data_label = get_data_label(candles)

    latest_index = len(candles) - 1

    signal = make_signal(
        candles,
        context,
        indicators,
        latest_index,
    )

    if signal is None:
        return wait_response(
            symbol,
            candles,
            (
                "Daily, 1-hour aur 15-minute trend, VWAP, "
                "ADX, volume aur EMA20 pullback ki poori "
                "confirmation nahi mili."
            ),
            data_label,
        )

    latest = candles[-1]

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": STRATEGY_NAME,
        "signal": signal["signal"],
        "direction": signal["direction"],

        "entry": signal["reference_entry"],
        "entry_price": signal["reference_entry"],
        "entry_type": (
            "REFERENCE PRICE - next candle confirmation required"
        ),

        "stop_loss": signal["stop_loss"],
        "target": signal["target"],
        "risk_reward": signal["risk_reward"],

        "atr": signal["atr"],
        "adx": signal["adx"],
        "ema20": signal["ema20"],
        "vwap": signal["vwap"],
        "volume_ratio": signal["volume_ratio"],

        "confirmation": {
            "daily": signal["daily_trend"],
            "one_hour": signal["hourly_trend"],
            "fifteen_minute": signal["fifteen_minute_trend"],
        },

        "latest_candle_time": latest["time"].isoformat(),
        "data_label": data_label,

        "paper_only": PAPER_ONLY,
        "auto_order": AUTO_ORDER,

        "reason": (
            "Teenon timeframes aligned hain aur strategy "
            "conditions complete hain. Entry se pehle next "
            "candle aur option premium independently verify karein."
        ),
    }


# ============================================================
# BACKTEST TRADE SIMULATION
# ============================================================

def simulate_trade(
    candles,
    side,
    entry_index,
    entry_price,
    atr,
    max_hold,
    costs_points,
):
    if atr is None or atr <= 0:
        return None

    if side == "CALL":
        stop_loss = (
            entry_price
            - SL_ATR_MULTIPLIER * atr
        )

        target = (
            entry_price
            + TARGET_ATR_MULTIPLIER * atr
        )

        sign = 1.0

    else:
        stop_loss = (
            entry_price
            + SL_ATR_MULTIPLIER * atr
        )

        target = (
            entry_price
            - TARGET_ATR_MULTIPLIER * atr
        )

        sign = -1.0

    last_index = min(
        len(candles) - 1,
        entry_index + max_hold - 1,
    )

    exit_price = None
    exit_index = None
    exit_reason = None

    for j in range(entry_index, last_index + 1):
        bar = candles[j]

        if side == "CALL":

            if bar["open"] <= stop_loss:
                exit_price = bar["open"]
                exit_reason = "STOP_LOSS_GAP"

            elif bar["open"] >= target:
                exit_price = bar["open"]
                exit_reason = "TARGET_GAP"

            elif (
                bar["low"] <= stop_loss
                and bar["high"] >= target
            ):
                exit_price = stop_loss
                exit_reason = "STOP_LOSS_BOTH_HIT"

            elif bar["low"] <= stop_loss:
                exit_price = stop_loss
                exit_reason = "STOP_LOSS"

            elif bar["high"] >= target:
                exit_price = target
                exit_reason = "TARGET"

        else:

            if bar["open"] >= stop_loss:
                exit_price = bar["open"]
                exit_reason = "STOP_LOSS_GAP"

            elif bar["open"] <= target:
                exit_price = bar["open"]
                exit_reason = "TARGET_GAP"

            elif (
                bar["high"] >= stop_loss
                and bar["low"] <= target
            ):
                exit_price = stop_loss
                exit_reason = "STOP_LOSS_BOTH_HIT"

            elif bar["high"] >= stop_loss:
                exit_price = stop_loss
                exit_reason = "STOP_LOSS"

            elif bar["low"] <= target:
                exit_price = target
                exit_reason = "TARGET"

        if exit_price is not None:
            exit_index = j
            break

    if exit_price is None:
        exit_index = last_index
        exit_price = candles[last_index]["close"]
        exit_reason = "MAX_HOLD"

    gross_points = (
        exit_price - entry_price
    ) * sign

    net_points = gross_points - costs_points

    return {
        "side": side,
        "entry_time": candles[entry_index]["time"].isoformat(),
        "exit_time": candles[exit_index]["time"].isoformat(),
        "entry_price": round(entry_price, 2),
        "exit_price": round(exit_price, 2),
        "stop_loss": round(stop_loss, 2),
        "target": round(target, 2),
        "gross_points": round(gross_points, 2),
        "costs_points": round(costs_points, 2),
        "net_points": round(net_points, 2),
        "exit_reason": exit_reason,
        "holding_candles": exit_index - entry_index + 1,
        "result": (
            "WIN" if net_points > 0 else "LOSS"
        ),
    }


# ============================================================
# API: BACKTEST
# ============================================================

@router.get("/api/algo/backtest")
def algo_backtest(
    symbol: str = Query("NIFTY"),
    lookback_days: int = Query(90, ge=30, le=365),
    costs_points: float = Query(2.0, ge=0, le=100),
    max_hold: int = Query(50, ge=1, le=500),
):
    symbol = str(symbol).upper()

    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(
            status_code=400,
            detail="symbol NIFTY ya SENSEX hona chahiye",
        )

    candles, futures = load_data(symbol)

    context, indicators = build_context(
        candles,
        futures,
    )

    cutoff = (
        candles[-1]["time"]
        - timedelta(days=lookback_days)
    )

    start_index = next(
        (
            i for i, candle in enumerate(candles)
            if candle["time"] >= cutoff
        ),
        None,
    )

    if start_index is None:
        raise HTTPException(
            status_code=503,
            detail="Selected lookback period has no candles",
        )

    trades = []

    i = max(start_index, 1)

    while i < len(candles) - 1:

        signal = make_signal(
            candles,
            context,
            indicators,
            i,
        )

        if signal is None:
            i += 1
            continue

        # Enter on the next candle open, not the signal candle close.
        entry_index = i + 1
        entry_price = candles[entry_index]["open"]

        trade = simulate_trade(
            candles=candles,
            side=signal["signal"],
            entry_index=entry_index,
            entry_price=entry_price,
            atr=signal["atr"],
            max_hold=max_hold,
            costs_points=costs_points,
        )

        if trade is None:
            i += 1
            continue

        trades.append(trade)

        # Prevent overlapping trades.
        exit_time = parse_time(trade["exit_time"])

        next_index = entry_index

        while (
            next_index < len(candles)
            and candles[next_index]["time"] <= exit_time
        ):
            next_index += 1

        i = max(next_index, i + 1)

    total_trades = len(trades)

    winning_trades = sum(
        1 for trade in trades
        if trade["net_points"] > 0
    )

    losing_trades = sum(
        1 for trade in trades
        if trade["net_points"] <= 0
    )

    gross_profit = sum(
        trade["gross_points"]
        for trade in trades
        if trade["gross_points"] > 0
    )

    gross_loss = abs(sum(
        trade["gross_points"]
        for trade in trades
        if trade["gross_points"] < 0
    ))

    net_profit = sum(
        trade["net_points"]
        for trade in trades
    )

    win_rate = (
        winning_trades / total_trades * 100.0
        if total_trades
        else 0.0
    )

    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else None
    )

    hourly_count = len(aggregate_hourly(candles))
    daily_count = len(aggregate_daily(candles))

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": STRATEGY_NAME,
        "mode": "HISTORICAL_BACKTEST",

        "paper_only": True,
        "auto_order": False,

        "lookback_days": lookback_days,

        "candles_15m": len(candles),
        "candles_used": len(candles) - start_index,
        "candles_1h": hourly_count,
        "candles_daily": daily_count,

        "total_trades": total_trades,
        "winning_trades": winning_trades,
        "losing_trades": losing_trades,

        "win_rate_pct": round(win_rate, 2),

        "gross_profit_points": round(gross_profit, 2),
        "gross_loss_points": round(gross_loss, 2),
        "net_points": round(net_profit, 2),

        "profit_factor": (
            round(profit_factor, 2)
            if profit_factor is not None
            else None
        ),

        "costs_points_per_trade": costs_points,
        "max_hold_15m_candles": max_hold,

        "entry_rule": "Next 15-minute candle open",

        "exit_rule": (
            "Stop-loss/target. If both hit in one candle, "
            "stop-loss is assumed first."
        ),

        "data_label": get_data_label(candles),

        "trades": trades,

        "warning": (
            "Backtest underlying index points par hai, "
            "option premium P&L nahi. Brokerage, slippage, "
            "spread, expiry effects aur overnight gap risk "
            "poori tarah model nahi kiye gaye. Results future "
            "profit ya 70% win rate ki guarantee nahi hain. "
            "Live trade se pehle paper testing zaroor karein."
        ),
    }
