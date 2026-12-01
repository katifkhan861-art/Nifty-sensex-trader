
import math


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
    Generate a conservative index-level CALL/PUT bias.
    Entry, stop loss and target are index levels, not option premiums.
    """

    values = {
        "price": price,
        "ema_20": ema_20,
        "ema_50": ema_50,
        "rsi": rsi,
        "macd": macd,
        "macd_signal": macd_signal,
        "atr": atr,
        "adx": adx,
    }

    try:
        values = {
            key: float(value)
            for key, value in values.items()
        }

        if not all(math.isfinite(v) for v in values.values()):
            raise ValueError("Non-finite indicator value")

        price = values["price"]
        ema_20 = values["ema_20"]
        ema_50 = values["ema_50"]
        rsi = values["rsi"]
        macd = values["macd"]
        macd_signal = values["macd_signal"]
        atr = values["atr"]
        adx = values["adx"]

        if price <= 0 or atr <= 0:
            raise ValueError("Invalid price or ATR")

        if not 0 <= rsi <= 100 or adx < 0:
            raise ValueError("Invalid RSI or ADX")

        if volume_ratio is not None:
            volume_ratio = float(volume_ratio)

            if not math.isfinite(volume_ratio) or volume_ratio < 0:
                raise ValueError("Invalid volume ratio")

        if adx < 20:
            return {
                "signal": "WAIT",
                "entry_price": None,
                "stop_loss": None,
                "target": None,
                "exit": "Wait for stronger trend confirmation",
                "risk_reward": "1:2",
                "confidence": "LOW",
                "reason": "ADX below 20: trend strength is weak.",
                "trading_signal_allowed": False,
            }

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

        volume_confirmed = (
            volume_ratio is None or volume_ratio >= 1.0
        )

        if bullish and volume_confirmed:
            direction = "CALL BIAS"
            stop_loss = price - atr
            target = price + (2 * atr)
            reason = (
                "Price above EMA20 and EMA50, "
                "MACD bullish and RSI supports upward momentum."
            )

        elif bearish and volume_confirmed:
            direction = "PUT BIAS"
            stop_loss = price + atr
            target = price - (2 * atr)
            reason = (
                "Price below EMA20 and EMA50, "
                "MACD bearish and RSI supports downward momentum."
            )

        else:
            direction = "WAIT"
            stop_loss = None
            target = None

            if (bullish or bearish) and not volume_confirmed:
                reason = "Volume confirmation is insufficient."
            else:
                reason = "Indicators do not agree on one direction."

        if direction == "WAIT":
            return {
                "signal": direction,
                "entry_price": None,
                "stop_loss": None,
                "target": None,
                "exit": "Wait for fresh confirmation",
                "risk_reward": "1:2",
                "confidence": "LOW",
                "reason": reason,
                "volume_ratio": volume_ratio,
                "volume_signal": volume_signal,
                "trading_signal_allowed": False,
            }

        return {
            "signal": direction,
            "entry_price": round(price, 2),
            "stop_loss": round(stop_loss, 2),
            "target": round(target, 2),
            "exit": "Exit at target or stop loss",
            "risk_reward": "1:2",
            "confidence": "MEDIUM",
            "reason": reason,
            "volume_ratio": volume_ratio,
            "volume_signal": volume_signal,
            "trading_signal_allowed": False,
            "note": (
                "These are index levels, not option premiums. "
                "Confirm live data and higher timeframes before trading."
            ),
        }

    except (TypeError, ValueError, OverflowError) as error:
        return {
            "signal": "WAIT",
            "entry_price": None,
            "stop_loss": None,
            "target": None,
            "exit": "No trade",
            "confidence": "LOW",
            "reason": f"Invalid analysis data: {error}",
            "trading_signal_allowed": False,
        }
