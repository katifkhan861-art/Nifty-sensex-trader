
import math


def _number(value):
    try:
        if value is None or value == "":
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _wait(reason, volume_ratio=None, volume_signal=None):
    return {
        "signal": "WAIT",
        "entry_price": None,
        "stop_loss": None,
        "target": None,
        "target_1": None,
        "target_2": None,
        "exit": "No trade. Wait for confirmation.",
        "risk_reward": "1:2",
        "confidence": "LOW",
        "reason": reason,
        "volume_ratio": volume_ratio,
        "volume_signal": volume_signal,
        "trading_signal_allowed": False,
        "entry_allowed": False,
        "level_type": "INDEX_LEVELS_NOT_OPTION_PREMIUM",
    }


def generate_signal(
    price,
    ema_20,
    ema_50,
    rsi,
    macd,
    macd_signal,
    atr,
    adx,
    volume_ratio=None,
    volume_signal=None,
):
    """
    Conservative index-level analysis.

    IMPORTANT:
    Entry, SL and targets are INDEX levels.
    They are NOT option premium prices.
    This function never places orders.
    """

    values = {
        "price": _number(price),
        "ema_20": _number(ema_20),
        "ema_50": _number(ema_50),
        "rsi": _number(rsi),
        "macd": _number(macd),
        "macd_signal": _number(macd_signal),
        "atr": _number(atr),
        "adx": _number(adx),
    }

    if any(value is None for value in values.values()):
        return _wait("Required indicator data is missing or invalid.")

    price = values["price"]
    ema_20 = values["ema_20"]
    ema_50 = values["ema_50"]
    rsi = values["rsi"]
    macd = values["macd"]
    macd_signal = values["macd_signal"]
    atr = values["atr"]
    adx = values["adx"]

    if price <= 0 or atr <= 0:
        return _wait("Price or ATR is invalid.")

    if not 0 <= rsi <= 100 or adx < 0:
        return _wait("RSI or ADX is outside valid range.")

    volume_ratio = _number(volume_ratio)

    if volume_ratio is None:
        return _wait(
            "Futures volume confirmation unavailable. Signal blocked.",
            volume_signal=volume_signal,
        )

    if volume_ratio < 0:
        return _wait(
            "Invalid futures volume ratio.",
            volume_ratio,
            volume_signal,
        )

    if adx < 20:
        return _wait(
            "ADX below 20. Trend strength is weak.",
            volume_ratio,
            volume_signal,
        )

    if volume_ratio < 1.0:
        return _wait(
            "Futures volume is below the previous 20-candle average.",
            volume_ratio,
            volume_signal,
        )

    bullish = (
        price > ema_20
        and ema_20 > ema_50
        and macd > macd_signal
        and 45 <= rsi <= 70
    )

    bearish = (
        price < ema_20
        and ema_20 < ema_50
        and macd < macd_signal
        and 30 <= rsi <= 55
    )

    if not bullish and not bearish:
        return _wait(
            "EMA, RSI and MACD do not confirm one direction.",
            volume_ratio,
            volume_signal,
        )

    if bullish:
        direction = "CALL BIAS"
        stop_loss = price - atr
        target_1 = price + atr
        target_2 = price + (2 * atr)
        reason = (
            "Bullish confirmation: price above EMA20 and EMA50, "
            "MACD bullish, RSI supportive, ADX strong and futures "
            "volume above its 20-candle average."
        )
    else:
        direction = "PUT BIAS"
        stop_loss = price + atr
        target_1 = price - atr
        target_2 = price - (2 * atr)
        reason = (
            "Bearish confirmation: price below EMA20 and EMA50, "
            "MACD bearish, RSI supportive, ADX strong and futures "
            "volume above its 20-candle average."
        )

    if min(price, stop_loss, target_1, target_2) <= 0:
        return _wait(
            "Calculated index levels are invalid.",
            volume_ratio,
            volume_signal,
        )

    return {
        "signal": direction,
        "entry_price": round(price, 2),
        "stop_loss": round(stop_loss, 2),
        "target": round(target_2, 2),
        "target_1": round(target_1, 2),
        "target_2": round(target_2, 2),
        "exit": "Exit or review at stop-loss, Target 1 or Target 2.",
        "risk_reward": "1:2",
        "confidence": "MEDIUM",
        "reason": reason,
        "volume_ratio": round(volume_ratio, 3),
        "volume_signal": volume_signal,
        "trading_signal_allowed": False,
        "entry_allowed": False,
        "level_type": "INDEX_LEVELS_NOT_OPTION_PREMIUM",
        "note": (
            "These are index reference levels, not option premium "
            "entry, stop-loss or targets. Confirm live quote freshness "
            "and all timeframes before considering a trade."
        ),
    }
