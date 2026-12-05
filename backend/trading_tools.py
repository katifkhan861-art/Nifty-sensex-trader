
"""Backtesting and theoretical option-premium calculator for NIFTY SENSEX PRO.

Backtest results are underlying-index points, not option P&L.
The premium calculator is a Black-Scholes estimate, not a broker quote
or a trading signal.
"""

from datetime import datetime, timedelta
from math import erf, exp, log, sqrt, isfinite
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from market_data import get_historical_candles

router = APIRouter()
IST = ZoneInfo("Asia/Kolkata")

VALID_SYMBOLS = {"NIFTY", "SENSEX"}
VALID_TF = {"15m", "1h", "1d"}


def _num(value, default=None):
    try:
        number = float(value)
        return number if isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _dt(value):
    if isinstance(value, datetime):
        result = value
    else:
        try:
            if isinstance(value, (int, float)):
                result = datetime.fromtimestamp(value, tz=IST)
            else:
                result = datetime.fromisoformat(
                    str(value).replace("Z", "+00:00")
                )
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    if result.tzinfo is None:
        result = result.replace(tzinfo=IST)

    return result.astimezone(IST)


def _ema(values, period):
    output = [None] * len(values)

    if not values:
        return output

    alpha = 2.0 / (period + 1.0)
    value = values[0]
    output[0] = value

    for index in range(1, len(values)):
        value = alpha * values[index] + (1.0 - alpha) * value
        output[index] = value

    return output


def _indicators(candles):
    n = len(candles)

    close = [_num(c.get("close")) for c in candles]
    high = [_num(c.get("high")) for c in candles]
    low = [_num(c.get("low")) for c in candles]
    volume = [_num(c.get("volume"), 0.0) for c in candles]

    if (
        any(value is None or value <= 0 for value in close)
        or any(value is None for value in high + low)
    ):
        raise ValueError("Historical candles contain invalid OHLC values")

    ema20 = _ema(close, 20)
    ema50 = _ema(close, 50)
    ema12 = _ema(close, 12)
    ema26 = _ema(close, 26)

    macd = [ema12[i] - ema26[i] for i in range(n)]
    macd_signal = _ema(macd, 9)

    gains = [0.0] * n
    losses = [0.0] * n
    true_range = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n

    for i in range(1, n):
        change = close[i] - close[i - 1]
        gains[i] = max(change, 0.0)
        losses[i] = max(-change, 0.0)

        true_range[i] = max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i] - close[i - 1]),
        )

        up_move = high[i] - high[i - 1]
        down_move = low[i - 1] - low[i]

        plus_dm[i] = (
            up_move if up_move > down_move and up_move > 0 else 0.0
        )
        minus_dm[i] = (
            down_move if down_move > up_move and down_move > 0 else 0.0
        )

    def wilder(series, period):
        output = [None] * n

        if n <= period:
            return output

        seed = sum(series[1:period + 1]) / period
        output[period] = seed
        value = seed

        for j in range(period + 1, n):
            value = (value * (period - 1) + series[j]) / period
            output[j] = value

        return output

    avg_gain = wilder(gains, 14)
    avg_loss = wilder(losses, 14)
    rsi = [None] * n

    for i in range(n):
        if avg_gain[i] is None or avg_loss[i] is None:
            continue

        if avg_loss[i] == 0:
            rsi[i] = 100.0
        else:
            relative_strength = avg_gain[i] / avg_loss[i]
            rsi[i] = 100.0 - 100.0 / (1.0 + relative_strength)

    atr = wilder(true_range, 14)
    smooth_plus = wilder(plus_dm, 14)
    smooth_minus = wilder(minus_dm, 14)
    dx = [None] * n

    for i in range(n):
        if (
            atr[i] is None
            or atr[i] <= 0
            or smooth_plus[i] is None
            or smooth_minus[i] is None
        ):
            continue

        pdi = 100.0 * smooth_plus[i] / atr[i]
        mdi = 100.0 * smooth_minus[i] / atr[i]
        denominator = pdi + mdi

        dx[i] = (
            0.0
            if denominator == 0
            else 100.0 * abs(pdi - mdi) / denominator
        )

    adx = [None] * n

    first_valid = next(
        (i for i, value in enumerate(dx) if value is not None),
        None,
    )

    if first_valid is not None:
        seed_end = min(n, first_valid + 14)

        seed_values = [
            value
            for value in dx[first_valid:seed_end]
            if value is not None
        ]

        if len(seed_values) == 14:
            value = sum(seed_values) / 14.0
            adx[seed_end - 1] = value

            for i in range(seed_end, n):
                if dx[i] is not None:
                    value = (value * 13.0 + dx[i]) / 14.0
                    adx[i] = value

    average_volume = [None] * n

    for i in range(19, n):
        average_volume[i] = sum(volume[i - 19:i + 1]) / 20.0

    return {
        "close": close,
        "high": high,
        "low": low,
        "volume": volume,
        "ema20": ema20,
        "ema50": ema50,
        "macd": macd,
        "macd_signal": macd_signal,
        "rsi": rsi,
        "atr": atr,
        "adx": adx,
        "avg_volume": average_volume,
    }


def _signal(indicators, index):
    required = (
        indicators["rsi"][index],
        indicators["atr"][index],
        indicators["adx"][index],
    )

    if any(value is None for value in required):
        return None

    close = indicators["close"][index]

    if (
        close > indicators["ema20"][index] > indicators["ema50"][index]
        and 50 <= indicators["rsi"][index] <= 70
        and indicators["macd"][index] > indicators["macd_signal"][index]
        and indicators["adx"][index] >= 20
    ):
        return "CALL"

    if (
        close < indicators["ema20"][index] < indicators["ema50"][index]
        and 30 <= indicators["rsi"][index] <= 50
        and indicators["macd"][index] < indicators["macd_signal"][index]
        and indicators["adx"][index] >= 20
    ):
        return "PUT"

    return None


@router.get("/api/tools/backtest")
def backtest_api(
    symbol: str = Query("NIFTY"),
    timeframe: str = Query("15m"),
    days: int = Query(90, ge=30, le=90),
):
    symbol = symbol.upper().strip()

    if symbol not in VALID_SYMBOLS:
        raise HTTPException(400, "symbol NIFTY या SENSEX होना चाहिए")

    if timeframe not in VALID_TF:
        raise HTTPException(400, "timeframe 15m, 1h या 1d होना चाहिए")

    try:
        historical = get_historical_candles(symbol, timeframe)

        # Handle the historical-data wrapper returned by market_data.py.
        if isinstance(historical, dict):
            raw = historical.get("candles") or []

            if not raw and historical.get("status") != "SUCCESS":
                detail = historical.get("message") or "No historical candles"
                raise HTTPException(
                    502,
                    "Historical data unavailable: " + str(detail),
                )

        elif isinstance(historical, list):
            raw = historical

        else:
            raise HTTPException(
                502,
                "Historical data returned an unsupported format",
            )

        if not isinstance(raw, list):
            raise HTTPException(
                502,
                "Historical candles are not a list",
            )

        cutoff = datetime.now(IST) - timedelta(days=days)
        now = datetime.now(IST)

        rows = []

        durations = {
            "15m": timedelta(minutes=15),
            "1h": timedelta(hours=1),
        }

        for candle in raw:
            if not isinstance(candle, dict):
                continue

            stamp = _dt(candle.get("time"))

            if stamp is None or stamp < cutoff or stamp > now:
                continue

            session_close = stamp.replace(
                hour=15,
                minute=30,
                second=0,
                microsecond=0,
            )

            if timeframe == "1d":
                candle_end = session_close
            else:
                candle_end = min(
                    stamp + durations[timeframe],
                    session_close,
                )

            if candle_end <= now:
                rows.append((stamp, candle))

        rows.sort(key=lambda item: item[0])
        candles = [item[1] for item in rows]

        if len(candles) < 100:
            raise HTTPException(
                502,
                "Backtest के लिए पर्याप्त historical candles नहीं: "
                + str(len(candles)),
            )

        indicators = _indicators(candles)

        trades = []
        equity = 0.0
        peak = 0.0
        max_drawdown = 0.0

        i = 60

        while i < len(candles) - 2:
            side = _signal(indicators, i)

            if not side:
                i += 1
                continue

            entry_index = i + 1

            entry = _num(
                candles[entry_index].get("open"),
                indicators["close"][entry_index],
            )

            atr_value = indicators["atr"][i]

            if entry is None or atr_value is None or atr_value <= 0:
                i += 1
                continue

            risk = 1.5 * atr_value

            stop = (
                entry - risk
                if side == "CALL"
                else entry + risk
            )

            target = (
                entry + 2.0 * risk
                if side == "CALL"
                else entry - 2.0 * risk
            )

            exit_index = len(candles) - 1
            exit_price = indicators["close"][-1]
            reason = "DATA_END"

            for j in range(entry_index, len(candles)):
                high_value = indicators["high"][j]
                low_value = indicators["low"][j]
                close_value = indicators["close"][j]

                if side == "CALL":
                    hit_stop = low_value <= stop
                    hit_target = high_value >= target
                else:
                    hit_stop = high_value >= stop
                    hit_target = low_value <= target

                # Conservative assumption: stop is hit first
                # if stop and target are both touched in one candle.
                if hit_stop:
                    exit_index = j
                    exit_price = stop
                    reason = "STOP_LOSS"
                    break

                if hit_target:
                    exit_index = j
                    exit_price = target
                    reason = "TARGET"
                    break

                opposite = _signal(indicators, j)

                if opposite and opposite != side and j > entry_index:
                    exit_index = j
                    exit_price = close_value
                    reason = "OPPOSITE_SIGNAL"
                    break

            points = (
                exit_price - entry
                if side == "CALL"
                else entry - exit_price
            )

            points = round(points, 2)
            equity += points
            peak = max(peak, equity)
            max_drawdown = max(max_drawdown, peak - equity)

            entry_time = _dt(candles[entry_index].get("time"))
            exit_time = _dt(candles[exit_index].get("time"))

            trades.append({
                "side": side,
                "entry_time": (
                    entry_time.isoformat() if entry_time else None
                ),
                "exit_time": (
                    exit_time.isoformat() if exit_time else None
                ),
                "entry": round(entry, 2),
                "exit": round(exit_price, 2),
                "stop_loss": round(stop, 2),
                "target": round(target, 2),
                "points": points,
                "exit_reason": reason,
            })

            i = max(exit_index + 1, i + 1)

        wins = [
            trade for trade in trades
            if trade["points"] > 0
        ]

        losses = [
            trade for trade in trades
            if trade["points"] < 0
        ]

        gross_profit = sum(trade["points"] for trade in wins)
        gross_loss = abs(sum(trade["points"] for trade in losses))

        first_time = _dt(candles[0].get("time"))
        last_time = _dt(candles[-1].get("time"))

        return {
            "status": "SUCCESS",
            "symbol": symbol,
            "timeframe": timeframe,
            "lookback_days": days,
            "candles_used": len(candles),
            "from": first_time.isoformat() if first_time else None,
            "to": last_time.isoformat() if last_time else None,
            "total_trades": len(trades),
            "winning_trades": len(wins),
            "losing_trades": len(losses),
            "win_rate_pct": (
                round(100.0 * len(wins) / len(trades), 2)
                if trades else 0.0
            ),
            "net_points": round(equity, 2),
            "gross_profit_points": round(gross_profit, 2),
            "gross_loss_points": round(gross_loss, 2),
            "profit_factor": (
                round(gross_profit / gross_loss, 2)
                if gross_loss
                else (None if not gross_profit else "INF")
            ),
            "max_drawdown_points": round(max_drawdown, 2),
            "recent_trades": trades[-20:][::-1],
            "strategy": (
                "EMA20/EMA50 + RSI14 + MACD + ADX>=20; "
                "entry next candle open; ATR(14) stop 1.5x; "
                "target 2R; same-candle SL/TP assumes stop first"
            ),
            "data_source": "Angel One historical underlying index candles",
            "data_label": "HISTORICAL BACKTEST - NOT LIVE",
            "pnl_unit": (
                "INDEX POINTS ONLY; not option premium or rupee P&L"
            ),
            "trading_signal_allowed": False,
            "note": (
                "Historical simulation excludes brokerage, taxes, "
                "slippage, option IV/theta and gap-fill modelling. "
                "Past results do not predict future performance."
            ),
            "updated_at": datetime.now(IST).isoformat(),
        }

    except HTTPException:
        raise

    except Exception as exc:
        raise HTTPException(
            502,
            "Backtest failed: " + str(exc),
        )


def _norm_cdf(value):
    return 0.5 * (1.0 + erf(value / sqrt(2.0)))


@router.get("/api/tools/premium")
def option_premium_api(
    spot: float = Query(..., gt=0),
    strike: float = Query(..., gt=0),
    option_type: str = Query("CE"),
    iv: float = Query(
        ...,
        gt=0,
        le=500,
        description="Implied volatility in percent",
    ),
    days_to_expiry: float = Query(..., gt=0, le=730),
    rate: float = Query(
        6.5,
        ge=0,
        le=30,
        description="Annual risk-free rate in percent",
    ),
    lot_size: int = Query(1, ge=1, le=10000),
    quantity_lots: int = Query(1, ge=1, le=1000),
    stop_loss_pct: float = Query(20, gt=0, le=90),
    target_rr: float = Query(2, gt=0.1, le=10),
):
    kind = option_type.upper().strip()

    if kind not in ("CE", "PE"):
        raise HTTPException(
            400,
            "option_type CE या PE होना चाहिए",
        )

    t = days_to_expiry / 365.0
    sigma = iv / 100.0
    rate_decimal = rate / 100.0
    root_t = sqrt(t)

    d1 = (
        log(spot / strike)
        + (rate_decimal + 0.5 * sigma * sigma) * t
    ) / (sigma * root_t)

    d2 = d1 - sigma * root_t
    discounted_strike = strike * exp(-rate_decimal * t)

    if kind == "CE":
        premium = (
            spot * _norm_cdf(d1)
            - discounted_strike * _norm_cdf(d2)
        )

        delta = _norm_cdf(d1)
        breakeven = strike + premium

    else:
        premium = (
            discounted_strike * _norm_cdf(-d2)
            - spot * _norm_cdf(-d1)
        )

        delta = _norm_cdf(d1) - 1.0
        breakeven = strike - premium

    premium = max(0.0, premium)

    normal_density = exp(-0.5 * d1 * d1) / sqrt(
        2.0 * 3.141592653589793
    )

    gamma = normal_density / (spot * sigma * root_t)

    vega_per_1pct = (
        spot * normal_density * root_t / 100.0
    )

    theta_annual = -(
        spot * normal_density * sigma / (2.0 * root_t)
    )

    if kind == "CE":
        theta_annual -= (
            rate_decimal
            * discounted_strike
            * _norm_cdf(d2)
        )
    else:
        theta_annual += (
            rate_decimal
            * discounted_strike
            * _norm_cdf(-d2)
        )

    theta_daily = theta_annual / 365.0

    quantity = lot_size * quantity_lots

    stop_loss = premium * (1.0 - stop_loss_pct / 100.0)

    target = premium + (premium - stop_loss) * target_rr

    return {
        "status": "MODEL_ESTIMATE",
        "option_type": kind,
        "spot": spot,
        "strike": strike,
        "iv_pct": iv,
        "days_to_expiry": days_to_expiry,
        "risk_free_rate_pct": rate,
        "theoretical_premium": round(premium, 2),
        "premium_stop_loss": round(stop_loss, 2),
        "premium_target": round(target, 2),
        "stop_loss_pct": stop_loss_pct,
        "target_risk_reward": target_rr,
        "break_even_at_expiry": round(breakeven, 2),
        "delta": round(delta, 4),
        "gamma": round(gamma, 6),
        "theta_per_day_estimate": round(theta_daily, 4),
        "vega_per_1_iv_point": round(vega_per_1pct, 4),
        "lot_size": lot_size,
        "quantity_lots": quantity_lots,
        "total_quantity": quantity,
        "estimated_entry_value": round(premium * quantity, 2),
        "estimated_max_loss_to_sl": round(
            (premium - stop_loss) * quantity,
            2,
        ),
        "estimated_target_value": round(target * quantity, 2),
        "pricing_model": (
            "Black-Scholes European option model; zero dividend yield"
        ),
        "live": False,
        "trading_signal_allowed": False,
        "note": (
            "यह theoretical estimate है, Angel One का live/historical "
            "premium नहीं। Actual premium IV, bid-ask spread, liquidity, "
            "volatility skew, dividends, charges और market conditions से "
            "अलग हो सकता है। इसे अकेले trade entry न मानें।"
        ),
        "updated_at": datetime.now(IST).isoformat(),
    }
