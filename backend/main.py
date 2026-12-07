
from algo_strategy import router as algo_strategy_router
from algo_strategy_v3 import router as algo_v3_router
from trading_tools import router as trading_tools_router

import copy
import math
import os
import time as time_module
from datetime import datetime, time, timedelta
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from angel_option_chain import (
    get_nifty_option_contracts,
    get_nifty_futures_contract,
    get_nifty_option_greeks,
    start_nifty_option_websocket,
    get_live_option_quotes,
)
from indicators import calculate_indicators
from institutional_data import get_institutional_data
from market_data import (
    get_market_status,
    get_market_quote,
    get_historical_candles,
    calculate_vwap_volume_profile,
    get_nifty_futures_candles,
    get_index_futures_candles,
)
from option_chain import get_option_chain
from signals import generate_signal
from smartapi_client import connect_angel


IST = ZoneInfo("Asia/Kolkata")
APP_TITLE = "NIFTY SENSEX Trading API"
SUPPORTED_SYMBOLS = ("NIFTY", "SENSEX")
TIMEFRAME_LABELS = {"15m": "15 Minute", "1h": "1 Hour", "1d": "Daily"}
QUOTE_MAX_AGE_SECONDS = 180
QUOTE_FUTURE_TOLERANCE_SECONDS = 60

ANALYSIS_CACHE = {}
ANALYSIS_CACHE_LOCK = RLock()
ANALYSIS_KEY_LOCKS = {}
ANALYSIS_CACHE_TTL = {"15m": 300, "1h": 900, "1d": 3600}

INSTITUTIONAL_SUMMARY_CACHE = {}
INSTITUTIONAL_CACHE_LOCK = RLock()
INSTITUTIONAL_CACHE_TTL = 300

MOOD_HISTORY = {}
ALERT_STATE = {}


app = FastAPI(title=APP_TITLE)

# Existing Algo V2
app.include_router(algo_strategy_router)

# New Algo V3
app.include_router(algo_v3_router)

# Trading tools
app.include_router(trading_tools_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


FRONTEND_FILE = Path(__file__).resolve().parent.parent / "index.html"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()


# ---------------------------------------------------------------------
# Common helpers
# ---------------------------------------------------------------------

def now_ist():
    return datetime.now(IST)


def safe_number(value):
    try:
        if value is None or value == "":
            return None
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None



def parse_datetime(value):
    if value is None or value == "":
        return None

    try:
        if isinstance(value, (int, float)):
            stamp = float(value)

            if not math.isfinite(stamp):
                return None

            if stamp > 100_000_000_000:
                stamp /= 1000

            return datetime.fromtimestamp(
                stamp,
                tz=IST,
            )

        text = str(value).strip()

        if not text:
            return None

        parsed = None

        try:
            parsed = datetime.fromisoformat(
                text.replace("Z", "+00:00")
            )
        except (ValueError, TypeError):
            pass

        if parsed is None:
            formats = (
                "%d-%b-%Y %H:%M:%S",
                "%d-%b-%Y %H:%M",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
            )

            for fmt in formats:
                try:
                    parsed = datetime.strptime(
                        text,
                        fmt,
                    )
                    break
                except ValueError:
                    continue

        if parsed is None:
            return None

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)

        return parsed.astimezone(IST)

    except (
        ValueError,
        TypeError,
        OverflowError,
        OSError,
    ):
        return None


def extract_quote_timestamp(data):
    if not isinstance(data, dict):
        return None

    fields = (
        "exchFeedTime",
        "exch_feed_time",
        "exchange_timestamp",
        "exchangeTimestamp",
        "exchTradeTime",
        "exch_trade_time",
        "last_traded_timestamp",
        "lastTradeTime",
        "timestamp",
        "trade_timestamp",
        "feed_time",
    )

    for field in fields:
        parsed = parse_datetime(data.get(field))

        if parsed is not None:
            return parsed

    nested = data.get("data")

    if isinstance(nested, dict):
        return extract_quote_timestamp(nested)

    return None

def get_quote_freshness(data, current_time=None):
    current_time = current_time or now_ist()
    quote_time = extract_quote_timestamp(data)
    if quote_time is None:
        return {
            "status": "UNKNOWN", "timestamp": None,
            "age_seconds": None, "fresh": False,
        }

    age = (current_time - quote_time).total_seconds()
    if age < -QUOTE_FUTURE_TOLERANCE_SECONDS:
        return {
            "status": "INVALID_TIMESTAMP",
            "timestamp": quote_time.isoformat(),
            "age_seconds": round(age, 2),
            "fresh": False,
        }

    age = max(0, age)
    fresh = age <= QUOTE_MAX_AGE_SECONDS
    return {
        "status": "FRESH" if fresh else "STALE",
        "timestamp": quote_time.isoformat(),
        "age_seconds": round(age, 2),
        "fresh": fresh,
    }



def get_quote_snapshot(symbol, current_time=None):
    current_time = current_time or now_ist()

    try:
        result = get_market_quote(symbol) or {}
    except Exception as exc:
        result = {
            "status": "DATA_UNAVAILABLE",
            "message": safe_error(exc),
        }

    if not isinstance(result, dict):
        result = {}

    data = result.get("data") or {}
    if not isinstance(data, dict):
        data = {}

    price = safe_number(
        result.get("price")
        or data.get("ltp")
        or data.get("last_traded_price")
        or result.get("ltp")
    )

    connected = (
        result.get("status") == "QUOTE_RECEIVED"
        and price is not None
        and price > 0
    )

    freshness = get_quote_freshness(result, current_time)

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
    value = str(symbol or "").upper().strip()
    if value not in SUPPORTED_SYMBOLS:
        raise HTTPException(400, "Invalid symbol. Use NIFTY or SENSEX.")
    return value


def validate_timeframe(timeframe):
    value = str(timeframe or "").strip()
    if value not in TIMEFRAME_LABELS:
        raise HTTPException(400, "Invalid timeframe. Use 15m, 1h or 1d.")
    return value


def safe_error(exc):
    return str(exc)[:500]


# ---------------------------------------------------------------------
# Home, health, status, overview
# ---------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def home():
    if FRONTEND_FILE.is_file():
        return FileResponse(FRONTEND_FILE)
    return {"message": "NIFTY SENSEX API is running", "status": "ok"}


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": APP_TITLE,
        "updated_at": now_ist().isoformat(),
    }


@app.get("/api/status")
def status():
    current_time = now_ist()

    try:
        broker = get_market_status() or {}
        if not isinstance(broker, dict):
            broker = {}
    except Exception as exc:
        broker = {
            "connected": False,
            "mode": "ERROR",
            "message": safe_error(exc),
        }

    markets = {}

    for symbol in SUPPORTED_SYMBOLS:
        quote = get_quote_snapshot(symbol, current_time)
        raw = quote.get("raw") or {}

        if not isinstance(raw, dict):
            raw = {}

        quote_ok = (
            quote.get("connected") is True
            and quote.get("price") is not None
        )

        markets[symbol] = {
            "status": "QUOTE_RECEIVED" if quote_ok else "DATA_UNAVAILABLE",
            "price": quote.get("price"),
            "quote_freshness": quote.get("freshness"),
            "message": raw.get("message", "No message returned"),
        }

    broker_connected = all(
        markets[s]["status"] == "QUOTE_RECEIVED"
        for s in SUPPORTED_SYMBOLS
    )

    quote_data_available = broker_connected

    all_quotes_fresh = all(
        markets[s]["quote_freshness"]["fresh"]
        for s in SUPPORTED_SYMBOLS
    )

    session_open = market_is_open(current_time)

    live_data = (
        broker_connected
        and quote_data_available
        and all_quotes_fresh
        and session_open
    )

    return {
        "mode": "BROKER_CONNECTED" if broker_connected else "DEMO",
        "message": (
            "Both index quotes received"
            if broker_connected
            else "Angel One quote request failed. Check market messages."
        ),
        "nifty": markets["NIFTY"]["status"],
        "sensex": markets["SENSEX"]["status"],
        "markets": markets,
        "broker_connected": broker_connected,
        "market_session_open": session_open,
        "quote_data_available": quote_data_available,
        "quote_freshness_verified": all_quotes_fresh,
        "live_data": live_data,
        "live_data_status": "LIVE" if live_data else "NOT_VERIFIED",
        "updated_at": current_time.isoformat(),
        "note": (
            "LIVE requires broker connection, open session and fresh "
            "exchange timestamps. Exchange holidays are not independently checked."
        ),
    }



# ---------------------------------------------------------------------
# Closed candle filtering
# ---------------------------------------------------------------------

def get_closed_candles(candles, timeframe):
    if timeframe not in ("15m", "1h", "1d"):
        raise ValueError("Unsupported timeframe")

    durations = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1)}
    current_time = now_ist()
    closed = []

    for candle in candles or []:
        if not isinstance(candle, dict):
            continue

        candle_time = parse_datetime(candle.get("time"))
        if candle_time is None:
            continue

        market_close = datetime.combine(
            candle_time.date(), time(15, 30), tzinfo=IST
        )

        if timeframe == "1d":
            candle_end = market_close
        else:
            candle_end = min(candle_time + durations[timeframe], market_close)

        if candle_end <= current_time:
            closed.append(candle)

    closed.sort(
        key=lambda item: (
            parse_datetime(item.get("time"))
            or datetime.min.replace(tzinfo=IST)
        )
    )

    if not closed:
        raise RuntimeError(f"No completed candles available for {timeframe}")

    return closed


# ---------------------------------------------------------------------
# Futures volume confirmation
# ---------------------------------------------------------------------

def get_futures_volume_confirmation(symbol, timeframe, index_candles):
    result = {
        "status": "UNAVAILABLE",
        "confirmed": False,
        "volume": None,
        "average_volume_20": None,
        "volume_ratio": None,
        "volume_signal": "UNAVAILABLE",
        "futures_symbol": None,
        "futures_expiry": None,
        "candle_time": None,
        "note": "Futures volume confirmation unavailable.",
    }

    try:
        if timeframe not in ("15m", "1h", "1d"):
            result["note"] = "Unsupported timeframe."
            return result

        futures_data = get_index_futures_candles(symbol, timeframe)
        if not isinstance(futures_data, dict):
            result["note"] = "Invalid futures data response."
            return result

        result["futures_symbol"] = futures_data.get("symbol")
        result["futures_expiry"] = futures_data.get("expiry")

        if futures_data.get("status") != "SUCCESS":
            result["note"] = futures_data.get(
                "message", "Futures candles unavailable."
            )
            return result

        futures_candles = get_closed_candles(
            futures_data.get("candles") or [], timeframe
        )
        closed_index = get_closed_candles(index_candles or [], timeframe)

        if len(futures_candles) < 21:
            result["status"] = "INSUFFICIENT_DATA"
            result["note"] = "At least 21 completed futures candles are required."
            return result

        if not closed_index:
            result["status"] = "INSUFFICIENT_DATA"
            result["note"] = "No completed index candles available."
            return result

        def candle_key(candle):
            candle_time = parse_datetime(candle.get("time"))
            if candle_time is None:
                return None
            return candle_time.date() if timeframe == "1d" else candle_time

        futures_map = {}
        for position, candle in enumerate(futures_candles):
            key = candle_key(candle)
            if key is not None:
                futures_map[key] = position

        index_keys = {
            candle_key(candle)
            for candle in closed_index
            if candle_key(candle) is not None
        }

        common_keys = set(futures_map.keys()) & index_keys
        if not common_keys:
            result["status"] = "MISALIGNED"
            result["note"] = (
                "No common completed candle timestamp found "
                "between index and futures data."
            )
            return result

        matched_key = max(common_keys)
        matched_position = futures_map[matched_key]
        matched_candle = futures_candles[matched_position]

        matched_time = parse_datetime(matched_candle.get("time"))
        latest_futures_time = parse_datetime(futures_candles[-1].get("time"))
        latest_index_time = parse_datetime(closed_index[-1].get("time"))

        if (
            matched_time is None
            or latest_futures_time is None
            or latest_index_time is None
        ):
            result["status"] = "MISALIGNED"
            result["note"] = "Candle timestamps could not be verified."
            return result

        if timeframe == "1d":
            latest_gap_days = abs(
                (latest_futures_time.date() - latest_index_time.date()).days
            )
            if latest_gap_days > 3:
                result["status"] = "MISALIGNED"
                result["note"] = "Index and futures daily data are too far apart."
                return result
        else:
            interval_seconds = {"15m": 900, "1h": 3600}[timeframe]
            latest_gap_seconds = abs(
                (latest_futures_time - latest_index_time).total_seconds()
            )
            if latest_gap_seconds > interval_seconds:
                result["status"] = "MISALIGNED"
                result["note"] = (
                    "Index and futures latest candles are too far apart."
                )
                return result

        if matched_position < 20:
            result["status"] = "INSUFFICIENT_DATA"
            result["note"] = (
                "20 previous completed futures candles are not available "
                "before the matched candle."
            )
            return result

        current_volume = safe_number(matched_candle.get("volume"))
        previous_candles = futures_candles[
            matched_position - 20:matched_position
        ]
        previous_volumes = [
            safe_number(candle.get("volume"))
            for candle in previous_candles
        ]

        if current_volume is None or current_volume <= 0:
            result["status"] = "INVALID_VOLUME"
            result["note"] = "Matched futures candle has no valid volume."
            return result

        if (
            len(previous_volumes) != 20
            or any(value is None or value < 0 for value in previous_volumes)
        ):
            result["status"] = "INVALID_VOLUME"
            result["note"] = "Previous 20 futures candle volumes are incomplete."
            return result

        average_volume = sum(previous_volumes) / 20
        if average_volume <= 0:
            result["status"] = "INVALID_AVERAGE"
            result["note"] = "Previous 20-candle average volume is zero."
            return result

        ratio = current_volume / average_volume
        confirmed = ratio >= 1.0

        result.update({
            "status": "CONFIRMED" if confirmed else "LOW_VOLUME",
            "confirmed": confirmed,
            "volume": current_volume,
            "average_volume_20": round(average_volume, 2),
            "volume_ratio": round(ratio, 3),
            "volume_signal": "CONFIRMED" if confirmed else "LOW_VOLUME",
            "candle_time": matched_time.isoformat(),
            "note": (
                "Volume calculated from the latest common completed "
                "index/futures candle and compared with the previous "
                "20 completed futures candles. Historical candle volume, "
                "not real-time tick volume."
            ),
        })
        return result

    except Exception as exc:
        result["status"] = "ERROR"
        result["note"] = safe_error(exc)
        return result


# ---------------------------------------------------------------------
# Timeframe analysis with cache and single-flight lock
# ---------------------------------------------------------------------

def _analyze_timeframe_uncached(symbol, timeframe):
    candle_result = get_historical_candles(symbol, timeframe)

    if isinstance(candle_result, dict):
        if candle_result.get("status") != "SUCCESS":
            raise RuntimeError(
                candle_result.get(
                    "message",
                    "Historical candle data unavailable"
                )
            )
        candles = candle_result.get("candles") or []
    else:
        candles = candle_result or []

    if not isinstance(candles, list) or not candles:
        raise RuntimeError(
            f"No historical candles available for {symbol} {timeframe}"
        )

    candles = get_closed_candles(candles, timeframe)
    if len(candles) < 50:
        raise RuntimeError(
            f"Insufficient completed candles: {len(candles)}; minimum 50 required"
        )

    indicators = calculate_indicators(candles)

    if not isinstance(indicators, dict) or indicators.get("error"):
        raise RuntimeError(
            indicators.get("error", "Invalid indicator response")
            if isinstance(indicators, dict)
            else "Invalid indicator response"
        )

    required = (
        "close", "ema_20", "ema_50", "rsi",
        "macd", "macd_signal", "atr", "adx",
    )
    values = {
        key: safe_number(indicators.get(key))
        for key in required
    }
    missing = [key for key, value in values.items() if value is None]
    if missing:
        raise RuntimeError(
            "Invalid or missing indicators: " + ", ".join(missing)
        )

    price = values["close"]
    ema20 = values["ema_20"]
    ema50 = values["ema_50"]
    rsi = values["rsi"]
    macd = values["macd"]
    macd_signal = values["macd_signal"]
    atr = values["atr"]
    adx = values["adx"]

    if price <= 0 or atr <= 0 or not 0 <= rsi <= 100 or adx < 0:
        raise RuntimeError("Indicator values are outside valid ranges")

    volume_confirmation = get_futures_volume_confirmation(
        symbol, timeframe, candles
    )
    volume_ratio = safe_number(volume_confirmation.get("volume_ratio"))
    volume_signal = volume_confirmation.get(
        "volume_signal", "UNAVAILABLE"
    )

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

    signal = copy.deepcopy(signal)
    signal["entry"] = signal.get(
        "entry_price", signal.get("entry")
    )

    if not volume_confirmation.get("confirmed"):
        signal.update({
            "signal": "WAIT",
            "action": "WAIT",
            "reason": (
                "Futures volume confirmation not available "
                "or below average."
            ),
            "trading_signal_allowed": False,
        })

    if price > ema20 > ema50 and macd > macd_signal:
        direction = "BULLISH"
    elif price < ema20 < ema50 and macd < macd_signal:
        direction = "BEARISH"
    else:
        direction = "NEUTRAL"

    latest_candle_time = parse_datetime(candles[-1].get("time"))
    market_open = market_is_open()

    data_label = (
    "PREVIOUS SESSION DATA"
    if (
        not market_open
        or latest_candle_time is None
        or latest_candle_time.date() < now_ist().date()
    )
    else "HISTORICAL DATA - LIVE NOT VERIFIED"
)

    return {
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
            "volume": volume_confirmation.get("volume"),
            "average_volume_20": volume_confirmation.get("average_volume_20"),
            "volume_ratio": volume_ratio,
            "volume_signal": volume_signal,
            "volume_available": volume_confirmation.get("confirmed", False),
        },
        "futures_volume_confirmation": volume_confirmation,
        "signal": signal,
        "candle_confirmation": "CLOSED_CANDLES_ONLY",
        "data_label": data_label,
        "last_candle_time": (
            latest_candle_time.isoformat()
            if latest_candle_time else None
        ),
        "live": False,
        "trading_signal_allowed": False,
    }


def analyze_timeframe(symbol, timeframe):
    symbol = normalize_symbol(symbol)
    timeframe = validate_timeframe(timeframe)
    cache_key = (symbol, timeframe)

    with ANALYSIS_CACHE_LOCK:
        key_lock = ANALYSIS_KEY_LOCKS.get(cache_key)
        if key_lock is None:
            key_lock = RLock()
            ANALYSIS_KEY_LOCKS[cache_key] = key_lock

    # Prevent simultaneous duplicate upstream fetches for the same timeframe.
    with key_lock:
        with ANALYSIS_CACHE_LOCK:
            cached = ANALYSIS_CACHE.get(cache_key)
            if (
                cached
                and time_module.monotonic() - cached["saved_at"]
                < ANALYSIS_CACHE_TTL[timeframe]
            ):
                return copy.deepcopy(cached["data"])

        result = _analyze_timeframe_uncached(symbol, timeframe)

        with ANALYSIS_CACHE_LOCK:
            ANALYSIS_CACHE[cache_key] = {
                "saved_at": time_module.monotonic(),
                "data": copy.deepcopy(result),
            }

        return result


# ---------------------------------------------------------------------
# Institutional summaries
# ---------------------------------------------------------------------

def build_participant_summary(participant_data):
    if not isinstance(participant_data, dict):
        return {
            "status": "UNAVAILABLE",
            "note": "Participant data unavailable.",
        }

    status_value = participant_data.get("status", "UNAVAILABLE")
    rows = participant_data.get("data") or []

    if status_value != "CONNECTED" or not isinstance(rows, list) or not rows:
        return {
            "status": status_value,
            "date": participant_data.get("date"),
            "participants": {},
            "note": "Valid participant-wise data unavailable.",
        }

    participants = {}

    for row in rows:
        if not isinstance(row, dict):
            continue

        name = str(row.get("participant", "")).upper().strip()
        if name not in ("FII", "DII", "PRO", "CLIENT"):
            continue

        long_value = safe_number(row.get("future_index_long"))
        short_value = safe_number(row.get("future_index_short"))
        total = (
            long_value + short_value
            if long_value is not None and short_value is not None
            else None
        )

        participants[name] = {
            "future_index_long": long_value,
            "future_index_short": short_value,
            "long_percent": (
                round(long_value / total * 100, 2)
                if total and long_value is not None else None
            ),
            "short_percent": (
                round(short_value / total * 100, 2)
                if total and short_value is not None else None
            ),
            "long_short_ratio": (
                round(long_value / short_value, 2)
                if short_value and long_value is not None else None
            ),
            "net_index_futures": safe_number(row.get("net_index_futures")),
            "net_stock_futures": safe_number(row.get("net_stock_futures")),
            "net_index_options": safe_number(row.get("net_index_options")),
            "total_long_contracts": safe_number(row.get("total_long_contracts")),
            "total_short_contracts": safe_number(row.get("total_short_contracts")),
        }

    def position(value):
        if value is None:
            return "UNKNOWN"
        if value > 0:
            return "NET_LONG"
        if value < 0:
            return "NET_SHORT"
        return "NEUTRAL"

    fii_net = participants.get("FII", {}).get("net_index_futures")
    dii_net = participants.get("DII", {}).get("net_index_futures")

    return {
        "status": "CONNECTED",
        "date": participant_data.get("date"),
        "unit": participant_data.get("unit", "contracts"),
        "participants": participants,
        "interpretation": {
            "fii_index_futures": position(fii_net),
            "dii_index_futures": position(dii_net),
            "fii_net_index_futures": fii_net,
            "dii_net_index_futures": dii_net,
            "options_direction": "NOT_DETERMINED",
        },
        "note": (
            "Daily aggregate derivative positions; index futures may include "
            "multiple indices and are not NIFTY-only or SENSEX-only positions."
        ),
    }


def build_institutional_summary_from_data(data):
    if not isinstance(data, dict):
        raise RuntimeError("Invalid institutional data response")

    fii_data = data.get("fii_dii") or {}
    rows = fii_data.get("data") or []
    fii_net = None
    dii_net = None
    report_date = None

    for row in rows:
        if not isinstance(row, dict):
            continue

        category = str(row.get("category", "")).upper()
        net = safe_number(row.get("net_value_cr"))
        if net is None:
            continue

        if "FII" in category or "FPI" in category:
            fii_net = net
            report_date = row.get("date") or report_date
        elif "DII" in category:
            dii_net = net
            report_date = row.get("date") or report_date

    if fii_net is None or dii_net is None:
        bias = "UNKNOWN"
    elif fii_net > 0 and dii_net > 0:
        bias = "BOTH_BUYING"
    elif fii_net < 0 and dii_net < 0:
        bias = "BOTH_SELLING"
    else:
        bias = "MIXED"

    angel = data.get("angel_one") or {}
    oi_data = angel.get("oi_buildup") or {}
    categories = (
        "LONG_BUILT_UP",
        "SHORT_BUILT_UP",
        "SHORT_COVERING",
        "LONG_UNWINDING",
    )

    oi_summary = {}
    for category in categories:
        records = oi_data.get(category) or []
        if not isinstance(records, list):
            records = []

        symbols = [
            item.get("symbol")
            for item in records
            if isinstance(item, dict) and item.get("symbol")
        ]
        oi_summary[category] = {
            "count": len(symbols),
            "symbols": symbols,
        }

    participant_data = data.get("participant_positions") or {}
    participant_summary = build_participant_summary(participant_data)
    oi_available = any(item["count"] for item in oi_summary.values())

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
            "bias": bias,
        },
        "pcr": {
            "status": "UNAVAILABLE",
            "symbol": None,
            "value": None,
            "note": (
                "Verified NIFTY/SENSEX option-chain PCR is not "
                "available from this source."
            ),
        },
        "oi_buildup": {
            "status": "CONNECTED" if oi_available else "UNAVAILABLE",
            "categories": oi_summary,
            "note": (
                "Stock futures buildup lists, not direct "
                "NIFTY or SENSEX index OI."
            ),
        },
        "participant_positions": participant_data,
        "participant_summary": participant_summary,
    }


def get_institutional_summary(symbol):
    symbol = normalize_symbol(symbol)
    now = time_module.monotonic()

    with INSTITUTIONAL_CACHE_LOCK:
        cached = INSTITUTIONAL_SUMMARY_CACHE.get(symbol)
        if (
            cached
            and now - cached["saved_at"] < INSTITUTIONAL_CACHE_TTL
        ):
            return copy.deepcopy(cached["data"])

    try:
        data = get_institutional_data() or {}
        summary = build_institutional_summary_from_data(data)

        with INSTITUTIONAL_CACHE_LOCK:
            INSTITUTIONAL_SUMMARY_CACHE[symbol] = {
                "saved_at": time_module.monotonic(),
                "data": copy.deepcopy(summary),
            }

        return summary

    except Exception as exc:
        return {"status": "UNAVAILABLE", "error": safe_error(exc)}


# ---------------------------------------------------------------------
# Single timeframe analysis
# ---------------------------------------------------------------------

@app.get("/api/market/analysis")
def market_analysis(symbol: str = "NIFTY", timeframe: str = "15m"):
    symbol = normalize_symbol(symbol)
    timeframe = validate_timeframe(timeframe)

    try:
        result = analyze_timeframe(symbol, timeframe)
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "timeframe_label": TIMEFRAME_LABELS[timeframe],
            **result,
            "updated_at": now_ist().isoformat(),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            502,
            f"Market data unavailable: {safe_error(exc)}",
        )


def validate_trade_levels(signal_name, signal_data):
    if not isinstance(signal_data, dict):
        return None

    entry = safe_number(
        signal_data.get("entry_price", signal_data.get("entry"))
    )
    stop_loss = safe_number(signal_data.get("stop_loss"))
    target = safe_number(signal_data.get("target"))

    if any(
        value is None or value <= 0
        for value in (entry, stop_loss, target)
    ):
        return None

    if signal_name == "CALL BIAS":
        if not stop_loss < entry < target:
            return None
    elif signal_name == "PUT BIAS":
        if not target < entry < stop_loss:
            return None
    else:
        return None

    return {
        "entry": entry,
        "entry_price": entry,
        "stop_loss": stop_loss,
        "target": target,
        "risk_reward": signal_data.get("risk_reward"),
    }


# ---------------------------------------------------------------------
# Combined multi-timeframe analysis
# ---------------------------------------------------------------------

@app.get("/api/market/combined")
def combined_market_analysis(symbol: str = "NIFTY"):
    symbol = normalize_symbol(symbol)

    try:
        current_time = now_ist()
        daily = analyze_timeframe(symbol, "1d")
        hourly = analyze_timeframe(symbol, "1h")
        fifteen = analyze_timeframe(symbol, "15m")
        institutional = get_institutional_summary(symbol)

        directions = (
            daily["direction"],
            hourly["direction"],
            fifteen["direction"],
        )
        signals = tuple(
            item.get("signal", "WAIT")
            for item in (daily["signal"], hourly["signal"], fifteen["signal"])
        )

        final_signal = "WAIT"
        reason = (
            "Daily, 1-hour aur 15-minute confirmation "
            "ek direction mein nahi hain."
        )

        if (
            directions == ("BULLISH", "BULLISH", "BULLISH")
            and signals == ("CALL BIAS",) * 3
        ):
            final_signal = "CALL BIAS"
            reason = (
                "Daily, 1-hour aur 15-minute teeno "
                "CALL direction confirm kar rahe hain."
            )
        elif (
            directions == ("BEARISH", "BEARISH", "BEARISH")
            and signals == ("PUT BIAS",) * 3
        ):
            final_signal = "PUT BIAS"
            reason = (
                "Daily, 1-hour aur 15-minute teeno "
                "PUT direction confirm kar rahe hain."
            )

        levels = (
            validate_trade_levels(final_signal, fifteen["signal"])
            if final_signal != "WAIT" else None
        )

        if final_signal != "WAIT" and levels is None:
            final_signal = "WAIT"
            reason = (
                "Trade levels invalid or incomplete. "
                "Fresh confirmation ka intezar karein."
            )

        quote = get_quote_snapshot(symbol, current_time)
        session_open = market_is_open(current_time)

        if (
            session_open
            and (
                not quote["connected"]
                or not quote["freshness"]["fresh"]
            )
        ):
            final_signal = "WAIT"
            levels = None
            reason = (
                "Live quote fresh verify nahi hua. "
                "Safety ke liye signal WAIT rakha gaya hai."
            )

        entry = levels["entry"] if levels else None
        stop_loss = levels["stop_loss"] if levels else None
        target = levels["target"] if levels else None
        risk_reward = levels["risk_reward"] if levels else None

        if final_signal == "CALL BIAS":
            direction = "BULLISH"
            exit_condition = (
                "Stop-loss hit hone par exit evaluate karein; target par profit "
                "booking consider karein. 15-minute candle EMA20 ke neeche "
                "close ho to position re-check karein."
            )
        elif final_signal == "PUT BIAS":
            direction = "BEARISH"
            exit_condition = (
                "Stop-loss hit hone par exit evaluate karein; target par profit "
                "booking consider karein. 15-minute candle EMA20 ke upar "
                "close ho to position re-check karein."
            )
        else:
            direction = "NEUTRAL"
            exit_condition = "WAIT: clear confirmation ka intezar karein."

        confirmation = {
            "daily": {
                "direction": directions[0],
                "signal": signals[0],
            },
            "one_hour": {
                "direction": directions[1],
                "signal": signals[1],
            },
            "fifteen_minute": {
                "direction": directions[2],
                "signal": signals[2],
            },
        }

        entry_allowed = (
            session_open
            and quote["connected"]
            and quote["freshness"]["fresh"]
            and final_signal in ("CALL BIAS", "PUT BIAS")
            and levels is not None
        )

        return {
            "symbol": symbol,
            "signal": final_signal,
            "direction": direction,
            "entry": entry,
            "entry_price": entry,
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
                if entry_allowed else "ANALYSIS_ONLY_OR_WAIT"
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
                "pcr": (
                    "Unavailable until verified option-chain data exists"
                ),
                "oi_buildup": (
                    "Stock futures breadth context, not direct index trigger"
                ),
                "participant_positions": (
                    "Daily aggregate derivative positioning; supporting context only"
                ),
            },
            "timeframes": {
                "daily": daily,
                "one_hour": hourly,
                "fifteen_minute": fifteen,
            },
            "risk_note": (
                "Entry, target and stop-loss are index levels, not option premiums. "
                "These are analytical levels, not guaranteed outcomes. Confirm "
                "live price, liquidity and risk before trading. Market closed "
                "hone par analysis reference hai; next session gap risk ho sakta "
                "hai. Exit conditions need manual monitoring. This API does not "
                "place or manage broker orders."
            ),
            "updated_at": current_time.isoformat(),
        }

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            502,
            "Combined analysis unavailable: " + safe_error(exc),
        )


# ---------------------------------------------------------------------
# Market mood and position alerts
# ---------------------------------------------------------------------

@app.get("/api/market/alerts")
def market_alerts(
    symbol: str = "NIFTY",
    position: str = "NONE",
    entry: float = None,
    stop_loss: float = None,
    target: float = None,
):
    symbol = normalize_symbol(symbol)
    position = str(position or "NONE").upper().strip()

    if position not in ("NONE", "CALL", "PUT"):
        raise HTTPException(400, "Position must be NONE, CALL or PUT.")

    alerts = []

    try:
        market = combined_market_analysis(symbol)

        mood = {
            "signal": market.get("signal"),
            "direction": market.get("direction"),
            "daily": market.get("confirmation", {}).get("daily", {}),
            "one_hour": market.get("confirmation", {}).get("one_hour", {}),
            "fifteen_minute": market.get("confirmation", {}).get(
                "fifteen_minute", {}
            ),
        }

        previous = MOOD_HISTORY.get(symbol)

        if previous is None:
            mood_status = "INITIALIZED"
        else:
            changed = []
            for key in (
                "signal", "direction", "daily",
                "one_hour", "fifteen_minute",
            ):
                if previous.get(key) != mood.get(key):
                    changed.append(key)

            mood_status = "CHANGED" if changed else "UNCHANGED"

            if changed:
                alerts.append({
                    "type": "MARKET_MOOD_CHANGE",
                    "severity": "INFO",
                    "message": (
                        f"{symbol} market mood changed: {', '.join(changed)}"
                    ),
                    "old_mood": previous,
                    "new_mood": mood,
                    "changed_fields": changed,
                })

        MOOD_HISTORY[symbol] = copy.deepcopy(mood)

        exit_status = "NOT_MONITORED"
        current_price = None
        freshness = None

        if position in ("CALL", "PUT"):
            entry_value, sl_value, target_value = map(
                safe_number, (entry, stop_loss, target)
            )

            if any(
                value is None or value <= 0
                for value in (entry_value, sl_value, target_value)
            ):
                raise HTTPException(
                    400,
                    "CALL/PUT position ke liye valid entry, stop_loss aur target zaroori hain.",
                )

            if position == "CALL" and not sl_value < entry_value < target_value:
                raise HTTPException(
                    400,
                    "CALL ke liye Stop Loss < Entry < Target hona chahiye.",
                )

            if position == "PUT" and not target_value < entry_value < sl_value:
                raise HTTPException(
                    400,
                    "PUT ke liye Target < Entry < Stop Loss hona chahiye.",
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
                else:
                    if current_price >= sl_value:
                        exit_reason = "STOP_LOSS_HIT"
                    elif current_price <= target_value:
                        exit_reason = "TARGET_HIT"

                alert_key = (
                    symbol, position, entry_value, sl_value, target_value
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
                                "Apni position check karein."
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
                "Alerts tabhi update hote hain jab API poll hoti hai. Server restart "
                "par mood history reset ho sakti hai. Position monitoring index "
                "level par hai, option premium par nahi. Alerts informational hain; "
                "orders automatically place nahi hote."
            ),
        }

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            502,
            "Market alert check failed: " + safe_error(exc),
        )


# ---------------------------------------------------------------------
# Institutional data API
# ---------------------------------------------------------------------

@app.get("/api/market/institutional")
def institutional_api():
    try:
        raw_data = get_institutional_data() or {}
        if not isinstance(raw_data, dict):
            raise RuntimeError("Invalid institutional data response")

        summary = build_institutional_summary_from_data(raw_data)

        # Reuse the already fetched response; avoid a second network request.
        with INSTITUTIONAL_CACHE_LOCK:
            for symbol in SUPPORTED_SYMBOLS:
                INSTITUTIONAL_SUMMARY_CACHE[symbol] = {
                    "saved_at": time_module.monotonic(),
                    "data": copy.deepcopy(summary),
                }

        return {
            **raw_data,
            "institutional_summary": summary,
            "participant_summary": summary.get(
                "participant_summary", {}
            ),
        }

    except Exception as exc:
        raise HTTPException(
            502,
            "Institutional data unavailable: " + safe_error(exc),
        )


# ---------------------------------------------------------------------
# Gemini AI explanation (AI never overrides the original signal)
# ---------------------------------------------------------------------

@app.get("/api/market/ai-analysis")
def ai_market_analysis(symbol: str = "NIFTY"):
    symbol = normalize_symbol(symbol)
    market_data = combined_market_analysis(symbol)

    if not GEMINI_API_KEY:
        return {
            "symbol": symbol,
            "status": "AI_UNAVAILABLE",
            "original_signal": market_data["signal"],
            "original_direction": market_data["direction"],
            "market_analysis": market_data,
            "ai_analysis_hindi": (
                "AI सेवा उपलब्ध नहीं है। नीचे मूल Market Analysis देखें।"
            ),
            "ai_model": GEMINI_MODEL,
            "updated_at": now_ist().isoformat(),
        }

    prompt = f"""
You are an Indian market analysis assistant. Explain this analysis in simple Hindi.
Do not change the original signal or invent levels. If signal is WAIT, say WAIT.
Explain Daily, 1 Hour and 15 Minute trends, uncertainty, overnight gap risk,
and state clearly that index levels are not option premiums. Never guarantee profit.
If entry_allowed is false, say a new entry is not verified.
Market data:
{market_data}
Answer briefly in Hindi.
"""

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )

    try:
        response = requests.post(
            url,
            headers={
                "x-goog-api-key": GEMINI_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": 1000,
                },
            },
            timeout=(10, 45),
        )

        if response.status_code != 200:
            return {
                "symbol": symbol,
                "status": "AI_UNAVAILABLE",
                "original_signal": market_data["signal"],
                "original_direction": market_data["direction"],
                "market_analysis": market_data,
                "ai_analysis_hindi": (
                    "Gemini अभी उपलब्ध नहीं है। मूल Market Analysis नीचे दिया गया है।"
                ),
                "ai_model": GEMINI_MODEL,
                "ai_error_status": response.status_code,
                "updated_at": now_ist().isoformat(),
            }

        payload = response.json()
        candidates = payload.get("candidates") or []
        parts = (
            candidates[0].get("content", {}).get("parts", [])
            if candidates else []
        )

        answer = "\n".join(
            part.get("text", "")
            for part in parts
            if isinstance(part, dict) and part.get("text")
        ).strip()

        if not answer:
            raise RuntimeError("Gemini returned no text.")

        return {
            "symbol": symbol,
            "status": "AI_ANALYSIS_SUCCESS",
            "original_signal": market_data["signal"],
            "original_direction": market_data["direction"],
            "market_analysis": market_data,
            "ai_analysis_hindi": answer,
            "ai_model": GEMINI_MODEL,
            "updated_at": now_ist().isoformat(),
        }

    except Exception:
        return {
            "symbol": symbol,
            "status": "AI_UNAVAILABLE",
            "original_signal": market_data["signal"],
            "original_direction": market_data["direction"],
            "market_analysis": market_data,
            "ai_analysis_hindi": (
                "AI सेवा में अस्थायी समस्या है। मूल Market Analysis देखें।"
            ),
            "ai_model": GEMINI_MODEL,
            "updated_at": now_ist().isoformat(),
        }


# ---------------------------------------------------------------------
# NIFTY option-chain API
# ---------------------------------------------------------------------

@app.get("/api/market/option-chain")
def option_chain_api(symbol: str = "NIFTY", expiry: str = None):
    symbol = str(symbol or "").upper().strip()

    if symbol != "NIFTY":
        raise HTTPException(
            400,
            "Currently only NIFTY Option Chain is supported.",
        )

    try:
        result = get_option_chain(symbol, expiry)
        if not isinstance(result, dict):
            raise RuntimeError("Invalid option-chain response")

        result["trading_signal_allowed"] = False
        return result

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            502,
            "Option-chain unavailable: " + safe_error(exc),
        )


# ---------------------------------------------------------------------
# Angel One option contracts and websocket
# ---------------------------------------------------------------------

@app.get("/api/market/option-contracts")
def option_contracts_api(
    spot: float = Query(..., gt=0),
    expiry: str = None,
    strike_count: int = Query(10, ge=1, le=50),
):
    if not math.isfinite(spot):
        raise HTTPException(
            400,
            "spot must be a finite positive number.",
        )

    result = get_nifty_option_contracts(
        spot=spot,
        expiry=expiry,
        strike_count=strike_count,
    )

    if not isinstance(result, dict):
        raise HTTPException(
            502,
            "Invalid option-contract response.",
        )

    result["trading_signal_allowed"] = False
    return result


@app.get("/api/market/option-ws/start")
def start_option_ws(
    spot: float = Query(..., gt=0),
    expiry: str = None,
    strike_count: int = Query(10, ge=1, le=50),
):
    if not math.isfinite(spot):
        raise HTTPException(
            400,
            "spot must be a finite positive number.",
        )

    try:
        contracts = get_nifty_option_contracts(
            spot=spot,
            expiry=expiry,
            strike_count=strike_count,
        )

        if (
            not isinstance(contracts, dict)
            or contracts.get("status") != "SUCCESS"
        ):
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
            "status": (
                ws_result.get("status")
                if isinstance(ws_result, dict)
                else "UNKNOWN"
            ),
            "websocket": ws_result,
            "symbol": "NIFTY",
            "expiry": contracts.get("expiry"),
            "atm_strike": contracts.get("atm_strike"),
            "contract_count": contracts.get("contract_count"),
            "live": False,
            "trading_signal_allowed": False,
            "note": (
                "Connection start hone ka response live quotes ki guarantee "
                "nahi hai; /live se verify karein."
            ),
        }

    except Exception as exc:
        return {
            "status": "ERROR",
            "live": False,
            "trading_signal_allowed": False,
            "message": safe_error(exc),
        }


@app.get("/api/market/option-ws/live")
def live_option_ws():
    try:
        result = get_live_option_quotes(max_age_seconds=180)
        if not isinstance(result, dict):
            result = {}

        quotes = result.get("quotes") or []
        fresh_quotes = []
        current_time = now_ist()

        for quote in quotes:
            if not isinstance(quote, dict):
                continue

            received_at = parse_datetime(quote.get("received_at"))
            exchange_at = parse_datetime(
                quote.get(
                    "exchange_timestamp_ist",
                    quote.get("exchange_timestamp"),
                )
            )

            if received_at is None or exchange_at is None:
                continue

            received_age = (current_time - received_at).total_seconds()
            exchange_age = (current_time - exchange_at).total_seconds()

            if (
                -QUOTE_FUTURE_TOLERANCE_SECONDS <= received_age <= 180
                and -QUOTE_FUTURE_TOLERANCE_SECONDS <= exchange_age <= 180
            ):
                fresh_quotes.append(quote)

        live = bool(result.get("live")) and len(fresh_quotes) > 0

        return {
            "status": result.get("status", "NO_DATA"),
            "symbol": "NIFTY",
            "quote_count": len(fresh_quotes),
            "quotes": fresh_quotes,
            "live": live,
            "trading_signal_allowed": False,
            "updated_at": current_time.isoformat(),
            "note": (
                "Fresh exchange and receive timestamps are required. "
                "Option quotes are informational only."
            ),
        }

    except Exception as exc:
        return {
            "status": "ERROR",
            "live": False,
            "trading_signal_allowed": False,
            "message": safe_error(exc),
        }


# ---------------------------------------------------------------------
# VWAP and volume profile using NIFTY futures candles
# ---------------------------------------------------------------------

@app.get("/api/market/vwap-volume-profile")
def vwap_volume_profile_api(
    symbol: str = "NIFTY",
    timeframe: str = "15m",
    bin_size: float = Query(10, gt=0),
):
    symbol = normalize_symbol(symbol)
    timeframe = validate_timeframe(timeframe)

    if symbol != "NIFTY":
        raise HTTPException(
            400,
            "VWAP/Volume Profile abhi sirf NIFTY Futures ke liye available hai.",
        )

    if timeframe not in ("15m", "1h"):
        raise HTTPException(
            400,
            "VWAP ke liye 15m ya 1h timeframe use karein.",
        )

    if not math.isfinite(bin_size):
        raise HTTPException(
            400,
            "bin_size finite aur zero se bada hona chahiye.",
        )

    try:
        futures_result = get_nifty_futures_candles(timeframe)

        if (
            not isinstance(futures_result, dict)
            or futures_result.get("status") != "SUCCESS"
        ):
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "timeframe": timeframe,
                "data_source": "NIFTY FUTURES",
                "trading_signal_allowed": False,
                "live": False,
                "message": (
                    futures_result.get(
                        "message",
                        "NIFTY Futures data unavailable.",
                    )
                    if isinstance(futures_result, dict)
                    else "Invalid futures response."
                ),
            }

        candles = get_closed_candles(
            futures_result.get("candles") or [],
            timeframe,
        )

        result = calculate_vwap_volume_profile(
            candles,
            value_area_percent=70,
            bin_size=bin_size,
        )

        if not isinstance(result, dict):
            raise RuntimeError("Invalid VWAP/volume-profile result")

        return {
            **result,
            "symbol": "NIFTY",
            "underlying_symbol": "NIFTY",
            "futures_symbol": futures_result.get("symbol"),
            "futures_token": futures_result.get("token"),
            "futures_expiry": futures_result.get("expiry"),
            "timeframe": timeframe,
            "data_source": "NIFTY FUTURES",
            "candle_count": len(candles),
            "live": False,
            "trading_signal_allowed": False,
            "updated_at": now_ist().isoformat(),
            "note": (
                "VWAP futures traded volume se hai; volume profile "
                "candle-based approximation hai, tick-level exchange data nahi."
            ),
        }

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            502,
            "VWAP/Volume Profile failed: " + safe_error(exc),
        )


# ---------------------------------------------------------------------
# NIFTY futures contract and candle test
# ---------------------------------------------------------------------

@app.get("/api/market/futures-contract")
def nifty_futures_contract_api(expiry: str = None):
    try:
        result = get_nifty_futures_contract(expiry=expiry)

        if not isinstance(result, dict):
            raise RuntimeError("Invalid futures contract response")

        return {
            **result,
            "updated_at": now_ist().isoformat(),
            "trading_signal_allowed": False,
        }

    except Exception as exc:
        raise HTTPException(
            502,
            "Futures contract unavailable: " + safe_error(exc),
        )


@app.get("/api/market/futures-volume-test")
def futures_volume_test(timeframe: str = "15m"):
    timeframe = validate_timeframe(timeframe)

    try:
        result = get_nifty_futures_candles(timeframe)

        if not isinstance(result, dict):
            raise RuntimeError("Invalid futures candles response")

        candles = result.get("candles") or []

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

    except Exception as exc:
        raise HTTPException(
            502,
            "Futures volume test failed: " + safe_error(exc),
        )


# ---------------------------------------------------------------------
# NIFTY option IV and Greeks
# ---------------------------------------------------------------------

@app.get("/api/market/option-greeks")
def option_greeks_api(expiry: str):
    try:
        smart_api = connect_angel()
        result = get_nifty_option_greeks(smart_api, expiry)

        if not isinstance(result, dict):
            raise RuntimeError("Invalid option Greeks response")

        result["trading_signal_allowed"] = False
        return result

    except Exception as exc:
        return {
            "status": "ERROR",
            "symbol": "NIFTY",
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": safe_error(exc),
        }
