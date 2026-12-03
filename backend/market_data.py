
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from threading import Lock
from collections import defaultdict
import time
import math

from smartapi_client import connect_angel

IST = ZoneInfo("Asia/Kolkata")

SYMBOLS = {
    "NIFTY": {
        "exchange": "NSE",
        "token": "99926000",
        "tradingsymbol": "Nifty 50",
    },
    "SENSEX": {
        "exchange": "BSE",
        "token": "99919000",
        "tradingsymbol": "SENSEX",
    },
}

INTERVALS = {
    "15m": "FIFTEEN_MINUTE",
    "1h": "ONE_HOUR",
    "1d": "ONE_DAY",
}

# Angel One session cache
_api = None
_api_time = 0
_api_lock = Lock()

# Prevent duplicate simultaneous requests for the same cache key.
_key_locks = {}
_key_locks_guard = Lock()


def _get_key_lock(key):
    with _key_locks_guard:
        lock = _key_locks.get(key)

        if lock is None:
            lock = Lock()
            _key_locks[key] = lock

        return lock

# Serialize SmartAPI requests
_request_lock = Lock()
_last_request = 0.0
_blocked_until = 0.0
_rate_limit_seconds = 120
_min_request_gap = 3.0

# General cache
_cache = {}
_cache_lock = Lock()

QUOTE_CACHE_SECONDS = 30

CANDLE_CACHE_SECONDS = {
    "15m": 180,
    "1h": 600,
    "1d": 3600,
}

FUTURES_CANDLE_CACHE_SECONDS = {
    "15m": 300,
    "1h": 900,
    "1d": 3600,
}

_futures_contract_cache = None
_futures_contract_cache_time = 0.0
_futures_contract_lock = Lock()

TIMESTAMP_KEYS = {
    "exchfeedtime",
    "exchtradetime",
    "exchangetimestamp",
    "lasttradetime",
    "lasttradetimestamp",
    "timestamp",
    "tradetimestamp",
    "feedtime",
}


# ---------------------------------------------------------
# CACHE
# ---------------------------------------------------------

def _cache_get(key, ttl):
    now = time.time()

    with _cache_lock:
        item = _cache.get(key)

        if item and now - item["time"] < ttl:
            return item["data"]

    return None


def _cache_set(key, data):
    with _cache_lock:
        _cache[key] = {
            "time": time.time(),
            "data": data,
        }


# ---------------------------------------------------------
# ANGEL ONE CONNECTION
# ---------------------------------------------------------

def get_api():
    global _api, _api_time

    with _api_lock:
        now = time.time()

        if _api is not None and now - _api_time < 1200:
            return _api

        api = connect_angel()

        if api is None:
            raise RuntimeError("Angel One connection failed")

        _api = api
        _api_time = time.time()

        return _api


def _is_rate_limit_error(message):
    message = str(message or "").lower()

    markers = (
        "access denied",
        "rate limit",
        "rate-limit",
        "too many",
        "exceeding access rate",
        "request limit",
        "429",
    )

    return any(marker in message for marker in markers)


def api_request(function):
    """
    Run one SmartAPI request at a time.
    Apply a cooldown when Angel One reports rate limiting.
    """

    global _last_request, _blocked_until

    with _request_lock:
        now = time.time()

        if now < _blocked_until:
            remaining = max(1, int(_blocked_until - now))

            raise RuntimeError(
                "Angel One rate limit cooldown active. "
                f"Retry in about {remaining} seconds."
            )

        wait = _min_request_gap - (now - _last_request)

        if wait > 0:
            time.sleep(wait)

        _last_request = time.time()

        try:
            result = function()

            if not isinstance(result, dict):
                raise RuntimeError(
                    "Invalid Angel One response"
                )

            if not result.get("status"):
                message = (
                    result.get("message")
                    or result.get("error")
                    or "Angel One request failed"
                )

                if _is_rate_limit_error(message):
                    _blocked_until = (
                        time.time() + _rate_limit_seconds
                    )

                raise RuntimeError(str(message))

            return result

        except Exception as error:
            if _is_rate_limit_error(error):
                _blocked_until = (
                    time.time() + _rate_limit_seconds
                )

            raise


# ---------------------------------------------------------
# TIMESTAMP NORMALIZATION
# ---------------------------------------------------------

def normalize_timestamp(value):
    if value is None:
        return None

    if isinstance(value, (int, float)):
        try:
            stamp = float(value)

            if stamp > 100000000000:
                stamp /= 1000

            parsed = datetime.fromtimestamp(
                stamp,
                tz=IST,
            )

            return parsed.isoformat()

        except (ValueError, OSError, OverflowError):
            return None

    if not isinstance(value, str):
        return None

    value = value.strip()

    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)

        return parsed.astimezone(IST).isoformat()

    except ValueError:
        pass

    formats = [
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
    ]

    for date_format in formats:
        try:
            parsed = datetime.strptime(
                value,
                date_format,
            )

            return parsed.replace(
                tzinfo=IST
            ).isoformat()

        except ValueError:
            continue

    return None


def find_exchange_timestamp(data):
    if not isinstance(data, dict):
        return None, None

    preferred_keys = [
        "exchFeedTime",
        "exchTradeTime",
        "exchangeTimestamp",
        "lastTradeTime",
        "lastTradeTimestamp",
        "timestamp",
        "tradeTimestamp",
        "feedTime",
    ]

    for preferred in preferred_keys:
        for key, value in data.items():
            normalized_key = (
                str(key)
                .lower()
                .replace("_", "")
                .replace("-", "")
            )

            if normalized_key != preferred.lower():
                continue

            timestamp = normalize_timestamp(value)

            if timestamp:
                return timestamp, key

    for value in data.values():
        if isinstance(value, dict):
            timestamp, source = find_exchange_timestamp(value)

            if timestamp:
                return timestamp, source

    return None, None


# ---------------------------------------------------------
# MARKET STATUS
# ---------------------------------------------------------

def get_market_status():
    try:
        get_api()

        return {
            "connected": True,
            "mode": "BROKER_CONNECTED",
            "message": "Angel One login successful",
        }

    except Exception as error:
        return {
            "connected": False,
            "mode": "DEMO",
            "message": str(error),
        }


# ---------------------------------------------------------
# LIVE MARKET QUOTE
# ---------------------------------------------------------

def get_market_quote(symbol="NIFTY"):
    symbol = str(symbol).upper().strip()

    if symbol not in SYMBOLS:
        return {
            "connected": False,
            "error": "Unsupported symbol",
        }

    cache_key = ("quote", symbol)

    cached = _cache_get(
        cache_key,
        QUOTE_CACHE_SECONDS,
    )

    if cached is not None:
        return cached

    try:
        item = SYMBOLS[symbol]
        api = get_api()

        result = api_request(
            lambda: api.getMarketData(
                "FULL",
                {
                    item["exchange"]: [
                        item["token"]
                    ]
                },
            )
        )

        response_data = result.get("data") or {}
        fetched = response_data.get("fetched") or []

        if not isinstance(fetched, list):
            raise RuntimeError(
                "Invalid FULL quote response"
            )

        raw_data = None

        for quote in fetched:
            if not isinstance(quote, dict):
                continue

            if (
                str(quote.get("symbolToken", ""))
                == item["token"]
            ):
                raw_data = quote
                break

        if raw_data is None:
            unfetched = response_data.get("unfetched") or []

            raise RuntimeError(
                "Requested symbol quote not found. "
                f"Unfetched: {unfetched}"
            )

        exchange_timestamp, timestamp_source = (
            find_exchange_timestamp(raw_data)
        )

        data = {
            "connected": True,
            "symbol": symbol,
            "data": raw_data,
            "exchange_timestamp": exchange_timestamp,
            "timestamp": exchange_timestamp,
            "quote_timestamp_source": timestamp_source,
            "market_data_mode": "FULL",
            "quote_received_at": datetime.now(IST).isoformat(),
            "cache_status": "FRESH",
        }

        _cache_set(cache_key, data)

        return data

    except Exception as error:
        return {
            "connected": False,
            "symbol": symbol,
            "error": str(error),
            "live": False,
            "trading_signal_allowed": False,
        }


# ---------------------------------------------------------
# BASIC CANDLE FETCH
# ---------------------------------------------------------

def _fetch_candles(params):
    result = api_request(
        lambda: get_api().getCandleData(params)
    )

    rows = result.get("data") or []
    candles = []

    for candle in rows:
        if (
            not isinstance(candle, (list, tuple))
            or len(candle) < 6
        ):
            continue

        try:
            candles.append({
                "time": candle[0],
                "open": float(candle[1]),
                "high": float(candle[2]),
                "low": float(candle[3]),
                "close": float(candle[4]),
                "volume": float(candle[5]),
            })

        except (TypeError, ValueError):
            continue

    return candles


def _candle_params(exchange, token, timeframe, days):
    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")

    now_ist = datetime.now(IST)

    return {
        "exchange": exchange,
        "symboltoken": str(token),
        "interval": INTERVALS[timeframe],
        "fromdate": (
            now_ist - timedelta(days=days)
        ).strftime("%Y-%m-%d 09:00"),
        "todate": now_ist.strftime("%Y-%m-%d 15:30"),
    }


# ---------------------------------------------------------
# CHUNKED HISTORICAL CANDLE FETCH
# ---------------------------------------------------------

def _fetch_candles_range(
    exchange,
    token,
    timeframe,
    start_date,
    end_date,
):
    """
    Fetch candles in smaller date ranges.
    Normalize timestamps, remove duplicates and sort.
    """

    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")

    if start_date >= end_date:
        return []

    # Intraday requests use smaller chunks.
    # Daily requests use larger chunks.
    chunk_days = (
        25
        if timeframe in ("15m", "1h")
        else 300
    )

    all_candles = []
    cursor = start_date

    while cursor < end_date:
        chunk_end = min(
            cursor + timedelta(days=chunk_days),
            end_date,
        )

        params = {
            "exchange": exchange,
            "symboltoken": str(token),
            "interval": INTERVALS[timeframe],
            "fromdate": cursor.strftime(
                "%Y-%m-%d 09:00"
            ),
            "todate": chunk_end.strftime(
                "%Y-%m-%d 15:30"
            ),
        }

        # Do not silently return incomplete history
        # if one of the chunks fails.
        candles = _fetch_candles(params)

        all_candles.extend(candles)

        cursor = chunk_end

    unique_candles = {}

    for candle in all_candles:
        timestamp = normalize_timestamp(
            candle.get("time")
        )

        if not timestamp:
            continue

        item = dict(candle)
        item["time"] = timestamp

        unique_candles[timestamp] = item

    sorted_candles = [
        unique_candles[key]
        for key in sorted(unique_candles)
    ]

    return sorted_candles


# ---------------------------------------------------------
# NIFTY / SENSEX HISTORICAL CANDLES
# ---------------------------------------------------------


def get_historical_candles(
    symbol="NIFTY",
    timeframe="15m",
):
    symbol = str(symbol).upper().strip()

    if symbol not in SYMBOLS:
        raise ValueError("Unsupported symbol")

    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")

    cache_key = ("candles", symbol, timeframe)

    cached = _cache_get(
        cache_key,
        CANDLE_CACHE_SECONDS[timeframe],
    )

    if cached is not None:
        return cached

    # Only one request for this symbol/timeframe at a time.
    with _get_key_lock(cache_key):

        # Check cache again after acquiring the lock.
        cached = _cache_get(
            cache_key,
            CANDLE_CACHE_SECONDS[timeframe],
        )

        if cached is not None:
            return cached

        item = SYMBOLS[symbol]

        days = {
            "15m": 90,
            "1h": 90,
            "1d": 365,
        }[timeframe]

        end_date = datetime.now(IST)
        start_date = end_date - timedelta(days=days)

        candles = _fetch_candles_range(
            item["exchange"],
            item["token"],
            timeframe,
            start_date,
            end_date,
        )

        if not candles:
            raise RuntimeError(
                f"No historical candles received for "
                f"{symbol} {timeframe}"
            )

        _cache_set(cache_key, candles)

        return candles


# ---------------------------------------------------------
# CANDLE DATETIME
# ---------------------------------------------------------

def _candle_datetime(value):
    timestamp = normalize_timestamp(value)

    if not timestamp:
        return None

    try:
        return datetime.fromisoformat(timestamp)

    except ValueError:
        return None


# ---------------------------------------------------------
# VWAP + APPROXIMATE VOLUME PROFILE
# ---------------------------------------------------------

def calculate_vwap_volume_profile(
    candles,
    value_area_percent=70,
    bin_size=10,
):
    """
    Latest session VWAP and approximate candle-based
    Volume Profile.

    This is not tick-by-tick exchange volume-at-price data.
    """

    try:
        if not candles:
            return {
                "status": "UNAVAILABLE",
                "message": "Candle data unavailable.",
            }

        if not 1 <= value_area_percent <= 100:
            raise ValueError(
                "Invalid value area percentage"
            )

        if bin_size <= 0:
            raise ValueError(
                "Bin size must be positive"
            )

        valid = []

        for candle in candles:
            try:
                candle_time = _candle_datetime(
                    candle.get("time")
                )

                high = float(candle["high"])
                low = float(candle["low"])
                close = float(candle["close"])
                volume = float(candle["volume"])

                if (
                    candle_time is None
                    or high < low
                    or close <= 0
                    or volume < 0
                ):
                    continue

                typical_price = (
                    high + low + close
                ) / 3.0

                valid.append({
                    "datetime": candle_time,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                    "typical_price": typical_price,
                })

            except (TypeError, ValueError, KeyError):
                continue

        if not valid:
            return {
                "status": "UNAVAILABLE",
                "message": "No valid candles available.",
            }

        latest_date = max(
            item["datetime"].date()
            for item in valid
        )

        session = [
            item for item in valid
            if item["datetime"].date() == latest_date
        ]

        session.sort(
            key=lambda item: item["datetime"]
        )

        total_volume = sum(
            item["volume"]
            for item in session
        )

        if total_volume <= 0:
            return {
                "status": "UNAVAILABLE",
                "message": "Session volume is zero.",
            }

        weighted_value = sum(
            item["typical_price"] * item["volume"]
            for item in session
        )

        vwap = weighted_value / total_volume
        last_close = session[-1]["close"]

        if last_close > vwap:
            vwap_position = "ABOVE_VWAP"

        elif last_close < vwap:
            vwap_position = "BELOW_VWAP"

        else:
            vwap_position = "AT_VWAP"

        profile = defaultdict(float)

        for item in session:
            bucket = (
                math.floor(
                    item["typical_price"] / bin_size
                ) * bin_size
            )

            profile[bucket] += item["volume"]

        if not profile:
            return {
                "status": "UNAVAILABLE",
                "message": "Volume Profile unavailable.",
            }

        prices = sorted(profile)

        poc = max(
            prices,
            key=lambda price: profile[price],
        )

        target_volume = (
            total_volume
            * value_area_percent
            / 100
        )

        poc_index = prices.index(poc)

        left = poc_index
        right = poc_index

        accumulated = profile[poc]

        while accumulated < target_volume:
            left_volume = (
                profile[prices[left - 1]]
                if left > 0
                else -1
            )

            right_volume = (
                profile[prices[right + 1]]
                if right < len(prices) - 1
                else -1
            )

            if left_volume < 0 and right_volume < 0:
                break

            if right_volume > left_volume:
                right += 1
                accumulated += profile[prices[right]]

            else:
                left -= 1
                accumulated += profile[prices[left]]

        val = prices[left]
        vah = prices[right] + bin_size

        return {
            "status": "SUCCESS",
            "session_date": latest_date.isoformat(),
            "timeframe": "INTRADAY_SESSION",
            "candle_count": len(session),
            "vwap": round(vwap, 2),
            "last_close": round(last_close, 2),
            "vwap_position": vwap_position,
            "volume_profile": {
                "poc": round(
                    poc + bin_size / 2,
                    2,
                ),
                "vah": round(vah, 2),
                "val": round(val, 2),
                "value_area_percent": value_area_percent,
                "bin_size": bin_size,
                "total_volume": total_volume,
                "method": "Candle typical-price approximation",
            },
            "note": (
                "VWAP and Volume Profile use available candles "
                "for the latest session. Volume Profile is "
                "approximate, not tick-level."
            ),
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "message": str(error),
        }


# ---------------------------------------------------------
# NIFTY / SENSEX FUTURES CONTRACT CACHE
# ---------------------------------------------------------

_futures_contract_cache = {}
_futures_contract_cache_time = {}
_futures_contract_lock = Lock()


def _get_cached_futures_contract(symbol="NIFTY"):
    """
    Get the correct nearest-expiry futures contract
    separately for NIFTY and SENSEX.

    SENSEX is never allowed to fall back to NIFTY.
    """

    symbol = str(symbol).upper().strip()

    if symbol not in ("NIFTY", "SENSEX"):
        return {
            "status": "UNAVAILABLE",
            "message": "Unsupported futures symbol",
        }

    with _futures_contract_lock:
        now = time.time()

        cached = _futures_contract_cache.get(symbol)
        cached_time = _futures_contract_cache_time.get(
            symbol,
            0.0,
        )

        if cached and now - cached_time < 3600:
            return cached

        try:
            from angel_option_chain import (
                get_index_futures_contract,
            )

            contract = get_index_futures_contract(
                symbol=symbol
            )

        except ImportError:
            # Backward compatibility for older NIFTY-only
            # angel_option_chain.py files.
            if symbol == "NIFTY":
                try:
                    from angel_option_chain import (
                        get_nifty_futures_contract,
                    )

                    contract = get_nifty_futures_contract()

                except Exception as error:
                    return {
                        "status": "UNAVAILABLE",
                        "message": str(error),
                    }
            else:
                return {
                    "status": "UNAVAILABLE",
                    "message": (
                        "SENSEX Futures contract lookup "
                        "is not available in angel_option_chain.py"
                    ),
                }

        except Exception as error:
            return {
                "status": "UNAVAILABLE",
                "message": str(error),
            }

        if (
            not isinstance(contract, dict)
            or contract.get("status") != "SUCCESS"
        ):
            return contract if isinstance(contract, dict) else {
                "status": "UNAVAILABLE",
                "message": "Invalid futures contract response",
            }

        # Do not accept a mismatched contract.
        contract_symbol = str(
            contract.get("tradingsymbol", "")
        ).upper()

        if symbol not in contract_symbol:
            return {
                "status": "UNAVAILABLE",
                "message": (
                    f"Wrong futures contract returned for {symbol}: "
                    f"{contract_symbol or 'unknown symbol'}"
                ),
            }

        exchange = (
            contract.get("exchange")
            or contract.get("exch_seg")
        )

        # Exchange must come from the actual instrument master.
        if not exchange:
            return {
                "status": "UNAVAILABLE",
                "message": (
                    f"{symbol} Futures exchange is missing "
                    "from the contract response"
                ),
            }

        required_fields = (
            "token",
            "tradingsymbol",
            "expiry",
        )

        if any(not contract.get(field) for field in required_fields):
            return {
                "status": "UNAVAILABLE",
                "message": (
                    f"{symbol} Futures contract is missing "
                    "token, tradingsymbol or expiry"
                ),
            }

        contract = dict(contract)
        contract["exchange"] = str(exchange).upper()
        contract["underlying"] = symbol

        _futures_contract_cache[symbol] = contract
        _futures_contract_cache_time[symbol] = time.time()

        return contract


# ---------------------------------------------------------
# GENERIC NIFTY / SENSEX FUTURES HISTORICAL CANDLES
# ---------------------------------------------------------


def get_index_futures_candles(
    symbol="NIFTY",
    timeframe="15m",
):
    """
    Historical futures candles for NIFTY and SENSEX.
    Futures volume remains separate from index candles.
    """

    symbol = str(symbol).upper().strip()

    if symbol not in ("NIFTY", "SENSEX"):
        raise ValueError("Unsupported futures symbol")

    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")

    cache_key = (
        "index_futures_candles",
        symbol,
        timeframe,
    )

    cached = _cache_get(
        cache_key,
        FUTURES_CANDLE_CACHE_SECONDS[timeframe],
    )

    if cached is not None:
        return cached

    with _get_key_lock(cache_key):

        # Recheck after waiting for another request.
        cached = _cache_get(
            cache_key,
            FUTURES_CANDLE_CACHE_SECONDS[timeframe],
        )

        if cached is not None:
            return cached

        try:
            contract = _get_cached_futures_contract(symbol)

            if (
                not isinstance(contract, dict)
                or contract.get("status") != "SUCCESS"
            ):
                message = (
                    contract.get(
                        "message",
                        "Futures contract unavailable",
                    )
                    if isinstance(contract, dict)
                    else "Invalid futures contract response"
                )

                return {
                    "status": "UNAVAILABLE",
                    "underlying": symbol,
                    "timeframe": timeframe,
                    "message": message,
                    "candles": [],
                    "live": False,
                    "trading_signal_allowed": False,
                }

            days = {
                "15m": 90,
                "1h": 90,
                "1d": 365,
            }[timeframe]

            end_date = datetime.now(IST)
            start_date = end_date - timedelta(days=days)

            exchange = contract["exchange"]

            candles = _fetch_candles_range(
                exchange,
                contract["token"],
                timeframe,
                start_date,
                end_date,
            )

            total_volume = sum(
                max(0, candle["volume"])
                for candle in candles
            )

            result = {
                "status": (
                    "SUCCESS"
                    if candles
                    else "UNAVAILABLE"
                ),
                "underlying": symbol,
                "symbol": contract["tradingsymbol"],
                "token": contract["token"],
                "exchange": exchange,
                "expiry": contract["expiry"],
                "timeframe": timeframe,
                "candle_count": len(candles),
                "candles": candles,
                "total_volume": total_volume,
                "live": False,
                "trading_signal_allowed": False,
                "updated_at": datetime.now(IST).isoformat(),
                "note": (
                    "Historical futures candles and volume only. "
                    "Not a live futures quote or option premium."
                ),
            }

            if candles:
                _cache_set(cache_key, result)

            return result

        except Exception as error:
            return {
                "status": "UNAVAILABLE",
                "underlying": symbol,
                "timeframe": timeframe,
                "message": str(error),
                "candles": [],
                "live": False,
                "trading_signal_allowed": False,
            }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "underlying": symbol,
            "timeframe": timeframe,
            "message": str(error),
            "candles": [],
            "live": False,
            "trading_signal_allowed": False,
        }


# ---------------------------------------------------------
# BACKWARD COMPATIBILITY
# ---------------------------------------------------------

def get_nifty_futures_candles(timeframe="15m"):
    return get_index_futures_candles(
        symbol="NIFTY",
        timeframe=timeframe,
    )


def get_sensex_futures_candles(timeframe="15m"):
    return get_index_futures_candles(
        symbol="SENSEX",
        timeframe=timeframe,
    )
