from angel_option_chain import (
    get_nifty_option_contracts,
    get_nifty_futures_contract,
    get_nifty_option_greeks,
    start_nifty_option_websocket,
    get_live_option_quotes,
)
from smartapi_client import connect_angel
from option_chain import get_option_chain
import os
import math
import re
import requests
import time as time_module
from threading import RLock
from pathlib import Path
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from market_data import (
    get_market_status,
    get_market_quote,
    get_historical_candles,
    calculate_vwap_volume_profile,
get_nifty_futures_candles,
)
from indicators import calculate_indicators
from signals import generate_signal
from institutional_data import get_institutional_data


IST = ZoneInfo("Asia/Kolkata")

APP_TITLE = "NIFTY SENSEX Trading API"

SUPPORTED_SYMBOLS = ("NIFTY", "SENSEX")

TIMEFRAME_LABELS = {
    "15m": "15 Minute",
    "1h": "1 Hour",
    "1d": "Daily",
}

QUOTE_MAX_AGE_SECONDS = 180
QUOTE_FUTURE_TOLERANCE_SECONDS = 60
MOOD_HISTORY = {}
ALERT_STATE = {}
# ANALYSIS CACHE
ANALYSIS_CACHE = {}
ANALYSIS_CACHE_LOCK = RLock()

ANALYSIS_CACHE_TTL = {
    "15m": 300,
    "1h": 900,
    "1d": 3600,
}
app = FastAPI(title=APP_TITLE)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

FRONTEND_FILE = (
    Path(__file__).resolve().parent.parent / "index.html"
)


# =========================================================
# BASIC HELPERS
# =========================================================

def now_ist():
    return datetime.now(IST)

def safe_number(value):
    try:
        if value is None:
            return None

        number = float(value)

        if not math.isfinite(number):
            return None

        return number

    except (TypeError, ValueError, OverflowError):
        return None


def parse_datetime(value):
    if value is None:
        return None

    try:
        if isinstance(value, (int, float)):
            timestamp = float(value)

            if timestamp > 100000000000:
                timestamp /= 1000

            return datetime.fromtimestamp(
                timestamp,
                tz=IST,
            )

        value = str(value).strip()

        if not value:
            return None

        try:
            parsed = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )
        except ValueError:
            return None

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)

        return parsed.astimezone(IST)

    except (ValueError, TypeError, OverflowError, OSError):
        return None


def extract_quote_timestamp(data):
    if not isinstance(data, dict):
        return None

    fields = [
        "exchange_timestamp",
        "exchangeTimestamp",
        "exch_feed_time",
        "exch_trade_time",
        "last_traded_timestamp",
        "lastTradeTime",
        "timestamp",
        "trade_timestamp",
        "feed_time",
    ]

    for field in fields:
        parsed = parse_datetime(data.get(field))

        if parsed is not None:
            return parsed

    return None


def get_quote_freshness(data, current_time=None):
    current_time = current_time or now_ist()

    quote_time = extract_quote_timestamp(data)

    if quote_time is None and isinstance(data, dict):
        quote_time = extract_quote_timestamp(data.get("data"))

    if quote_time is None:
        return {
            "status": "UNKNOWN",
            "timestamp": None,
            "age_seconds": None,
            "fresh": False,
        }

    age = (current_time - quote_time).total_seconds()

    # Small clock difference between Angel and Render is tolerated.
    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:
        return {
            "status": "INVALID_TIMESTAMP",
            "timestamp": quote_time.isoformat(),
            "age_seconds": round(age, 2),
            "fresh": False,
        }
        
    # Treat a small future timestamp as zero seconds old.
    if age < 0:
        age = 0

    fresh = age <= QUOTE_MAX_AGE_SECONDS

    return {
        "status": "FRESH" if fresh else "STALE",
        "timestamp": quote_time.isoformat(),
        "age_seconds": round(age, 2),
        "fresh": fresh,
    }

def get_quote_snapshot(symbol, current_time=None):
    current_time = current_time or now_ist()

    result = get_market_quote(symbol) or {}

    if not isinstance(result, dict):
        result = {}

    data = result.get("data") or {}

    if not isinstance(data, dict):
        data = {}

    price = safe_number(data.get("ltp"))

    # IMPORTANT:
    # Timestamp is checked on the complete broker response,
    # not only inside result["data"].
    freshness = get_quote_freshness(
        result,
        current_time,
    )

    connected = (
        bool(result.get("connected", False))
        and price is not None
        and price > 0
    )

    return {
        "connected": connected,
        "price": price,
        "freshness": freshness,
        "raw": result,
        "data": data,
    }


def market_is_open(current_time=None):
    current_time = current_time or now_ist()

    return (
        current_time.weekday() < 5
        and time(9, 15) <= current_time.time() <= time(15, 30)
    )


def normalize_symbol(symbol):
    symbol = str(symbol).upper().strip()

    if symbol not in SUPPORTED_SYMBOLS:
        raise HTTPException(
            status_code=400,
            detail="Invalid symbol. Use NIFTY or SENSEX.",
        )

    return symbol


def validate_timeframe(timeframe):
    if timeframe not in TIMEFRAME_LABELS:
        raise HTTPException(
            status_code=400,
            detail="Invalid timeframe. Use 15m, 1h or 1d.",
        )

    return timeframe


# =========================================================
# HOME AND HEALTH
# =========================================================

@app.get("/", include_in_schema=False)
def home():
    if FRONTEND_FILE.exists():
        return FileResponse(FRONTEND_FILE)

    return {
        "message": "NIFTY SENSEX API is running",
        "status": "ok",
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": APP_TITLE,
        "updated_at": now_ist().isoformat(),
    }


# =========================================================
# API STATUS
# =========================================================

@app.get("/api/status")
def status():
    current_time = now_ist()

    try:
        broker = get_market_status() or {}
    except Exception as error:
        broker = {
            "connected": False,
            "mode": "ERROR",
            "message": str(error),
        }

    markets = {}

    for symbol in SUPPORTED_SYMBOLS:
        try:
            quote = get_quote_snapshot(
                symbol,
                current_time,
            )

            markets[symbol] = {
                "status": (
                    "QUOTE_RECEIVED"
                    if quote["connected"]
                    else "DATA_UNAVAILABLE"
                ),
                "price": quote["price"],
                "quote_freshness": quote["freshness"],
            }

        except Exception as error:
            markets[symbol] = {
                "status": "ERROR",
                "price": None,
                "quote_freshness": {
                    "status": "UNKNOWN",
                    "fresh": False,
                },
                "error": str(error),
            }

    broker_connected = bool(
        broker.get("connected", False)
    )

    quote_data_available = all(
        markets[symbol]["status"] == "QUOTE_RECEIVED"
        for symbol in SUPPORTED_SYMBOLS
    )

    all_quotes_fresh = all(
        markets[symbol]["quote_freshness"]["fresh"]
        for symbol in SUPPORTED_SYMBOLS
    )

    session_open = market_is_open(current_time)

    live_data = (
        broker_connected
        and quote_data_available
        and all_quotes_fresh
        and session_open
    )

    return {
        "mode": broker.get("mode", "DEMO"),
        "message": broker.get(
            "message",
            "Connection check completed",
        ),
        "nifty": markets["NIFTY"]["status"],
        "sensex": markets["SENSEX"]["status"],
        "markets": markets,
        "broker_connected": broker_connected,
        "market_session_open": session_open,
        "quote_data_available": quote_data_available,
        "quote_freshness_verified": all_quotes_fresh,
        "live_data": live_data,
        "live_data_status": (
            "LIVE" if live_data else "NOT_VERIFIED"
        ),
        "updated_at": current_time.isoformat(),
        "note": (
            "LIVE status requires broker connection, "
            "market session and fresh exchange timestamps. "
            "Exchange holidays are not independently verified."
        ),
    }


# =========================================================
# MARKET OVERVIEW
# =========================================================

@app.get("/api/market/overview")
def market_overview():
    current_time = now_ist()
    markets = {}

    for symbol in SUPPORTED_SYMBOLS:
        try:
            quote = get_quote_snapshot(
                symbol,
                current_time,
            )

            markets[symbol] = {
                "price": (
                    quote["price"]
                    if quote["connected"]
                    else None
                ),
                "mode": (
                    "BROKER_CONNECTED"
                    if quote["connected"]
                    else "DATA_UNAVAILABLE"
                ),
                "quote_freshness": quote["freshness"],
            }

        except Exception as error:
            markets[symbol] = {
                "price": None,
                "mode": "ERROR",
                "quote_freshness": {
                    "status": "UNKNOWN",
                    "fresh": False,
                },
                "error": str(error),
            }

    return {
        "markets": markets,
        "updated_at": current_time.isoformat(),
    }


# =========================================================
# CLOSED CANDLE FILTER
# =========================================================

def get_closed_candles(candles, timeframe):
    current_time = now_ist()

    durations = {
        "15m": timedelta(minutes=15),
        "1h": timedelta(hours=1),
    }

    if timeframe not in ["15m", "1h", "1d"]:
        raise ValueError("Unsupported timeframe")

    closed = []

    for candle in candles:
        try:
            candle_time = parse_datetime(
                candle.get("time")
            )

            if candle_time is None:
                continue

            market_close = datetime.combine(
                candle_time.date(),
                time(15, 30),
                tzinfo=IST,
            )

            if timeframe == "1d":
                candle_end = market_close
            else:
                candle_end = min(
                    candle_time + durations[timeframe],
                    market_close,
                )

            if candle_end <= current_time:
                closed.append(candle)

        except (ValueError, TypeError, KeyError):
            continue

    if not closed:
        raise RuntimeError(
            f"No completed candles available for {timeframe}"
        )

    closed.sort(
        key=lambda candle: parse_datetime(
            candle.get("time")
        )
    )

    return closed


# =========================================================
# TIMEFRAME ANALYSIS
# =========================================================
def analyze_timeframe(symbol, timeframe):
    symbol = normalize_symbol(symbol)
    timeframe = validate_timeframe(timeframe)

    cache_key = (symbol, timeframe)

    with ANALYSIS_CACHE_LOCK:
        cached = ANALYSIS_CACHE.get(cache_key)
        if cached:
            age = time_module.monotonic() - cached["saved_at"]
            if age < ANALYSIS_CACHE_TTL[timeframe]:
                return cached["data"].copy()

    candles = get_historical_candles(symbol, timeframe)

    if not candles:
        raise RuntimeError(
            f"No historical candles available for {symbol} {timeframe}"
        )

    candles = get_closed_candles(candles, timeframe)
    indicators = calculate_indicators(candles)

    if not isinstance(indicators, dict):
        raise RuntimeError("Invalid indicator response")

    if "error" in indicators:
        raise RuntimeError(indicators["error"])

    required = [
        "close", "ema_20", "ema_50", "rsi",
        "macd", "macd_signal", "atr", "adx",
    ]

    values = {}

    for field in required:
        value = safe_number(indicators.get(field))
        if value is None:
            raise RuntimeError(
                f"Invalid or missing indicator: {field}"
            )
        values[field] = value

    price = values["close"]
    ema20 = values["ema_20"]
    ema50 = values["ema_50"]
    rsi = values["rsi"]
    macd = values["macd"]
    macd_signal = values["macd_signal"]
    atr = values["atr"]
    adx = values["adx"]

    if price <= 0 or atr <= 0:
        raise RuntimeError("Invalid price or ATR")

    volume_ratio = safe_number(indicators.get("volume_ratio"))
    volume_signal = indicators.get("volume_signal", "UNAVAILABLE")

    signal = generate_signal(
        price=price,
        ema_20=ema20,
        ema_50=ema50,
        rsi=rsi,
        macd=macd,
        macd_signal=macd_signal,
        atr=atr,
        adx=adx,
        volume_ratio=volume_ratio,
        volume_signal=volume_signal,
    )

    if not isinstance(signal, dict):
        raise RuntimeError("Invalid signal response")

    # Frontend compatibility: old and new entry field names.
    signal["entry"] = signal.get("entry_price")

    if price > ema20 and ema20 > ema50 and macd > macd_signal:
        direction = "BULLISH"
    elif price < ema20 and ema20 < ema50 and macd < macd_signal:
        direction = "BEARISH"
    else:
        direction = "NEUTRAL"

    result = {
        "timeframe": timeframe,
        "direction": direction,
        "price": price,
        "indicators": {
            "ema_20": ema20,
            "ema_50": ema50,
            "rsi": rsi,
            "macd": macd,
            "macd_signal": macd_signal,
            "atr": atr,
            "adx": adx,
            "volume": indicators.get("volume"),
            "average_volume_20": indicators.get("average_volume_20"),
            "volume_ratio": volume_ratio,
            "volume_signal": volume_signal,
            "volume_available": indicators.get("volume_available", False),
        },
        "signal": signal,
        "candle_confirmation": "CLOSED_CANDLES_ONLY",
    }

    with ANALYSIS_CACHE_LOCK:
        ANALYSIS_CACHE[cache_key] = {
            "saved_at": time_module.monotonic(),
            "data": result,
        }

    return result

# =======================================================
# PARTICIPANT POSITION SUMMARY
# =========================================================

def build_participant_summary(participant_data):
    if not isinstance(participant_data, dict):
        return {
            "status": "UNAVAILABLE",
            "note": "Participant data unavailable.",
        }

    status_value = participant_data.get("status", "UNAVAILABLE")
    rows = participant_data.get("data", []) or []

    if status_value != "CONNECTED" or not rows:
        return {
            "status": status_value,
            "date": participant_data.get("date"),
            "participants": {},
            "note": "Valid participant-wise data unavailable.",
        }

    participants = {}

    for row in rows:
        name = str(row.get("participant", "")).upper().strip()

        if name not in ["FII", "DII", "PRO", "CLIENT"]:
            continue

        long_value = safe_number(row.get("future_index_long"))
        short_value = safe_number(row.get("future_index_short"))

        total = (
            long_value + short_value
            if long_value is not None and short_value is not None
            else None
        )

        long_percent = (
            round(long_value / total * 100, 2)
            if total and long_value is not None
            else None
        )

        short_percent = (
            round(short_value / total * 100, 2)
            if total and short_value is not None
            else None
        )

        long_short_ratio = (
            round(long_value / short_value, 2)
            if short_value and long_value is not None
            else None
        )

        participants[name] = {
            "future_index_long": long_value,
            "future_index_short": short_value,
            "long_percent": long_percent,
            "short_percent": short_percent,
            "long_short_ratio": long_short_ratio,
            "net_index_futures": safe_number(
                row.get("net_index_futures")
            ),
            "net_stock_futures": safe_number(
                row.get("net_stock_futures")
            ),
            "net_index_options": safe_number(
                row.get("net_index_options")
            ),
            "total_long_contracts": safe_number(
                row.get("total_long_contracts")
            ),
            "total_short_contracts": safe_number(
                row.get("total_short_contracts")
            ),
        }

    def get_position(value):
        if value is None:
            return "UNKNOWN"
        if value > 0:
            return "NET_LONG"
        if value < 0:
            return "NET_SHORT"
        return "NEUTRAL"

    fii = participants.get("FII", {})
    dii = participants.get("DII", {})

    fii_net = fii.get("net_index_futures")
    dii_net = dii.get("net_index_futures")

    return {
        "status": "CONNECTED",
        "date": participant_data.get("date"),
        "unit": participant_data.get("unit", "contracts"),
        "participants": participants,
        "interpretation": {
            "fii_index_futures": get_position(fii_net),
            "dii_index_futures": get_position(dii_net),
            "fii_net_index_futures": fii_net,
            "dii_net_index_futures": dii_net,
            "options_direction": "NOT_DETERMINED",
        },
        "note": (
            "Participant-wise figures are daily aggregate "
            "derivative positions. Index futures may include "
            "multiple indices; they are not NIFTY-only or "
            "SENSEX-only positions."
        ),
    }



# =========================================================
# INSTITUTIONAL DATA SUMMARY
# =========================================================

def get_institutional_summary(symbol):
    try:
        data = get_institutional_data() or {}

        if not isinstance(data, dict):
            raise RuntimeError("Invalid institutional data response")

        fii_data = data.get("fii_dii", {}) or {}
        rows = fii_data.get("data", []) or []

        fii_net = None
        dii_net = None
        report_date = None

        for row in rows:
            category = str(
                row.get("category", "")
            ).upper()

            net = safe_number(
                row.get("net_value_cr")
            )

            if net is None:
                continue

            if "FII" in category or "FPI" in category:
                fii_net = net
                report_date = row.get("date") or report_date

            elif "DII" in category:
                dii_net = net
                report_date = row.get("date") or report_date

        if fii_net is None or dii_net is None:
            fii_dii_bias = "UNKNOWN"
        elif fii_net > 0 and dii_net > 0:
            fii_dii_bias = "BOTH_BUYING"
        elif fii_net < 0 and dii_net < 0:
            fii_dii_bias = "BOTH_SELLING"
        else:
            fii_dii_bias = "MIXED"

        angel = data.get("angel_one", {}) or {}

        # Do not label an unverified futures PCR as
        # NIFTY options PCR.
        pcr_result = {
            "status": "UNAVAILABLE",
            "symbol": None,
            "value": None,
            "note": (
                "Verified NIFTY/SENSEX option-chain PCR "
                "is not currently available from this source."
            ),
        }

        oi_data = angel.get("oi_buildup", {}) or {}
        oi_summary = {}

        categories = [
            "LONG_BUILT_UP",
            "SHORT_BUILT_UP",
            "SHORT_COVERING",
            "LONG_UNWINDING",
        ]

        for category in categories:
            records = oi_data.get(category, []) or []

            symbols = [
                item.get("symbol")
                for item in records
                if isinstance(item, dict) and item.get("symbol")
            ]

            oi_summary[category] = {
                "count": len(symbols),
                "symbols": symbols,
            }

        participant_data = data.get(
            "participant_positions",
            {},
        )

        participant_summary = build_participant_summary(
            participant_data
        )

        oi_available = any(
            oi_summary[category]["count"] > 0
            for category in categories
        )

        return {
            "fii_dii": {
                "status": (
                    "CONNECTED"
                    if fii_net is not None and dii_net is not None
                    else "UNAVAILABLE"
                ),
                "date": report_date,
                "fii_net_cr": fii_net,
                "dii_net_cr": dii_net,
                "bias": fii_dii_bias,
            },
            "pcr": pcr_result,
            "oi_buildup": {
                "status": (
                    "CONNECTED"
                    if oi_available
                    else "UNAVAILABLE"
                ),
                "categories": oi_summary,
                "note": (
                    "These are stock futures buildup lists, "
                    "not direct NIFTY or SENSEX index OI."
                ),
            },
            "participant_positions": participant_data,
            "participant_summary": participant_summary,
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "error": str(error),
        }


# =========================================================
# SINGLE TIMEFRAME ANALYSIS API
# =========================================================

@app.get("/api/market/analysis")
def market_analysis(
    symbol: str = "NIFTY",
    timeframe: str = "15m",
):
    symbol = normalize_symbol(symbol)
    timeframe = validate_timeframe(timeframe)

    try:
        result = analyze_timeframe(
            symbol,
            timeframe,
        )

        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "timeframe_label": TIMEFRAME_LABELS[timeframe],
            **result,
            "updated_at": now_ist().isoformat(),
        }

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Market data unavailable: {str(error)}",
        )


# =========================================================
# SIGNAL VALIDATION
# =========================================================

def validate_trade_levels(signal_name, signal_data):
    if not isinstance(signal_data, dict):
        return None

    entry = safe_number(signal_data.get("entry"))
    stop_loss = safe_number(signal_data.get("stop_loss"))
    target = safe_number(signal_data.get("target"))

    if entry is None or stop_loss is None or target is None:
        return None

    if entry <= 0 or stop_loss <= 0 or target <= 0:
        return None

    if signal_name == "CALL BIAS":
        if not (stop_loss < entry < target):
            return None

    elif signal_name == "PUT BIAS":
        if not (target < entry < stop_loss):
            return None

    else:
        return None

    return {
        "entry": entry,
        "stop_loss": stop_loss,
        "target": target,
        "risk_reward": signal_data.get("risk_reward"),
    }


# =========================================================
# COMBINED MARKET ANALYSIS
# =========================================================

@app.get("/api/market/combined")
def combined_market_analysis(symbol: str = "NIFTY"):
    symbol = normalize_symbol(symbol)

    try:
        current_time = now_ist()

        daily = analyze_timeframe(symbol, "1d")
        hourly = analyze_timeframe(symbol, "1h")
        fifteen = analyze_timeframe(symbol, "15m")

        institutional = get_institutional_summary(symbol)

        daily_direction = daily["direction"]
        hourly_direction = hourly["direction"]
        fifteen_direction = fifteen["direction"]

        daily_signal = daily["signal"].get("signal", "WAIT")
        hourly_signal = hourly["signal"].get("signal", "WAIT")
        fifteen_signal = fifteen["signal"].get("signal", "WAIT")

        final_signal = "WAIT"

        reason = (
            "Daily, 1-hour aur 15-minute confirmation "
            "abhi ek direction mein nahi hain."
        )

        if (
            daily_direction == "BULLISH"
            and hourly_direction == "BULLISH"
            and fifteen_direction == "BULLISH"
            and daily_signal == "CALL BIAS"
            and hourly_signal == "CALL BIAS"
            and fifteen_signal == "CALL BIAS"
        ):
            final_signal = "CALL BIAS"
            reason = (
                "Daily, 1-hour aur 15-minute teeno "
                "CALL direction confirm kar rahe hain."
            )

        elif (
            daily_direction == "BEARISH"
            and hourly_direction == "BEARISH"
            and fifteen_direction == "BEARISH"
            and daily_signal == "PUT BIAS"
            and hourly_signal == "PUT BIAS"
            and fifteen_signal == "PUT BIAS"
        ):
            final_signal = "PUT BIAS"
            reason = (
                "Daily, 1-hour aur 15-minute teeno "
                "PUT direction confirm kar rahe hain."
            )

        levels = None

        if final_signal in ["CALL BIAS", "PUT BIAS"]:
            levels = validate_trade_levels(
                final_signal,
                fifteen["signal"],
            )

            if levels is None:
                final_signal = "WAIT"
                reason = (
                    "Trade levels invalid or incomplete. "
                    "Fresh confirmation ka intezar karein."
                )

        # Check current quote separately.
        quote = get_quote_snapshot(
            symbol,
            current_time,
        )

        session_open = market_is_open(current_time)

        # During an open market session, stale or missing
        # quotes must never produce a fresh trade signal.
        if session_open and (
            not quote["connected"]
            or not quote["freshness"]["fresh"]
        ):
            final_signal = "WAIT"
            levels = None
            reason = (
                "Live quote fresh verify nahi hua. "
                "Safety ke liye signal WAIT rakha gaya hai."
            )

        entry = None
        stop_loss = None
        target = None
        risk_reward = None

        exit_condition = (
            "WAIT: clear confirmation ka intezar karein."
        )

        if final_signal in ["CALL BIAS", "PUT BIAS"] and levels:
            entry = levels["entry"]
            stop_loss = levels["stop_loss"]
            target = levels["target"]
            risk_reward = levels["risk_reward"]

            if final_signal == "CALL BIAS":
                exit_condition = (
                    "Stop-loss hit hone par exit evaluate karein. "
                    "Target par profit booking consider karein. "
                    "15-minute candle EMA20 ke neeche close ho "
                    "to position dobara evaluate karein."
                )
            else:
                exit_condition = (
                    "Stop-loss hit hone par exit evaluate karein. "
                    "Target par profit booking consider karein. "
                    "15-minute candle EMA20 ke upar close ho "
                    "to position dobara evaluate karein."
                )

        if final_signal == "CALL BIAS":
            final_direction = "BULLISH"
        elif final_signal == "PUT BIAS":
            final_direction = "BEARISH"
        else:
            final_direction = "NEUTRAL"

        confirmation = {
            "daily": {
                "direction": daily_direction,
                "signal": daily_signal,
            },
            "one_hour": {
                "direction": hourly_direction,
                "signal": hourly_signal,
            },
            "fifteen_minute": {
                "direction": fifteen_direction,
                "signal": fifteen_signal,
            },
        }

        entry_allowed = (
            session_open
            and quote["connected"]
            and quote["freshness"]["fresh"]
            and final_signal in ["CALL BIAS", "PUT BIAS"]
        )

        return {
            "symbol": symbol,
            "signal": final_signal,
            "direction": final_direction,
            "entry": entry,
            "stop_loss": stop_loss,
            "target": target,
            "risk_reward": risk_reward,
            "exit_condition": exit_condition,
            "reason": reason,
            "confirmation": confirmation,
            "institutional": institutional,
            "quote": {
                "price": quote["price"],
                "connected": quote["connected"],
                "freshness": quote["freshness"],
            },
            "market_session_open": session_open,
            "entry_allowed": entry_allowed,
            "trade_status": (
                "READY_FOR_MANUAL_REVIEW"
                if entry_allowed
                else "ANALYSIS_ONLY_OR_WAIT"
            ),
            "signal_method": {
                "daily": "Overall market direction",
                "one_hour": "Trend confirmation",
                "fifteen_minute": (
                    "Entry and risk levels using closed candles"
                ),
                "ema": "Trend confirmation",
                "rsi": "Momentum confirmation",
                "macd": "Momentum direction confirmation",
                "adx": "Trend strength confirmation",
                "atr": "Volatility-based risk levels",
                "fii_dii": "Daily supporting context",
                "pcr": "Unavailable until verified option-chain data exists",
                "oi_buildup": (
                    "Stock futures breadth context, "
                    "not direct index trigger"
                ),
                "participant_positions": (
                    "Daily aggregate derivative positioning. "
                    "Supporting context only."
                ),
            },
            "timeframes": {
                "daily": daily,
                "one_hour": hourly,
                "fifteen_minute": fifteen,
            },
            "risk_note": (
                "Entry, target and stop-loss are index levels, "
                "not option premium. These are analytical levels, "
                "not guaranteed outcomes. Confirm live price, "
                "liquidity and risk before trading. "
                "Market closed hone par analysis sirf reference hai; "
                "next session gap risk ho sakta hai. "
                "Participant positions are daily aggregate data. "
                "Exit conditions require manual monitoring. "
                "This API does not place or manage broker orders."
            ),
            "updated_at": current_time.isoformat(),
        }

    except HTTPException:
        raise

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=(
                "Combined analysis unavailable: "
                + str(error)
            ),
        )


# =========================================================
# MARKET MOOD CHANGE + EXIT ALERT API
# =========================================================

@app.get("/api/market/alerts")
def market_alerts(
    symbol: str = "NIFTY",
    position: str = "NONE",
    entry: float = None,
    stop_loss: float = None,
    target: float = None,
):
    symbol = normalize_symbol(symbol)
    position = str(position).upper().strip()

    if position not in ["NONE", "CALL", "PUT"]:
        raise HTTPException(
            status_code=400,
            detail="Position must be NONE, CALL or PUT.",
        )

    alerts = []

    try:
        market = combined_market_analysis(symbol)

        mood = {
            "signal": market.get("signal"),
            "direction": market.get("direction"),
            "daily": market.get("confirmation", {}).get(
                "daily", {}
            ),
            "one_hour": market.get("confirmation", {}).get(
                "one_hour", {}
            ),
            "fifteen_minute": market.get("confirmation", {}).get(
                "fifteen_minute", {}
            ),
        }

        previous = MOOD_HISTORY.get(symbol)

        if previous is None:
            mood_status = "INITIALIZED"
        else:
            changed_fields = []

            for key in ["signal", "direction"]:
                if previous.get(key) != mood.get(key):
                    changed_fields.append(key)

            for timeframe in [
                "daily",
                "one_hour",
                "fifteen_minute",
            ]:
                if previous.get(timeframe) != mood.get(timeframe):
                    changed_fields.append(timeframe)

            if changed_fields:
                mood_status = "CHANGED"

                alerts.append({
                    "type": "MARKET_MOOD_CHANGE",
                    "severity": "INFO",
                    "message": (
                        f"{symbol} market mood changed. "
                        f"Changed: {', '.join(changed_fields)}"
                    ),
                    "old_mood": previous,
                    "new_mood": mood,
                    "changed_fields": changed_fields,
                })
            else:
                mood_status = "UNCHANGED"

        MOOD_HISTORY[symbol] = mood

        exit_status = "NOT_MONITORED"
        current_price = None
        freshness = None

        if position in ["CALL", "PUT"]:
            entry_value = safe_number(entry)
            sl_value = safe_number(stop_loss)
            target_value = safe_number(target)

            if (
                entry_value is None
                or sl_value is None
                or target_value is None
                or entry_value <= 0
                or sl_value <= 0
                or target_value <= 0
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "CALL/PUT position ke liye valid entry, "
                        "stop_loss aur target dena zaroori hai."
                    ),
                )

            if position == "CALL" and not (
                sl_value < entry_value < target_value
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "CALL ke liye Stop Loss < Entry < Target hona chahiye."
                    ),
                )

            if position == "PUT" and not (
                target_value < entry_value < sl_value
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "PUT ke liye Target < Entry < Stop Loss hona chahiye."
                    ),
                )

            quote = get_quote_snapshot(symbol)

            current_price = quote["price"]
            freshness = quote["freshness"]

            if not quote["connected"]:
                exit_status = "PRICE_UNAVAILABLE"

            elif not freshness["fresh"]:
                exit_status = "PRICE_NOT_VERIFIED"

            else:
                exit_reason = None

                if position == "CALL":
                    if current_price <= sl_value:
                        exit_reason = "STOP_LOSS_HIT"
                    elif current_price >= target_value:
                        exit_reason = "TARGET_HIT"

                elif position == "PUT":
                    if current_price >= sl_value:
                        exit_reason = "STOP_LOSS_HIT"
                    elif current_price <= target_value:
                        exit_reason = "TARGET_HIT"

                alert_key = (
                    symbol,
                    position,
                    entry_value,
                    sl_value,
                    target_value,
                )

                if exit_reason:
                    exit_status = exit_reason

                    if ALERT_STATE.get(alert_key) != exit_reason:
                        ALERT_STATE[alert_key] = exit_reason

                        alerts.append({
                            "type": "EXIT_ALERT",
                            "severity": "WARNING",
                            "status": exit_reason,
                            "symbol": symbol,
                            "position": position,
                            "current_price": current_price,
                            "entry": entry_value,
                            "stop_loss": sl_value,
                            "target": target_value,
                            "message": (
                                f"{symbol} {position}: {exit_reason}. "
                                "Apni position turant check karein."
                            ),
                        })
                else:
                    exit_status = "POSITION_ACTIVE"
                    ALERT_STATE.pop(alert_key, None)

        return {
            "symbol": symbol,
            "status": "SUCCESS",
            "mood_status": mood_status,
            "current_mood": mood,
            "position": position,
            "current_price": current_price,
            "quote_freshness": freshness,
            "exit_status": exit_status,
            "alerts": alerts,
            "alert_count": len(alerts),
            "updated_at": now_ist().isoformat(),
            "note": (
                "Alerts tabhi update honge jab is API ko call kiya jayega. "
                "Mood history server restart par reset ho sakti hai. "
                "Exit alerts ke liye fresh recognized quote timestamp "
                "zaroori hai. Ye alerts informational hain; "
                "broker orders automatically place nahi hote."
            ),
        }

    except HTTPException:
        raise

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Market alert check failed: {str(error)}",
        )


# =========================================================
# INSTITUTIONAL API
# =========================================================

@app.get("/api/market/institutional")
def institutional_api():
    try:
        raw_data = get_institutional_data() or {}

        summary = get_institutional_summary("NIFTY")

        return {
            **raw_data,
            "institutional_summary": summary,
            "participant_summary": summary.get(
                "participant_summary",
                {},
            ),
        }

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=(
                "Institutional data unavailable: "
                + str(error)
            ),
        )



# =========================================================
# GEMINI AI MARKET ANALYSIS
# =========================================================

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL",
    "gemini-3.5-flash-lite",
)


@app.get("/api/market/ai-analysis")
def ai_market_analysis(symbol: str = "NIFTY"):
    symbol = normalize_symbol(symbol)

    # First get the original market analysis.
    # AI failure must not affect normal market analysis.
    market_data = combined_market_analysis(symbol)

    if not GEMINI_API_KEY:
        return {
            "symbol": symbol,
            "status": "AI_UNAVAILABLE",
            "original_signal": market_data["signal"],
            "original_direction": market_data["direction"],
            "market_analysis": market_data,
            "ai_analysis_hindi": (
                "AI सेवा उपलब्ध नहीं है। "
                "नीचे दिया गया मूल Market Analysis देखें।"
            ),
            "ai_model": GEMINI_MODEL,
            "updated_at": now_ist().isoformat(),
        }

    prompt = f"""
You are a professional Indian stock market analysis assistant.

Explain the following NIFTY/SENSEX analysis in simple Hindi.

IMPORTANT RULES:
1. Do not change the original signal.
2. Do not invent entry, target or stop loss.
3. If signal is WAIT, clearly say WAIT.
4. Explain Daily, 1 Hour and 15 Minute trends.
5. Explain market risk and uncertainty.
6. Mention that index levels are not option premiums.
7. Never guarantee profit.
8. Keep the answer short and practical.
9. Explain overnight gap risk.
10. If entry_allowed is false, clearly say a new entry is not verified.

Market data:
{market_data}

Write the answer in Hindi.
"""

    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{GEMINI_MODEL}:generateContent"
    )

    try:
        response = requests.post(
            url,
            headers={
                "x-goog-api-key": GEMINI_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "contents": [
                    {
                        "parts": [
                            {"text": prompt}
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": 1000,
                },
            },
            timeout=(10, 90),
        )

        if response.status_code != 200:
            return {
                "symbol": symbol,
                "status": "AI_UNAVAILABLE",
                "original_signal": market_data["signal"],
                "original_direction": market_data["direction"],
                "market_analysis": market_data,
                "ai_analysis_hindi": (
                    "Gemini अभी उपलब्ध नहीं है। "
                    "मूल Market Analysis नीचे दिया गया है।"
                ),
                "ai_model": GEMINI_MODEL,
                "ai_error_status": response.status_code,
                "updated_at": now_ist().isoformat(),
            }

        result = response.json()
        candidates = result.get("candidates", [])

        if not candidates:
            raise RuntimeError("Gemini returned no analysis.")

        parts = (
            candidates[0]
            .get("content", {})
            .get("parts", [])
        )

        ai_text = "\n".join(
            part.get("text", "")
            for part in parts
            if part.get("text")
        ).strip()

        if not ai_text:
            raise RuntimeError("Gemini returned empty analysis.")

        return {
            "symbol": symbol,
            "status": "AI_ANALYSIS_SUCCESS",
            "original_signal": market_data["signal"],
            "original_direction": market_data["direction"],
            "market_analysis": market_data,
            "ai_analysis_hindi": ai_text,
            "ai_model": GEMINI_MODEL,
            "updated_at": now_ist().isoformat(),
        }

    except Exception as error:
        return {
            "symbol": symbol,
            "status": "AI_UNAVAILABLE",
            "original_signal": market_data["signal"],
            "original_direction": market_data["direction"],
            "market_analysis": market_data,
            "ai_analysis_hindi": (
                "AI सेवा में अस्थायी समस्या है। "
                "मूल Market Analysis नीचे दिया गया है।"
            ),
            "ai_model": GEMINI_MODEL,
            "ai_error": str(error),
            "updated_at": now_ist().isoformat(),
        }
# =========================================================
# NIFTY OPTION CHAIN API
# =========================================================

@app.get("/api/market/option-chain")
def option_chain_api(
    symbol: str = "NIFTY",
    expiry: str = None,
):
    symbol = symbol.upper().strip()

    if symbol != "NIFTY":
        raise HTTPException(
            status_code=400,
            detail="Currently only NIFTY Option Chain is supported.",
        )

    result = get_option_chain(symbol, expiry)

    if result.get("status") != "SUCCESS":
        result["trading_signal_allowed"] = False
        return result

    result["trading_signal_allowed"] = bool(
        result.get("live", False)
    )

    return result
# =========================================================
# ANGEL ONE NIFTY OPTION CONTRACTS API
# =========================================================

@app.get("/api/market/option-contracts")
def option_contracts_api(
    spot: float,
    expiry: str = None,
    strike_count: int = 10,
):
    result = get_nifty_option_contracts(
        spot=spot,
        expiry=expiry,
        strike_count=strike_count,
    )

    if result.get("status") != "SUCCESS":
        result["trading_signal_allowed"] = False

    return result
# =========================================================
# ANGEL ONE LIVE OPTION WEBSOCKET APIs
# =========================================================

@app.get("/api/market/option-ws/start")
def start_option_ws(
    spot: float,
    expiry: str = None,
    strike_count: int = 10,
):
    try:
        contracts = get_nifty_option_contracts(
            spot=spot,
            expiry=expiry,
            strike_count=strike_count,
        )

        if contracts.get("status") != "SUCCESS":
            return {
                "status": "ERROR",
                "live": False,
                "trading_signal_allowed": False,
                "contracts": contracts,
            }

        smart_api = connect_angel()

        ws_result = start_nifty_option_websocket(
            smart_api,
            contracts,
        )

        return {
            "status": ws_result.get("status"),
            "websocket": ws_result,
            "symbol": "NIFTY",
            "expiry": contracts.get("expiry"),
            "atm_strike": contracts.get("atm_strike"),
            "contract_count": contracts.get("contract_count"),
            "live": False,
            "trading_signal_allowed": False,
            "note": (
                "Connection started. Live data must be "
                "verified separately."
            ),
        }

    except Exception as error:
        return {
            "status": "ERROR",
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }


@app.get("/api/market/option-ws/live")
def live_option_ws():
    try:
        result = get_live_option_quotes()

        current_time = now_ist()
        fresh_quotes = []

        for quote in result.get("quotes", []):
            received_at = parse_datetime(
                quote.get("received_at")
            )

            if received_at is None:
                continue

            age = (
                current_time - received_at
            ).total_seconds()

            if 0 <= age <= 180:
                fresh_quotes.append(quote)

        live = (
            result.get("status") == "RECEIVING_DATA"
            and len(fresh_quotes) > 0
        )

        return {
            "status": result.get("status"),
            "symbol": "NIFTY",
            "quote_count": len(fresh_quotes),
            "quotes": fresh_quotes,
            "live": live,
            "trading_signal_allowed": False,
            "updated_at": current_time.isoformat(),
            "note": (
                "Live status requires fresh WebSocket "
                "quotes. Values must be validated before "
                "using them for trading."
            ),
        }

    except Exception as error:
        return {
            "status": "ERROR",
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }
# =========================================================
# VWAP AND VOLUME PROFILE API - NIFTY FUTURES
# =========================================================

@app.get("/api/market/vwap-volume-profile")
def vwap_volume_profile_api(
    symbol: str = "NIFTY",
    timeframe: str = "15m",
    bin_size: float = 10,
):
    symbol = normalize_symbol(symbol)
    timeframe = validate_timeframe(timeframe)

    if symbol != "NIFTY":
        raise HTTPException(
            status_code=400,
            detail=(
                "Abhi VWAP/Volume Profile sirf "
                "NIFTY Futures ke liye available hai."
            ),
        )

    if timeframe not in ["15m", "1h"]:
        raise HTTPException(
            status_code=400,
            detail="VWAP ke liye 15m ya 1h timeframe use karein.",
        )

    if bin_size <= 0:
        raise HTTPException(
            status_code=400,
            detail="bin_size zero se bada hona chahiye.",
        )

    try:
        futures_result = get_nifty_futures_candles(timeframe)

        if futures_result.get("status") != "SUCCESS":
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "timeframe": timeframe,
                "data_source": "NIFTY FUTURES",
                "trading_signal_allowed": False,
                "live": False,
                "message": futures_result.get(
                    "message",
                    "NIFTY Futures data unavailable.",
                ),
            }

        candles = futures_result.get("candles", [])

        if not candles:
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "timeframe": timeframe,
                "data_source": "NIFTY FUTURES",
                "trading_signal_allowed": False,
                "live": False,
                "message": "NIFTY Futures candles unavailable.",
            }

        closed_candles = get_closed_candles(
            candles,
            timeframe,
        )

        if not closed_candles:
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "timeframe": timeframe,
                "data_source": "NIFTY FUTURES",
                "trading_signal_allowed": False,
                "live": False,
                "message": "No completed Futures candles available.",
            }

        result = calculate_vwap_volume_profile(
            closed_candles,
            value_area_percent=70,
            bin_size=bin_size,
        )

        return {
            **result,
            "symbol": "NIFTY",
            "underlying_symbol": "NIFTY",
            "futures_symbol": futures_result.get("symbol"),
            "futures_token": futures_result.get("token"),
            "futures_expiry": futures_result.get("expiry"),
            "timeframe": timeframe,
            "data_source": "NIFTY FUTURES",
            "candle_count": len(closed_candles),
            "live": False,
            "trading_signal_allowed": False,
            "updated_at": now_ist().isoformat(),
            "note": (
                "VWAP aur Volume Profile NIFTY Futures "
                "ke traded volume se calculate kiye gaye hain. "
                "Volume Profile candle-based approximation hai, "
                "tick-level exchange data nahi. "
                "Is result ko akela trading signal na samjhein."
            ),
        }

    except HTTPException:
        raise

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=(
                "VWAP/Volume Profile calculation failed: "
                + str(error)
            ),
        )
# =========================================================
# NIFTY FUTURES CONTRACT API
# =========================================================

@app.get("/api/market/futures-contract")
def nifty_futures_contract_api(expiry: str = None):

    result = get_nifty_futures_contract(expiry=expiry)

    return {
        **result,
        "updated_at": now_ist().isoformat(),
        "trading_signal_allowed": False,
    }
# =========================================================
# NIFTY FUTURES CANDLE VOLUME TEST
# =========================================================

@app.get("/api/market/futures-volume-test")
def futures_volume_test(timeframe: str = "15m"):

    if timeframe not in ["15m", "1h", "1d"]:
        raise HTTPException(
            status_code=400,
            detail="Invalid timeframe"
        )

    result = get_nifty_futures_candles(timeframe)

    candles = result.get("candles", [])

    return {
        "status": result.get("status"),
        "symbol": result.get("symbol"),
        "token": result.get("token"),
        "expiry": result.get("expiry"),
        "timeframe": timeframe,
        "candle_count": len(candles),
        "last_10_candles": candles[-10:],
        "total_volume": result.get("total_volume", 0),
        "live": False,
        "trading_signal_allowed": False,
        "updated_at": now_ist().isoformat(),
    }
# =========================================================
# NIFTY OPTION IV AND GREEKS API
# =========================================================

@app.get("/api/market/option-greeks")
def option_greeks_api(expiry: str):
    try:
        smart_api = connect_angel()

        result = get_nifty_option_greeks(
            smart_api,
            expiry,
        )

        result["trading_signal_allowed"] = False

        return result

    except Exception as error:
        return {
            "status": "ERROR",
            "symbol": "NIFTY",
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }
