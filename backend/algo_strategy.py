
from datetime import datetime, timedelta, time as dt_time
from collections import defaultdict
from bisect import bisect_right
from zoneinfo import ZoneInfo
from fastapi import APIRouter, HTTPException, Query
from market_data import get_historical_candles, get_index_futures_candles

router = APIRouter()
IST = ZoneInfo("Asia/Kolkata")

STRATEGY_NAME = (
    "MTF Supertrend + VWAP + ADX + EMA20 Pullback + Futures Volume"
)


def parse_time(value):
    if isinstance(value, datetime):
        result = value
    else:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))

    if result.tzinfo is None:
        result = result.replace(tzinfo=IST)

    return result.astimezone(IST)


def number(value, default=0.0):
    try:
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return default
        return result
    except (TypeError, ValueError):
        return default


def clean_candles(raw):
    result = []

    for item in raw or []:
        try:
            candle = {
                "time": parse_time(item["time"]),
                "open": number(item["open"]),
                "high": number(item["high"]),
                "low": number(item["low"]),
                "close": number(item["close"]),
                "volume": number(item.get("volume", 0)),
            }

            if (
                candle["high"] >= candle["low"]
                and candle["close"] > 0
                and candle["open"] > 0
            ):
                result.append(candle)

        except (KeyError, TypeError, ValueError, OverflowError):
            continue

    result.sort(key=lambda x: x["time"])

    unique = {}
    for candle in result:
        unique[candle["time"]] = candle

    return list(unique.values())


def closed_15m_candles(candles):
    now = datetime.now(IST)
    result = []

    for candle in candles:
        start = candle["time"]
        end = start + timedelta(minutes=15)

        if start.time() >= dt_time(15, 15):
            end = start.replace(hour=15, minute=30, second=0, microsecond=0)

        if end <= now:
            result.append(candle)

    return result


def ema(values, period):
    output = [None] * len(values)

    if len(values) < period:
        return output

    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    output[period - 1] = current

    for i in range(period, len(values)):
        current = values[i] * alpha + current * (1.0 - alpha)
        output[i] = current

    return output


def atr_values(candles, period=14):
    n = len(candles)
    tr = [None] * n
    output = [None] * n

    for i in range(n):
        high = candles[i]["high"]
        low = candles[i]["low"]

        if i == 0:
            tr[i] = high - low
        else:
            previous_close = candles[i - 1]["close"]
            tr[i] = max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )

    if n < period:
        return output

    current = sum(tr[:period]) / period
    output[period - 1] = current

    for i in range(period, n):
        current = ((current * (period - 1)) + tr[i]) / period
        output[i] = current

    return output


def adx_values(candles, period=14):
    n = len(candles)
    output = [None] * n

    if n < (period * 2 + 1):
        return output

    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    tr = [0.0] * n

    for i in range(1, n):
        up = candles[i]["high"] - candles[i - 1]["high"]
        down = candles[i - 1]["low"] - candles[i]["low"]

        plus_dm[i] = up if up > down and up > 0 else 0.0
        minus_dm[i] = down if down > up and down > 0 else 0.0

        tr[i] = max(
            candles[i]["high"] - candles[i]["low"],
            abs(candles[i]["high"] - candles[i - 1]["close"]),
            abs(candles[i]["low"] - candles[i - 1]["close"]),
        )

    sm_tr = sum(tr[1:period + 1])
    sm_plus = sum(plus_dm[1:period + 1])
    sm_minus = sum(minus_dm[1:period + 1])

    dx = [None] * n

    for i in range(period, n):
        if i > period:
            sm_tr = sm_tr - sm_tr / period + tr[i]
            sm_plus = sm_plus - sm_plus / period + plus_dm[i]
            sm_minus = sm_minus - sm_minus / period + minus_dm[i]

        if sm_tr <= 0:
            continue

        plus_di = 100.0 * sm_plus / sm_tr
        minus_di = 100.0 * sm_minus / sm_tr
        total = plus_di + minus_di

        if total > 0:
            dx[i] = 100.0 * abs(plus_di - minus_di) / total

    first = period * 2 - 1

    valid = [x for x in dx[period:first + 1] if x is not None]
    if len(valid) < period:
        return output

    current = sum(valid) / period
    output[first] = current

    for i in range(first + 1, n):
        if dx[i] is not None:
            current = ((current * (period - 1)) + dx[i]) / period
            output[i] = current

    return output


def supertrend(candles, period=10, multiplier=3.0):
    n = len(candles)
    atr = atr_values(candles, period)

    direction = [None] * n
    line = [None] * n
    upper_final = [None] * n
    lower_final = [None] * n

    for i in range(n):
        if atr[i] is None:
            continue

        middle = (candles[i]["high"] + candles[i]["low"]) / 2.0
        upper = middle + multiplier * atr[i]
        lower = middle - multiplier * atr[i]

        if i == 0 or direction[i - 1] is None:
            upper_final[i] = upper
            lower_final[i] = lower
            direction[i] = 1
            line[i] = lower
            continue

        previous_close = candles[i - 1]["close"]

        upper_final[i] = (
            upper
            if upper < upper_final[i - 1]
            or previous_close > upper_final[i - 1]
            else upper_final[i - 1]
        )

        lower_final[i] = (
            lower
            if lower > lower_final[i - 1]
            or previous_close < lower_final[i - 1]
            else lower_final[i - 1]
        )

        if direction[i - 1] == 1:
            direction[i] = (
                -1 if candles[i]["close"] < lower_final[i] else 1
            )
        else:
            direction[i] = (
                1 if candles[i]["close"] > upper_final[i] else -1
            )

        line[i] = (
            lower_final[i] if direction[i] == 1 else upper_final[i]
        )

    return direction, line, atr


def make_indicators(candles):
    closes = [x["close"] for x in candles]
    ema20 = ema(closes, 20)
    adx = adx_values(candles, 14)
    st_direction, st_line, atr = supertrend(candles)

    return {
        "ema": ema20,
        "adx": adx,
        "direction": st_direction,
        "supertrend": st_line,
        "atr": atr,
    }


def aggregate_candles(candles, minutes):
    groups = defaultdict(list)

    for candle in candles:
        stamp = candle["time"]

        if minutes == 1440:
            key = stamp.date()
        else:
            elapsed = (
                stamp.hour * 60 + stamp.minute
                - (9 * 60 + 15)
            )

            if elapsed < 0:
                continue

            bucket = elapsed // minutes
            key = (stamp.date(), bucket)

        groups[key].append(candle)

    result = []

    for key in sorted(groups):
        group = sorted(groups[key], key=lambda x: x["time"])

        if minutes == 60 and len(group) != 4:
            continue

        if minutes == 1440 and len(group) < 25:
            continue

        result.append({
            "time": group[0]["time"],
            "end_time": group[-1]["time"] + timedelta(minutes=15),
            "open": group[0]["open"],
            "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group),
            "close": group[-1]["close"],
            "volume": sum(x["volume"] for x in group),
        })

    return result


def session_vwap_and_volume(candles, futures):
    future_map = {x["time"]: x for x in futures}

    vwap = [None] * len(candles)
    volume_ratio = [None] * len(candles)

    cumulative = defaultdict(lambda: [0.0, 0.0])
    volume_history = []

    for i, candle in enumerate(candles):
        future = future_map.get(candle["time"])

        if future is None:
            continue

        day = candle["time"].date()
        typical = (
            future["high"] + future["low"] + future["close"]
        ) / 3.0

        volume = max(0.0, future["volume"])
        cumulative[day][0] += typical * volume
        cumulative[day][1] += volume

        if cumulative[day][1] > 0:
            vwap[i] = (
                cumulative[day][0] / cumulative[day][1]
            )

        if len(volume_history) >= 20:
            average = sum(volume_history[-20:]) / 20.0

            if average > 0:
                volume_ratio[i] = volume / average

        volume_history.append(volume)

    return vwap, volume_ratio, future_map


def build_context(candles):
    hourly = aggregate_candles(candles, 60)
    daily = aggregate_candles(candles, 1440)

    hour_ind = make_indicators(hourly)
    day_ind = make_indicators(daily)
    min_ind = make_indicators(candles)

    hour_ends = [x["end_time"] for x in hourly]
    day_ends = [x["end_time"] for x in daily]

    vwap, volume_ratio, future_map = session_vwap_and_volume(
        candles, CURRENT_FUTURES
    )

    context = []

    for i, candle in enumerate(candles):
        end_time = candle["time"] + timedelta(minutes=15)

        hi = bisect_right(hour_ends, end_time) - 1
        di = bisect_right(day_ends, end_time) - 1

        hour_direction = None
        day_direction = None

        if hi >= 0:
            if (
                hour_ind["direction"][hi] is not None
                and hour_ind["ema"][hi] is not None
            ):
                hour_close = hourly[hi]["close"]
                hour_direction = (
                    1
                    if hour_ind["direction"][hi] == 1
                    and hour_close > hour_ind["ema"][hi]
                    else -1
                    if hour_ind["direction"][hi] == -1
                    and hour_close < hour_ind["ema"][hi]
                    else 0
                )

        if di >= 0:
            if (
                day_ind["direction"][di] is not None
                and day_ind["ema"][di] is not None
            ):
                day_close = daily[di]["close"]
                day_direction = (
                    1
                    if day_ind["direction"][di] == 1
                    and day_close > day_ind["ema"][di]
                    else -1
                    if day_ind["direction"][di] == -1
                    and day_close < day_ind["ema"][di]
                    else 0
                )

        context.append({
            "hour": hour_direction,
            "daily": day_direction,
            "ema": min_ind["ema"][i],
            "adx": min_ind["adx"][i],
            "atr": min_ind["atr"][i],
            "direction": min_ind["direction"][i],
            "vwap": vwap[i],
            "volume_ratio": volume_ratio[i],
        })

    return context, future_map


def make_signal(candles, context, i):
    if i < 1 or i >= len(candles):
        return None

    current = context[i]
    previous = context[i - 1]
    candle = candles[i]

    required = (
        current["ema"],
        current["adx"],
        current["atr"],
        current["direction"],
        current["vwap"],
        current["volume_ratio"],
        previous["ema"],
    )

    if any(x is None for x in required):
        return None

    if current["hour"] is None or current["daily"] is None:
        return None

    if current["adx"] < 20:
        return None

    if current["volume_ratio"] < 1.0:
        return None

    close = candle["close"]
    ema_now = current["ema"]
    ema_before = previous["ema"]
    atr = current["atr"]

    if atr <= 0:
        return None

    bullish = (
        current["daily"] == 1
        and current["hour"] == 1
        and current["direction"] == 1
        and close > current["vwap"]
        and candle["low"] <= ema_now + 0.20 * atr
        and close > ema_now
        and candles[i - 1]["close"] <= ema_before
    )

    bearish = (
        current["daily"] == -1
        and current["hour"] == -1
        and current["direction"] == -1
        and close < current["vwap"]
        and candle["high"] >= ema_now - 0.20 * atr
        and close < ema_now
        and candles[i - 1]["close"] >= ema_before
    )

    if bullish:
        return {
            "signal": "CALL",
            "direction": "BULLISH",
            "entry": close,
            "stop_loss": close - 1.5 * atr,
            "target": close + 3.0 * atr,
            "risk_reward": 2.0,
            "reason": "Daily + 1H + 15M bullish; VWAP, ADX and volume confirmed.",
        }

    if bearish:
        return {
            "signal": "PUT",
            "direction": "BEARISH",
            "entry": close,
            "stop_loss": close + 1.5 * atr,
            "target": close - 3.0 * atr,
            "risk_reward": 2.0,
            "reason": "Daily + 1H + 15M bearish; VWAP, ADX and volume confirmed.",
        }

    return None


def load_data(symbol):
    index_result = get_historical_candles(symbol, "15m")
    futures_result = get_index_futures_candles(symbol, "15m")

    if not isinstance(index_result, dict):
        raise HTTPException(503, "Index candle data unavailable")

    if index_result.get("status") != "SUCCESS":
        raise HTTPException(
            503,
            index_result.get("message", "Index historical data unavailable"),
        )

    if not isinstance(futures_result, dict):
        raise HTTPException(503, "Futures data unavailable")

    if futures_result.get("status") != "SUCCESS":
        raise HTTPException(
            503,
            futures_result.get("message", "Futures volume data unavailable"),
        )

    index_candles = closed_15m_candles(
        clean_candles(index_result.get("candles", []))
    )

    futures_candles = closed_15m_candles(
        clean_candles(futures_result.get("candles", []))
    )

    if len(index_candles) < 150:
        raise HTTPException(
            503,
            "15-minute historical candles are insufficient",
        )

    if not futures_candles:
        raise HTTPException(
            503,
            "Futures volume data is unavailable; signal disabled",
        )

    return index_candles, futures_candles


@router.get("/api/algo/health")
def algo_health():
    return {
        "status": "OK",
        "strategy": STRATEGY_NAME,
        "mode": "PAPER_ONLY",
        "auto_order": False,
        "message": "Separate strategy module is running.",
    }


@router.get("/api/algo/signal")
def algo_signal(
    symbol: str = Query("NIFTY", pattern="^(NIFTY|SENSEX)$")
):
    global CURRENT_FUTURES

    candles, futures = load_data(symbol)
    CURRENT_FUTURES = futures

    context, _ = build_context(candles)
    latest = len(candles) - 1

    signal = make_signal(candles, context, latest)
    current = context[latest]

    if signal is None:
        signal = {
            "signal": "WAIT",
            "direction": "NEUTRAL",
            "entry": None,
            "stop_loss": None,
            "target": None,
            "risk_reward": None,
            "reason": "All timeframe, trend, VWAP, ADX and volume conditions are not confirmed.",
        }

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": STRATEGY_NAME,
        "mode": "PAPER_ONLY",
        "data_label": "PREVIOUS SESSION DATA" if (
            datetime.now(IST).time() >= dt_time(15, 30)
            or datetime.now(IST).time() < dt_time(9, 15)
        ) else "LATEST CLOSED CANDLE",
        "updated_at": candles[-1]["time"].isoformat(),
        "candle_count": len(candles),
        **signal,
        "indicators": {
            "adx_15m": current["adx"],
            "ema20_15m": current["ema"],
            "atr_15m": current["atr"],
            "vwap": current["vwap"],
            "volume_ratio": current["volume_ratio"],
            "daily_direction": current["daily"],
            "hourly_direction": current["hour"],
        },
    }


@router.get("/api/algo/backtest")
def algo_backtest(
    symbol: str = Query("NIFTY", pattern="^(NIFTY|SENSEX)$"),
    lookback_days: int = Query(90, ge=30, le=365),
    cost_points: float = Query(2.0, ge=0, le=100),
):
    global CURRENT_FUTURES

    candles, futures = load_data(symbol)
    CURRENT_FUTURES = futures

    cutoff = datetime.now(IST) - timedelta(days=lookback_days)
    start_index = next(
        (i for i, x in enumerate(candles) if x["time"] >= cutoff),
        len(candles),
    )

    context, _ = build_context(candles)

    trades = []
    i = max(start_index, 1)
    max_hold = 50

    while i < len(candles) - 1:
        signal = make_signal(candles, context, i)

        if signal is None:
            i += 1
            continue

        side = signal["signal"]
        entry = signal["entry"]
        stop = signal["stop_loss"]
        target = signal["target"]

        exit_price = None
        exit_reason = "MAX_HOLD"
        exit_index = min(i + max_hold, len(candles) - 1)

        for j in range(i + 1, exit_index + 1):
            bar = candles[j]

            if side == "CALL":
                hit_stop = bar["low"] <= stop
                hit_target = bar["high"] >= target
            else:
                hit_stop = bar["high"] >= stop
                hit_target = bar["low"] <= target

            # Conservative assumption: if both hit in one candle,
            # assume stop loss happened first.
            if hit_stop:
                exit_price = stop
                exit_reason = "STOP_LOSS"
                exit_index = j
                break

            if hit_target:
                exit_price = target
                exit_reason = "TARGET"
                exit_index = j
                break

        if exit_price is None:
            exit_price = candles[exit_index]["close"]

        gross = (
            exit_price - entry
            if side == "CALL"
            else entry - exit_price
        )

        net = gross - cost_points

        trades.append({
            "side": side,
            "entry_time": candles[i]["time"].isoformat(),
            "exit_time": candles[exit_index]["time"].isoformat(),
            "entry": round(entry, 2),
            "exit": round(exit_price, 2),
            "gross_points": round(gross, 2),
            "net_points": round(net, 2),
            "exit_reason": exit_reason,
        })

        i = exit_index + 1

    wins = [x for x in trades if x["net_points"] > 0]
    losses = [x for x in trades if x["net_points"] <= 0]

    net_points = sum(x["net_points"] for x in trades)
    gross_profit = sum(x["net_points"] for x in wins)
    gross_loss = abs(sum(x["net_points"] for x in losses))

    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0

    for trade in trades:
        equity += trade["net_points"]
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)

    win_rate = (
        len(wins) / len(trades) * 100.0
        if trades else 0.0
    )

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "strategy": STRATEGY_NAME,
        "lookback_days": lookback_days,
        "candles_15m": len(candles),
        "total_trades": len(trades),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate_pct": round(win_rate, 2),
        "gross_profit_points": round(gross_profit, 2),
        "gross_loss_points": round(gross_loss, 2),
        "net_points": round(net_points, 2),
        "max_drawdown_points": round(max_drawdown, 2),
        "cost_points_per_trade": cost_points,
        "average_trade_points": round(
            net_points / len(trades), 2
        ) if trades else 0,
        "trades": trades,
        "important_note": (
            "Underlying index points, not option premium P&L. "
            "Costs are a configurable point deduction, not actual brokerage. "
            "Paper test before live use."
        ),
    }


CURRENT_FUTURES = []
