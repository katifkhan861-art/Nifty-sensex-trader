"""Backtesting and theoretical option-premium calculator for NIFTY SENSEX PRO.

All backtest results are underlying-index points, not option P&L. The premium
calculator is a Black-Scholes estimate, not a broker quote or trading signal.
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
        x = float(value)
        return x if isfinite(x) else default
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
    out = [None] * len(values)

    if not values:
        return out

    alpha = 2.0 / (period + 1.0)
    value = values[0]
    out[0] = value

    for i in range(1, len(values)):
        value = alpha * values[i] + (1.0 - alpha) * value
        out[i] = value

    return out

def _indicators(candles):
    n = len(candles)
close = [_num(c.get("close")) for c in candles]
high = [_num(c.get("high")) for c in candles]
low = [_num(c.get("low")) for c in candles]
volume = [_num(c.get("volume"), 0.0) for c in candles]
if any(v is None or v <= 0 for v in close) or any(v is None for v in high + low):
raise ValueError("Historical candles contain invalid OHLC values")

ema20, ema50 = _ema(close, 20), _ema(close, 50)  
ema12, ema26 = _ema(close, 12), _ema(close, 26)  
macd = [ema12[i] - ema26[i] for i in range(n)]  
macd_signal = _ema(macd, 9)  

gains = [0.0] * n  
losses = [0.0] * n  
tr = [0.0] * n  
plus_dm = [0.0] * n  
minus_dm = [0.0] * n  
for i in range(1, n):  
    change = close[i] - close[i - 1]  
    gains[i] = max(change, 0.0)  
    losses[i] = max(-change, 0.0)  
    tr[i] = max(high[i] - low[i], abs(high[i] - close[i-1]), abs(low[i] - close[i-1]))  
    up = high[i] - high[i-1]  
    down = low[i-1] - low[i]  
    plus_dm[i] = up if up > down and up > 0 else 0.0  
    minus_dm[i] = down if down > up and down > 0 else 0.0  

def wilder(series, period):  
    out = [None] * n  
    if n <= period:  
        return out  
    seed = sum(series[1:period+1]) / period  
    out[period] = seed  
    value = seed  
    for j in range(period + 1, n):  
        value = (value * (period - 1) + series[j]) / period  
        out[j] = value  
    return out  

avg_gain, avg_loss = wilder(gains, 14), wilder(losses, 14)  
rsi = [None] * n  
for i in range(n):  
    if avg_gain[i] is None or avg_loss[i] is None:  
        continue  
    if avg_loss[i] == 0:  
        rsi[i] = 100.0  
    else:  
        rs = avg_gain[i] / avg_loss[i]  
        rsi[i] = 100.0 - 100.0 / (1.0 + rs)  

atr = wilder(tr, 14)  
smooth_plus, smooth_minus = wilder(plus_dm, 14), wilder(minus_dm, 14)  
dx = [None] * n  
for i in range(n):  
    if atr[i] is None or atr[i] <= 0 or smooth_plus[i] is None:  
        continue  
    pdi = 100.0 * smooth_plus[i] / atr[i]  
    mdi = 100.0 * smooth_minus[i] / atr[i]  
    denom = pdi + mdi  
    dx[i] = 0.0 if denom == 0 else 100.0 * abs(pdi - mdi) / denom  
adx = [None] * n  
valid_dx = [x for x in dx if x is not None]  
if len(valid_dx) >= 14:  
    first = next(i for i, x in enumerate(dx) if x is not None)  
    seed_end = min(n, first + 14)  
    seed = [x for x in dx[first:seed_end] if x is not None]  
    if len(seed) == 14:  
        value = sum(seed) / 14  
        adx[seed_end - 1] = value  
        for i in range(seed_end, n):  
            if dx[i] is not None:  
                value = (value * 13 + dx[i]) / 14  
                adx[i] = value  

avg_vol = [None] * n  
for i in range(n):  
    if i >= 19:  
        avg_vol[i] = sum(volume[i-19:i+1]) / 20.0  
return {"close": close, "high": high, "low": low, "volume": volume,  
        "ema20": ema20, "ema50": ema50, "macd": macd,  
        "macd_signal": macd_signal, "rsi": rsi, "atr": atr,  
        "adx": adx, "avg_volume": avg_vol}

def _signal(ind, i):
fields = (ind["rsi"][i], ind["atr"][i], ind["adx"][i])
if any(x is None for x in fields):
return None
c = ind["close"][i]
if (c > ind["ema20"][i] > ind["ema50"][i]
and 50 <= ind["rsi"][i] <= 70
and ind["macd"][i] > ind["macd_signal"][i]
and ind["adx"][i] >= 20):
return "CALL"
if (c < ind["ema20"][i] < ind["ema50"][i]
and 30 <= ind["rsi"][i] <= 50
and ind["macd"][i] < ind["macd_signal"][i]
and ind["adx"][i] >= 20):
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
raw = get_historical_candles(symbol, timeframe)
cutoff = datetime.now(IST) - timedelta(days=days)
rows = []
now = datetime.now(IST)
durations = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1)}
for c in raw or []:
stamp = _dt(c.get("time"))
if not stamp or stamp < cutoff or stamp > now:
continue
session_close = stamp.replace(hour=15, minute=30, second=0, microsecond=0)
if timeframe == "1d":
candle_end = session_close
else:
candle_end = min(stamp + durations[timeframe], session_close)
if candle_end <= now:
rows.append((stamp, c))
rows.sort(key=lambda x: x[0])
candles = [x[1] for x in rows]
if len(candles) < 100:
raise HTTPException(502, f"Backtest के लिए पर्याप्त historical candles नहीं: {len(candles)}")
ind = _indicators(candles)
trades = []
equity = 0.0
peak = 0.0
max_dd = 0.0
i = 60
while i < len(candles) - 2:
side = _signal(ind, i)
if not side:
i += 1
continue
entry_i = i + 1
entry = _num(candles[entry_i].get("open"), ind["close"][entry_i])
atr = ind["atr"][i]
if entry is None or atr is None or atr <= 0:
i += 1
continue
risk = 1.5 * atr
stop = entry - risk if side == "CALL" else entry + risk
target = entry + 2.0 * risk if side == "CALL" else entry - 2.0 * risk
exit_i, exit_price, reason = len(candles) - 1, ind["close"][-1], "DATA_END"
for j in range(entry_i, len(candles)):
hi, lo, cl = ind["high"][j], ind["low"][j], ind["close"][j]
if side == "CALL":
hit_sl, hit_tp = lo <= stop, hi >= target
else:
hit_sl, hit_tp = hi >= stop, lo <= target
if hit_sl:
exit_i, exit_price, reason = j, stop, "STOP_LOSS"
break
if hit_tp:
exit_i, exit_price, reason = j, target, "TARGET"
break
opposite = _signal(ind, j)
if opposite and opposite != side and j > entry_i:
exit_i, exit_price, reason = j, cl, "OPPOSITE_SIGNAL"
break
points = (exit_price - entry) if side == "CALL" else (entry - exit_price)
points = round(points, 2)
equity += points
peak = max(peak, equity)
max_dd = max(max_dd, peak - equity)
trades.append({
"side": side, "entry_time": _dt(candles[entry_i].get("time")).isoformat(),
"exit_time": _dt(candles[exit_i].get("time")).isoformat(),
"entry": round(entry, 2), "exit": round(exit_price, 2),
"stop_loss": round(stop, 2), "target": round(target, 2),
"points": points, "exit_reason": reason,
})
i = max(exit_i + 1, i + 1)
wins = [t for t in trades if t["points"] > 0]
losses = [t for t in trades if t["points"] < 0]
gross_profit = sum(t["points"] for t in wins)
gross_loss = abs(sum(t["points"] for t in losses))
return {
"status": "SUCCESS", "symbol": symbol, "timeframe": timeframe,
"lookback_days": days, "candles_used": len(candles),
"from": _dt(candles[0].get("time")).isoformat(),
"to": _dt(candles[-1].get("time")).isoformat(),
"total_trades": len(trades), "winning_trades": len(wins),
"losing_trades": len(losses),
"win_rate_pct": round(100.0 * len(wins) / len(trades), 2) if trades else 0.0,
"net_points": round(equity, 2),
"gross_profit_points": round(gross_profit, 2),
"gross_loss_points": round(gross_loss, 2),
"profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else (None if not gross_profit else "INF"),
"max_drawdown_points": round(max_dd, 2),
"recent_trades": trades[-20:][::-1],
"strategy": "EMA20/EMA50 + RSI14 + MACD + ADX>=20; entry next candle open; ATR(14) stop 1.5x; target 2R; same-candle SL/TP assumes stop first",
"data_source": "Angel One historical underlying index candles",
"data_label": "HISTORICAL BACKTEST - NOT LIVE",
"pnl_unit": "INDEX POINTS ONLY; not option premium or rupee P&L",
"trading_signal_allowed": False,
"note": "Historical simulation includes no brokerage, taxes, slippage, option IV/theta or gap-fill modelling. Past results do not predict future performance.",
"updated_at": datetime.now(IST).isoformat(),
}
except HTTPException:
raise
except Exception as exc:
raise HTTPException(502, "Backtest failed: " + str(exc))

def _norm_cdf(x):
return 0.5 * (1.0 + erf(x / sqrt(2.0)))

@router.get("/api/tools/premium")
def option_premium_api(
spot: float = Query(..., gt=0),
strike: float = Query(..., gt=0),
option_type: str = Query("CE"),
iv: float = Query(..., gt=0, le=500, description="Implied volatility in percent"),
days_to_expiry: float = Query(..., gt=0, le=730),
rate: float = Query(6.5, ge=0, le=30, description="Annual risk-free rate in percent"),
lot_size: int = Query(1, ge=1, le=10000),
quantity_lots: int = Query(1, ge=1, le=1000),
stop_loss_pct: float = Query(20, gt=0, le=90),
target_rr: float = Query(2, gt=0.1, le=10),
):
kind = option_type.upper().strip()
if kind not in ("CE", "PE"):
raise HTTPException(400, "option_type CE या PE होना चाहिए")
t = days_to_expiry / 365.0
sigma = iv / 100.0
r = rate / 100.0
root_t = sqrt(t)
d1 = (log(spot / strike) + (r + 0.5 * sigma * sigma) * t) / (sigma * root_t)
d2 = d1 - sigma * root_t
discounted_strike = strike * exp(-r * t)
if kind == "CE":
premium = spot * _norm_cdf(d1) - discounted_strike * _norm_cdf(d2)
delta = _norm_cdf(d1)
breakeven = strike + premium
else:
premium = discounted_strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
delta = _norm_cdf(d1) - 1.0
breakeven = strike - premium
premium = max(0.0, premium)
gamma = exp(-0.5 * d1 * d1) / sqrt(2 * 3.141592653589793) / (spot * sigma * root_t)
vega_per_1pct = spot * exp(-0.5 * d1 * d1) / sqrt(2.0 * 3.141592653589793) * root_t / 100.0
theta_annual = -(spot * exp(-0.5 * d1 * d1) / sqrt(2.0 * 3.141592653589793) * sigma / (2 * root_t))
if kind == "CE":
theta_annual -= r * discounted_strike * _norm_cdf(d2)
else:
theta_annual += r * discounted_strike * _norm_cdf(-d2)
theta_daily = theta_annual / 365.0
quantity = lot_size * quantity_lots
sl = premium * (1.0 - stop_loss_pct / 100.0)
target = premium + (premium - sl) * target_rr
return {
"status": "MODEL_ESTIMATE", "option_type": kind,
"spot": spot, "strike": strike, "iv_pct": iv,
"days_to_expiry": days_to_expiry, "risk_free_rate_pct": rate,
"theoretical_premium": round(premium, 2),
"premium_stop_loss": round(sl, 2), "premium_target": round(target, 2),
"stop_loss_pct": stop_loss_pct, "target_risk_reward": target_rr,
"break_even_at_expiry": round(breakeven, 2),
"delta": round(delta, 4), "gamma": round(gamma, 6),
"theta_per_day_estimate": round(theta_daily, 4),
"vega_per_1_iv_point": round(vega_per_1pct, 4),
"lot_size": lot_size, "quantity_lots": quantity_lots,
"total_quantity": quantity,
"estimated_entry_value": round(premium * quantity, 2),
"estimated_max_loss_to_sl": round((premium - sl) * quantity, 2),
"estimated_target_value": round(target * quantity, 2),
"pricing_model": "Black-Scholes European option model; zero dividend yield",
"live": False, "trading_signal_allowed": False,
"note": "यह theoretical estimate है, Angel One का live/historical premium नहीं। Actual premium IV, bid-ask spread, liquidity, volatility skew, dividends, charges और market conditions से अलग हो सकता है। इसे अकेले trade entry न मानें।",
"updated_at": datetime.now(IST).isoformat(),
}
Yh pura data konsi file mai save karna
