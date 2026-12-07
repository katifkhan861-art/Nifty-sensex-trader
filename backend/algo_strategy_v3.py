
"""
NIFTY SENSEX PRO - ALGO STRATEGY V3
15m Entry + 1H Confirmation + Daily Trend
PAPER ONLY - NO BROKER ORDERS

Routes:
GET /api/algo/v3/health
GET /api/algo/v3/signal?symbol=NIFTY
GET /api/algo/v3/backtest?symbol=NIFTY&lookback_days=90
GET /api/algo/v3/optimize?symbol=NIFTY&lookback_days=90
"""

from datetime import datetime, timedelta, time as dt_time
from zoneinfo import ZoneInfo
from fastapi import APIRouter, HTTPException, Query
from market_data import get_historical_candles, get_index_futures_candles

router = APIRouter()
IST = ZoneInfo("Asia/Kolkata")

CONFIG = {
    "NIFTY": {
        "adx_min": 18.0,
        "volume_ratio_min": 1.05,
        "st_period": 10,
        "st_multiplier": 3.0,
        "ema_period": 20,
        "atr_period": 14,
        "sl_atr": 1.5,
        "target_atr": 2.5,
        "max_hold_bars": 26,
        "pullback_atr": 0.60,
    },
    "SENSEX": {
        "adx_min": 18.0,
        "volume_ratio_min": 1.03,
        "st_period": 10,
        "st_multiplier": 3.0,
        "ema_period": 20,
        "atr_period": 14,
        "sl_atr": 1.6,
        "target_atr": 2.6,
        "max_hold_bars": 26,
        "pullback_atr": 0.65,
    },
}


def _number(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_time(value):
    if isinstance(value, datetime):
        t = value
    elif isinstance(value, (int, float)):
        t = datetime.fromtimestamp(value, IST)
    else:
        s = str(value).replace("Z", "+00:00")
        try:
            t = datetime.fromisoformat(s)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                        "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
                try:
                    t = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None

    if t.tzinfo is None:
        return t.replace(tzinfo=IST)
    return t.astimezone(IST)


def _clean_candles(raw):
    result = []
    if not isinstance(raw, (list, tuple)):
        return result

    for c in raw:
        try:
            if isinstance(c, dict):
                stamp = (c.get("time") or c.get("timestamp")
                         or c.get("datetime") or c.get("date"))
                o = c.get("open")
                h = c.get("high")
                l = c.get("low")
                close = c.get("close")
                volume = c.get("volume", 0)
            else:
                # Angel candle format:
                # [timestamp, open, high, low, close, volume]
                stamp, o, h, l, close = c[:5]
                volume = c[5] if len(c) > 5 else 0

            t = _parse_time(stamp)
            if t is None:
                continue

            bar = {
                "time": t,
                "open": _number(o),
                "high": _number(h),
                "low": _number(l),
                "close": _number(close),
                "volume": _number(volume),
            }
            if bar["close"] > 0 and bar["high"] >= bar["low"]:
                result.append(bar)
        except (TypeError, ValueError, IndexError):
            continue

    result.sort(key=lambda x: x["time"])
    unique = {}
    for c in result:
        unique[c["time"]] = c
    return list(unique.values())



def _fetch(symbol, timeframe="15m", futures=False):
    try:
        if futures:
            raw = get_index_futures_candles(
                symbol, timeframe=timeframe
            )
        else:
            raw = get_historical_candles(
                symbol, timeframe=timeframe
            )

        # API response may be a list or a dictionary.
        # Extract the actual candle list from common response formats.
        for _ in range(4):
            if isinstance(raw, (list, tuple)):
                return _clean_candles(raw)

            if not isinstance(raw, dict):
                return []

            if raw.get("status") in (
                "ERROR", "FAILED", "FAILURE"
            ):
                return []

            if "candles" in raw:
                raw = raw["candles"]
            elif "data" in raw:
                raw = raw["data"]
            elif "results" in raw:
                raw = raw["results"]
            else:
                return []

        return _clean_candles(raw)

    except Exception as exc:
        print(f"ALGO V3 FETCH ERROR [{symbol} {timeframe}]: {exc}")
        return []



def _ema(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out

    seed = sum(values[:period]) / period
    out[period - 1] = seed
    alpha = 2.0 / (period + 1.0)

    for i in range(period, len(values)):
        out[i] = values[i] * alpha + out[i - 1] * (1 - alpha)
    return out


def _true_ranges(candles):
    tr = []
    plus_dm = []
    minus_dm = []

    for i, c in enumerate(candles):
        if i == 0:
            tr.append(c["high"] - c["low"])
            plus_dm.append(0.0)
            minus_dm.append(0.0)
            continue

        prev = candles[i - 1]
        tr.append(max(
            c["high"] - c["low"],
            abs(c["high"] - prev["close"]),
            abs(c["low"] - prev["close"]),
        ))

        up = c["high"] - prev["high"]
        down = prev["low"] - c["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)

    return tr, plus_dm, minus_dm


def _wilder(values, period):
    out = [None] * len(values)
    if len(values) <= period:
        return out

    total = sum(values[1:period + 1])
    out[period] = total

    for i in range(period + 1, len(values)):
        total = total - total / period + values[i]
        out[i] = total

    return out


def _indicators(candles, cfg):
    n = len(candles)
    closes = [c["close"] for c in candles]
    tr, pdm, mdm = _true_ranges(candles)
    period = cfg["atr_period"]

    atr_sum = _wilder(tr, period)
    atr = [
        (x / period if x is not None else None)
        for x in atr_sum
    ]

    p_sum = _wilder(pdm, period)
    m_sum = _wilder(mdm, period)
    dx = [None] * n

    for i in range(n):
        if atr_sum[i] and atr_sum[i] > 0:
            pdi = 100 * p_sum[i] / atr_sum[i]
            mdi = 100 * m_sum[i] / atr_sum[i]
            denom = pdi + mdi
            if denom > 0:
                dx[i] = 100 * abs(pdi - mdi) / denom

    adx = [None] * n
    first = 2 * period - 1
    if n > first:
        initial = [
            dx[j] for j in range(period, first + 1)
            if dx[j] is not None
        ]
        if len(initial) == period:
            adx[first] = sum(initial) / period
            for i in range(first + 1, n):
                if dx[i] is not None:
                    adx[i] = (
                        adx[i - 1] * (period - 1) + dx[i]
                    ) / period

    ema = _ema(closes, cfg["ema_period"])

    # Supertrend
    st_period = cfg["st_period"]
    st_mult = cfg["st_multiplier"]
    upper = [None] * n
    lower = [None] * n
    st = [None] * n
    direction = [None] * n

    for i in range(n):
        if atr[i] is None:
            continue

        mid = (candles[i]["high"] + candles[i]["low"]) / 2
        basic_upper = mid + st_mult * atr[i]
        basic_lower = mid - st_mult * atr[i]

        if i == 0 or upper[i - 1] is None:
            upper[i] = basic_upper
            lower[i] = basic_lower
            direction[i] = 1
            st[i] = lower[i]
            continue

        prev_close = closes[i - 1]
        upper[i] = (
            basic_upper if basic_upper < upper[i - 1]
            or prev_close > upper[i - 1] else upper[i - 1]
        )
        lower[i] = (
            basic_lower if basic_lower > lower[i - 1]
            or prev_close < lower[i - 1] else lower[i - 1]
        )

        if direction[i - 1] == -1:
            direction[i] = (
                1 if closes[i] > upper[i] else -1
            )
        else:
            direction[i] = (
                -1 if closes[i] < lower[i] else 1
            )

        st[i] = lower[i] if direction[i] == 1 else upper[i]

    return {
        "atr": atr,
        "adx": adx,
        "ema": ema,
        "supertrend": st,
        "direction": direction,
    }


def _aggregate(candles, bars_per_group):
    """Build only complete, correctly spaced HTF candles."""
    groups = {}
    for c in candles:
        t = c["time"]
        if t.weekday() >= 5:
            continue

        minutes = t.hour * 60 + t.minute - (9 * 60 + 15)
        if minutes < 0 or minutes >= 375:
            continue

        slot = minutes // 15
        if bars_per_group == 4:
            key = (t.date(), slot // 4)
        else:
            key = t.date()

        groups.setdefault(key, []).append(c)

    output = []
    for key in sorted(groups):
        group = sorted(groups[key], key=lambda x: x["time"])
        if len(group) != bars_per_group:
            continue

        # Verify 15-minute continuity.
        valid = True
        for a, b in zip(group, group[1:]):
            if (b["time"] - a["time"]).total_seconds() != 900:
                valid = False
                break
        if not valid:
            continue

        output.append({
            "time": group[-1]["time"],
            "open": group[0]["open"],
            "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group),
            "close": group[-1]["close"],
            "volume": sum(x["volume"] for x in group),
        })

    return output


def _trend(candles, cfg):
    if len(candles) < 45:
        return "UNAVAILABLE"

    ind = _indicators(candles, cfg)
    i = len(candles) - 1

    if ind["ema"][i] is None or ind["direction"][i] is None:
        return "UNAVAILABLE"

    close = candles[i]["close"]
    if close > ind["ema"][i] and ind["direction"][i] == 1:
        return "CALL"
    if close < ind["ema"][i] and ind["direction"][i] == -1:
        return "PUT"
    return "NEUTRAL"


def _volume_ratio(futures, index):
    if index < 20:
        return None

    current = futures[index]["volume"]
    previous = [
        futures[j]["volume"]
        for j in range(index - 20, index)
        if futures[j]["volume"] > 0
    ]
    if not previous:
        return None

    avg = sum(previous) / len(previous)
    return current / avg if avg > 0 else None


def _futures_vwap(futures, index):
    """Session VWAP using futures candles and futures volume."""
    day = futures[index]["time"].date()
    pv = 0.0
    vol = 0.0

    for j in range(index + 1):
        c = futures[j]
        if c["time"].date() != day:
            continue
        v = c["volume"]
        if v <= 0:
            continue
        typical = (c["high"] + c["low"] + c["close"]) / 3
        pv += typical * v
        vol += v

    return pv / vol if vol else None


def _build_signal(index_candles, futures, cfg, h1, daily):
    if len(index_candles) < 60 or len(futures) < 25:
        return {"signal": "WAIT", "reason": "Not enough candles"}

    # Match each index candle to the futures candle at same timestamp.
    f_map = {c["time"]: c for c in futures}
    matched = []
    for c in index_candles:
        f = f_map.get(c["time"])
        if f:
            matched.append((c, f))

    if len(matched) < 60:
        return {
            "signal": "WAIT",
            "reason": "Index and futures candles could not be matched",
        }

    index_candles = [x[0] for x in matched]
    futures = [x[1] for x in matched]

    ind = _indicators(index_candles, cfg)
    i = len(index_candles) - 1
    c = index_candles[i]
    f = futures[i]

    if any(ind[k][i] is None for k in ("atr", "adx", "ema", "direction")):
        return {"signal": "WAIT", "reason": "Indicators not ready"}

    atr = ind["atr"][i]
    adx = ind["adx"][i]
    ema = ind["ema"][i]
    direction = ind["direction"][i]
    vol_ratio = _volume_ratio(futures, i)
    vwap = _futures_vwap(futures, i)

    if h1 != daily or h1 not in ("CALL", "PUT"):
        return {
            "signal": "WAIT",
            "reason": "1H and Daily trend are not aligned",
            "trend_1h": h1,
            "trend_daily": daily,
        }

    side = h1
    if adx < cfg["adx_min"]:
        return {"signal": "WAIT", "reason": "ADX trend strength too low",
                "adx": round(adx, 2), "trend_1h": h1,
                "trend_daily": daily}

    if vol_ratio is None or vol_ratio < cfg["volume_ratio_min"]:
        return {"signal": "WAIT", "reason": "Futures volume confirmation missing",
                "volume_ratio": vol_ratio, "trend_1h": h1,
                "trend_daily": daily}

    # Pullback zone: price should be near EMA, not excessively extended.
    distance = abs(c["close"] - ema)
    if distance > cfg["pullback_atr"] * atr:
        return {"signal": "WAIT", "reason": "Price is outside EMA pullback zone",
                "trend_1h": h1, "trend_daily": daily,
                "distance_from_ema": round(distance, 2)}

    if side == "CALL":
        confirmed = (
            direction == 1 and c["close"] > ema
            and f["close"] > vwap
        )
    else:
        confirmed = (
            direction == -1 and c["close"] < ema
            and f["close"] < vwap
        )

    if not confirmed:
        return {"signal": "WAIT", "reason": "15m entry confirmation missing",
                "trend_1h": h1, "trend_daily": daily}

    entry = c["close"]
    risk = cfg["sl_atr"] * atr
    reward = cfg["target_atr"] * atr

    if side == "CALL":
        sl, target = entry - risk, entry + reward
    else:
        sl, target = entry + risk, entry - reward

    return {
        "signal": side,
        "reason": "15m + 1H + Daily + futures confirmation aligned",
        "candle_time": c["time"].isoformat(),
        "entry_price": round(entry, 2),
        "stop_loss": round(sl, 2),
        "target": round(target, 2),
        "atr": round(atr, 2),
        "adx": round(adx, 2),
        "volume_ratio": round(vol_ratio, 2),
        "futures_vwap": round(vwap, 2) if vwap else None,
        "trend_1h": h1,
        "trend_daily": daily,
        "risk_reward": round(cfg["target_atr"] / cfg["sl_atr"], 2),
    }


def _prepare(symbol, lookback_days):
    cfg = dict(CONFIG[symbol])

    index = _fetch(symbol, "15m", False)
    futures = _fetch(symbol, "15m", True)

    now = datetime.now(IST)

    # Extra 75 days are only for indicator and HTF warmup.
    evaluation_start = now - timedelta(days=lookback_days)
    warmup_start = evaluation_start - timedelta(days=75)

    # Keep warmup candles plus requested evaluation period.
    index = [
        c for c in index
        if warmup_start <= c["time"]
    ]
    futures = [
        c for c in futures
        if warmup_start <= c["time"]
    ]

    # Exclude currently forming 15-minute candles.
    index = [
        c for c in index
        if c["time"] + timedelta(minutes=15) <= now
    ]
    futures = [
        c for c in futures
        if c["time"] + timedelta(minutes=15) <= now
    ]

    # Build higher timeframes using completed 15m candles.
    hourly = _aggregate(index, 4)
    daily = _aggregate(index, 25)

    return (
        cfg,
        index,
        futures,
        hourly,
        daily,
        evaluation_start,
    )


def _latest_htf_trend(htf, signal_time, cfg):
    completed = [
        c for c in htf if c["time"] <= signal_time
    ]
    return _trend(completed, cfg)


def _backtest(index, futures, hourly, daily, cfg):
    f_map = {c["time"]: c for c in futures}
    matched = [
        (c, f_map[c["time"]])
        for c in index if c["time"] in f_map
    ]
    if len(matched) < 100:
        return {"status": "INSUFFICIENT_DATA", "matched_candles": len(matched)}

    index = [x[0] for x in matched]
    futures = [x[1] for x in matched]
    ind = _indicators(index, cfg)

    trades = []
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    i = 60

    while i < len(index) - 1:
        c = index[i]
        h1 = _latest_htf_trend(hourly, c["time"], cfg)
        d1 = _latest_htf_trend(daily, c["time"], cfg)

        if h1 != d1 or h1 not in ("CALL", "PUT"):
            i += 1
            continue

        # Evaluate signal on this completed candle.
        signal = _build_signal(
            index[:i + 1], futures[:i + 1], cfg, h1, d1
        )
        if signal.get("signal") not in ("CALL", "PUT"):
            i += 1
            continue

        side = signal["signal"]
        entry_i = i + 1
        entry = index[entry_i]["open"]
        atr = ind["atr"][i]
        if atr is None:
            i += 1
            continue

        risk = cfg["sl_atr"] * atr
        reward = cfg["target_atr"] * atr
        if side == "CALL":
            sl, target = entry - risk, entry + reward
        else:
            sl, target = entry + risk, entry - reward

        exit_price = None
        exit_reason = "MAX_HOLD"
        exit_i = min(
            len(index) - 1,
            entry_i + cfg["max_hold_bars"] - 1
        )

        for j in range(entry_i, exit_i + 1):
            bar = index[j]
            if side == "CALL":
                if bar["open"] <= sl:
                    exit_price, exit_reason = bar["open"], "GAP_SL"
                    exit_i = j
                    break
                if bar["open"] >= target:
                    exit_price, exit_reason = target, "TARGET"
                    exit_i = j
                    break
                # Conservative assumption: stop checked before target.
                if bar["low"] <= sl:
                    exit_price, exit_reason = sl, "SL"
                    exit_i = j
                    break
                if bar["high"] >= target:
                    exit_price, exit_reason = target, "TARGET"
                    exit_i = j
                    break
            else:
                if bar["open"] >= sl:
                    exit_price, exit_reason = bar["open"], "GAP_SL"
                    exit_i = j
                    break
                if bar["open"] <= target:
                    exit_price, exit_reason = target, "TARGET"
                    exit_i = j
                    break
                if bar["high"] >= sl:
                    exit_price, exit_reason = sl, "SL"
                    exit_i = j
                    break
                if bar["low"] <= target:
                    exit_price, exit_reason = target, "TARGET"
                    exit_i = j
                    break

        if exit_price is None:
            exit_price = index[exit_i]["close"]

        gross = (
            exit_price - entry if side == "CALL"
            else entry - exit_price
        )
        equity += gross
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

        trades.append({
            "side": side,
            "entry_time": index[entry_i]["time"].isoformat(),
            "exit_time": index[exit_i]["time"].isoformat(),
            "entry": round(entry, 2),
            "exit": round(exit_price, 2),
            "points": round(gross, 2),
            "exit_reason": exit_reason,
        })
        i = exit_i + 1

    wins = [t["points"] for t in trades if t["points"] > 0]
    losses = [t["points"] for t in trades if t["points"] < 0]
    total = len(trades)
    gp = sum(wins)
    gl = abs(sum(losses))
    net = sum(t["points"] for t in trades)

    return {
        "status": "SUCCESS",
        "candles_15m": len(index),
        "trades": total,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / total * 100, 2) if total else 0,
        "gross_profit_points": round(gp, 2),
        "gross_loss_points": round(gl, 2),
        "net_points": round(net, 2),
        "profit_factor": round(gp / gl, 3) if gl else (999 if gp else 0),
        "average_win": round(gp / len(wins), 2) if wins else 0,
        "average_loss": round(gl / len(losses), 2) if losses else 0,
        "expectancy_points": round(net / total, 2) if total else 0,
        "max_drawdown_points": round(max_dd, 2),
        "exit_reasons": {
            reason: sum(1 for t in trades if t["exit_reason"] == reason)
            for reason in ("TARGET", "SL", "GAP_SL", "MAX_HOLD")
        },
        "trades_detail": trades,
        "note": "Underlying index points only; options premium P&L, charges and slippage are not included.",
    }


@router.get("/api/algo/v3/health")
def algo_v3_health():
    return {
        "status": "OK",
        "strategy": "Algo V3",
        "mode": "PAPER_ONLY",
        "timeframes": ["15m", "1h", "daily"],
        "broker_orders": False,
    }


@router.get("/api/algo/v3/signal")
def algo_v3_signal(
    symbol: str = Query("NIFTY", pattern="^(NIFTY|SENSEX)$")
):
    try:
        cfg, index, futures, hourly, daily = _prepare(symbol, 100)
        if len(index) < 60:
            raise HTTPException(503, "Not enough 15m market candles")

        # Use the latest completed 15m candle only.
        latest = index[-1]
        h1 = _latest_htf_trend(hourly, latest["time"], cfg)
        d1 = _latest_htf_trend(daily, latest["time"], cfg)

        result = _build_signal(index, futures, cfg, h1, d1)
        result.update({
            "status": "SUCCESS",
            "symbol": symbol,
            "strategy": "Algo V3",
            "mode": "PAPER_ONLY",
            "trend_1h": h1,
            "trend_daily": d1,
            "data_label": (
                "PREVIOUS SESSION DATA"
                if datetime.now(IST).time() < dt_time(9, 15)
                or datetime.now(IST).time() > dt_time(15, 30)
                else "LATEST COMPLETED CANDLE"
            ),
            "broker_orders": False,
        })
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"Algo V3 signal error: {str(exc)}")


@router.get("/api/algo/v3/backtest")
def algo_v3_backtest(
    symbol: str = Query("NIFTY", pattern="^(NIFTY|SENSEX)$"),
    lookback_days: int = Query(90, ge=30, le=365),
):
    try:
        cfg, index, futures, hourly, daily = _prepare(
            symbol, lookback_days
        )
        result = _backtest(index, futures, hourly, daily, cfg)
        result.update({
            "symbol": symbol,
            "strategy": "Algo V3",
            "lookback_days": lookback_days,
            "mode": "PAPER_ONLY",
            "broker_orders": False,
            "parameters": cfg,
        })
        return result
    except Exception as exc:
        raise HTTPException(500, f"Algo V3 backtest error: {str(exc)}")


@router.get("/api/algo/v3/optimize")
def algo_v3_optimize(
    symbol: str = Query("NIFTY", pattern="^(NIFTY|SENSEX)$"),
    lookback_days: int = Query(90, ge=60, le=365),
):
    """
    Chronological split:
    first 65% = training, last 35% = holdout.
    If training has too few trades, keep baseline parameters.
    """
    try:
        cfg, index, futures, hourly, daily = _prepare(
            symbol, lookback_days
        )
        if len(index) < 300:
            return {
                "status": "INSUFFICIENT_DATA",
                "message": "Optimization needs more 15m candles.",
                "symbol": symbol,
            }

        split = int(len(index) * 0.65)
        train_index = index[:split]
        train_times = {c["time"] for c in train_index}
        train_futures = [
            c for c in futures if c["time"] in train_times
        ]
        train_hourly = [
            c for c in hourly if c["time"] <= train_index[-1]["time"]
        ]
        train_daily = [
            c for c in daily if c["time"] <= train_index[-1]["time"]
        ]

        candidates = []
        for adx_min in (16.0, 18.0, 20.0):
            for vol_min in (1.0, 1.05, 1.10):
                test_cfg = dict(cfg)
                test_cfg["adx_min"] = adx_min
                test_cfg["volume_ratio_min"] = vol_min
                result = _backtest(
                    train_index, train_futures,
                    train_hourly, train_daily, test_cfg
                )
                candidates.append({
                    "adx_min": adx_min,
                    "volume_ratio_min": vol_min,
                    "trades": result.get("trades", 0),
                    "net_points": result.get("net_points", 0),
                    "profit_factor": result.get("profit_factor", 0),
                    "max_drawdown_points": result.get(
                        "max_drawdown_points", 0
                    ),
                })

        eligible = [x for x in candidates if x["trades"] >= 5]
        if not eligible:
            chosen = dict(cfg)
            training_note = (
                "Training trades fewer than 5; baseline parameters retained."
            )
        else:
            best = max(
                eligible,
                key=lambda x: (
                    x["net_points"] - 0.5 * x["max_drawdown_points"]
                )
            )
            chosen = dict(cfg)
            chosen["adx_min"] = best["adx_min"]
            chosen["volume_ratio_min"] = best["volume_ratio_min"]
            training_note = "Selected on training data only."

        hold_index = index[split:]
        hold_times = {c["time"] for c in hold_index}
        hold_futures = [
            c for c in futures if c["time"] in hold_times
        ]
        hold_hourly = [
            c for c in hourly if c["time"] <= hold_index[-1]["time"]
        ]
        hold_daily = [
            c for c in daily if c["time"] <= hold_index[-1]["time"]
        ]

        holdout = _backtest(
            hold_index, hold_futures,
            hold_hourly, hold_daily, chosen
        )

        return {
            "status": "SUCCESS",
            "symbol": symbol,
            "strategy": "Algo V3",
            "lookback_days": lookback_days,
            "training_candles": len(train_index),
            "holdout_candles": len(hold_index),
            "split": "65% training / 35% holdout",
            "training_note": training_note,
            "selected_parameters": chosen,
            "holdout_result": holdout,
            "candidates": candidates,
            "warning": "Holdout is historical paper testing, not a guarantee of future performance.",
        }
    except Exception as exc:
        raise HTTPException(500, f"Algo V3 optimize error: {str(exc)}")
