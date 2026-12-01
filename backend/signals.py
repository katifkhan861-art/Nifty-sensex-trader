
import math
import pandas as pd
import numpy as np


def calculate_indicators(candles):
    """
    Calculate technical indicators from completed OHLCV candles.

    Existing output keys are preserved for compatibility.
    Additional EMA and volume metrics are included.
    """

    if not candles:
        return {"error": "Candle data unavailable"}

    if len(candles) < 50:
        return {"error": "कम से कम 50 candles जरूरी हैं"}

    try:
        df = pd.DataFrame(candles)

        required = ["open", "high", "low", "close", "volume"]

        missing = [c for c in required if c not in df.columns]

        if missing:
            return {
                "error": "Candle data incomplete",
                "missing_columns": missing
            }

        for col in required:
            df[col] = pd.to_numeric(
                df[col], errors="coerce"
            )

        df = df.replace([np.inf, -np.inf], np.nan)

        df = df.dropna(
            subset=["open", "high", "low", "close"]
        ).reset_index(drop=True)

        df["volume"] = df["volume"].fillna(0).clip(lower=0)

        if len(df) < 50:
            return {"error": "Valid candles 50 से कम हैं"}

        if (
            (df["close"] <= 0).any()
            or (df["high"] < df["low"]).any()
            or (df["volume"] < 0).any()
        ):
            return {"error": "Invalid OHLCV candle data"}

        close = df["close"]
        high = df["high"]
        low = df["low"]
        volume = df["volume"]

        # EMA
        df["ema_9"] = close.ewm(
            span=9, adjust=False
        ).mean()

        df["ema_21"] = close.ewm(
            span=21, adjust=False
        ).mean()

        df["ema_20"] = close.ewm(
            span=20, adjust=False
        ).mean()

        df["ema_50"] = close.ewm(
            span=50, adjust=False
        ).mean()

        # RSI 14 (Wilder smoothing)
        delta = close.diff()

        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)

        avg_gain = gain.ewm(
            alpha=1 / 14,
            adjust=False,
            min_periods=14
        ).mean()

        avg_loss = loss.ewm(
            alpha=1 / 14,
            adjust=False,
            min_periods=14
        ).mean()

        rs = avg_gain / avg_loss.replace(0, np.nan)

        df["rsi"] = 100 - (100 / (1 + rs))

        df.loc[
            (avg_loss == 0) & (avg_gain > 0),
            "rsi"
        ] = 100

        df.loc[
            (avg_loss == 0) & (avg_gain == 0),
            "rsi"
        ] = 50

        # MACD
        ema_12 = close.ewm(
            span=12, adjust=False
        ).mean()

        ema_26 = close.ewm(
            span=26, adjust=False
        ).mean()

        df["macd"] = ema_12 - ema_26

        df["macd_signal"] = df["macd"].ewm(
            span=9, adjust=False
        ).mean()

        df["macd_histogram"] = (
            df["macd"] - df["macd_signal"]
        )

        # ATR 14
        previous_close = close.shift(1)

        tr = pd.concat(
            [
                high - low,
                (high - previous_close).abs(),
                (low - previous_close).abs()
            ],
            axis=1
        ).max(axis=1)

        df["atr"] = tr.ewm(
            alpha=1 / 14,
            adjust=False,
            min_periods=14
        ).mean()

        # ADX 14
        up_move = high.diff()
        down_move = -low.diff()

        plus_dm = up_move.where(
            (up_move > down_move) & (up_move > 0),
            0
        )

        minus_dm = down_move.where(
            (down_move > up_move) & (down_move > 0),
            0
        )

        smoothed_plus = plus_dm.ewm(
            alpha=1 / 14,
            adjust=False,
            min_periods=14
        ).mean()

        smoothed_minus = minus_dm.ewm(
            alpha=1 / 14,
            adjust=False,
            min_periods=14
        ).mean()

        atr_safe = df["atr"].replace(0, np.nan)

        plus_di = 100 * smoothed_plus / atr_safe
        minus_di = 100 * smoothed_minus / atr_safe

        di_sum = (plus_di + minus_di).replace(
            0, np.nan
        )

        dx = (
            100 * (plus_di - minus_di).abs()
            / di_sum
        )

        df["adx"] = dx.ewm(
            alpha=1 / 14,
            adjust=False,
            min_periods=14
        ).mean()

        # Volume analysis
        df["volume_sma_20"] = volume.rolling(
            window=20,
            min_periods=20
        ).mean()

        avg_volume = df["volume_sma_20"].iloc[-1]
        current_volume = volume.iloc[-1]

        volume_ratio = (
            current_volume / avg_volume
            if pd.notna(avg_volume) and avg_volume > 0
            else None
        )

        if volume_ratio is None:
            volume_signal = "UNAVAILABLE"
        elif volume_ratio >= 1.5:
            volume_signal = "HIGH"
        elif volume_ratio >= 0.8:
            volume_signal = "NORMAL"
        else:
            volume_signal = "LOW"

        # Final values
        last = df.iloc[-1]

        keys = [
            "close",
            "ema_9",
            "ema_21",
            "ema_20",
            "ema_50",
            "rsi",
            "macd",
            "macd_signal",
            "macd_histogram",
            "atr",
            "adx"
        ]

        result = {}

        for key in keys:
            value = last[key]

            if pd.isna(value) or not np.isfinite(value):
                return {
                    "error": f"{key} calculation incomplete"
                }

            result[key] = round(float(value), 4)

        result.update({
            "volume": int(current_volume),
            "average_volume_20": (
                round(float(avg_volume), 2)
                if pd.notna(avg_volume)
                else None
            ),
            "volume_ratio": (
                round(float(volume_ratio), 2)
                if volume_ratio is not None
                else None
            ),
            "volume_signal": volume_signal,
            "volume_available": bool(
                current_volume > 0 and avg_volume > 0
                if pd.notna(avg_volume)
                else False
            ),
            "indicator_status": "SUCCESS"
        })

        return result

    except Exception as error:
        return {
            "error": "Indicator calculation failed",
            "details": str(error)
        }
