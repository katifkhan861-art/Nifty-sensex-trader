import copy
import math
import time
from datetime import datetime, timedelta, time as datetime_time
from threading import Lock
from zoneinfo import ZoneInfo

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

CANDLE_CACHE_TTL = {
    "15m": 180,
    "1h": 600,
    "1d": 3600,
}

FUTURES_CACHE_TTL = {
    "15m": 300,
    "1h": 900,
    "1d": 3600,
}

QUOTE_CACHE_TTL = 15
SESSION_CACHE_TTL = 1200

# SmartAPI request protection
REQUEST_MIN_GAP_SECONDS = 3
RATE_LIMIT_COOLDOWN_SECONDS = 120

_request_lock = Lock()
_last_request_time = 0.0
_rate_limit_until = 0.0

_session_lock = Lock()
_session_obj = None
_session_time = 0.0

_cache_lock = Lock()
_quote_cache = {}
_candle_cache = {}
_futures_cache = {}
_futures_contract_cache = {}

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


def _now():
    return datetime.now(IST)


def _valid_symbol(symbol):
    symbol = str(symbol).upper().strip()
    if symbol not in SYMBOLS:
        raise ValueError("Unsupported symbol")
    return symbol


def _valid_timeframe(timeframe):
    timeframe = str(timeframe).lower().strip()
    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")
    return timeframe


def _get_session():
    global _session_obj, _session_time

    with _session_lock:
        now = time.time()

        if (
            _session_obj is not None
            and now - _session_time < SESSION_CACHE_TTL
        ):
            return _session_obj

        try:
            session = connect_angel()
        except Exception as exc:
            raise RuntimeError(
                "ANGEL_LOGIN_SESSION_ERROR: "
                f"{type(exc).__name__}: {str(exc)[:300]}"
            ) from exc

        if not session:
            raise RuntimeError(
                "ANGEL_LOGIN_SESSION_ERROR: Empty session"
            )

        _session_obj = session
        _session_time = now
        return session


def get_api():
    """Return the cached Angel One SmartAPI session."""
    return _get_session()


def api_request(function):
    """
    Run an Angel One API function safely.
    Compatible with institutional_data.py calls such as:
    api_request(lambda: api.putCallRatio())
    """
    global _last_request_time, _rate_limit_until

    with _request_lock:
        now = time.time()

        if now < _rate_limit_until:
            raise RuntimeError(
                "Angel One API cooldown active. Please retry later."
            )

        wait_time = (
            REQUEST_MIN_GAP_SECONDS
            - (now - _last_request_time)
        )

        if wait_time > 0:
            time.sleep(wait_time)

        try:
            result = function()
            _last_request_time = time.time()

            if isinstance(result, dict):
                message = str(
                    result.get("message", "")
                ).lower()

                if (
                    result.get("status") is False
                    or "rate" in message
                    or "access denied" in message
                ):
                    if (
                        "rate" in message
                        or "access denied" in message
                    ):
                        _rate_limit_until = (
                            time.time()
                            + RATE_LIMIT_COOLDOWN_SECONDS
                        )

                    raise RuntimeError(
                        result.get(
                            "message",
                            "Angel One API request failed",
                        )
                    )

            return result

        except Exception as error:
            _last_request_time = time.time()
            message = str(error).lower()

            if (
                "rate" in message
                or "access denied" in message
                or "exceeding access rate" in message
            ):
                _rate_limit_until = (
                    time.time()
                    + RATE_LIMIT_COOLDOWN_SECONDS
                )

            raise


def _api_request(method_name, *args, **kwargs):
    global _last_request_time, _rate_limit_until

    with _request_lock:
        now = time.time()

        if now < _rate_limit_until:
            raise RuntimeError(
                "Angel One API cooldown active. Please retry later."
            )

        wait_time = (
            REQUEST_MIN_GAP_SECONDS
            - (now - _last_request_time)
        )

        if wait_time > 0:
            time.sleep(wait_time)

        try:
            session = _get_session()
        except Exception as error:
            raise RuntimeError(
                f"ANGEL_LOGIN_ERROR: {type(error).__name__}: "
                f"{str(error)[:300]}"
            ) from error

        method = getattr(session, method_name, None)

        if method is None:
            raise RuntimeError(
                f"Angel One method unavailable: {method_name}"
            )

        try:
            result = method(*args, **kwargs)
            _last_request_time = time.time()

            if isinstance(result, dict):
                message = str(
                    result.get("message", "")
                ).lower()

                if (
                    "rate" in message
                    or "access denied" in message
                    or "exceeding access rate" in message
                ):
                    _rate_limit_until = (
                        time.time() + RATE_LIMIT_COOLDOWN_SECONDS
                    )
                    raise RuntimeError(
                        "Angel One rate limit reached"
                    )

            return result

        except Exception as error:
            _last_request_time = time.time()
            message = str(error).lower()

            if (
                "rate" in message
                or "access denied" in message
                or "exceeding access rate" in message
            ):
                _rate_limit_until = (
                    time.time() + RATE_LIMIT_COOLDOWN_SECONDS
                )

            raise RuntimeError(
                f"ANGEL_API_METHOD_ERROR [{method_name}]: "
                f"{type(error).__name__}: {str(error)[:300]}"
            ) from error


def _cache_get(cache, key, ttl):
    with _cache_lock:
        item = cache.get(key)

        if not item:
            return None

        created_at, value = item

        if time.time() - created_at > ttl:
            return None

        return copy.deepcopy(value)


def _cache_set(cache, key, value):
    with _cache_lock:
        cache[key] = (
            time.time(),
            copy.deepcopy(value),
        )


def _normalize_timestamp(value):
    if value is None:
        return None

    if isinstance(value, datetime):
        dt = value

    else:
        text = str(value).strip()

        if not text:
            return None

        dt = None

        try:
            dt = datetime.fromisoformat(
                text.replace("Z", "+00:00")
            )
        except ValueError:
            pass

        if dt is None:
            formats = (
                "%d-%b-%Y %H:%M:%S",
                "%d-%b-%Y %H:%M",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
            )

            for fmt in formats:
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue

        if dt is None:
            return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    else:
        dt = dt.astimezone(IST)

    return dt.isoformat()


def _normalize_candle(row):
    try:
        if isinstance(row, dict):
            timestamp = (
                row.get("time")
                or row.get("timestamp")
                or row.get("date")
            )

            return {
                "time": _normalize_timestamp(timestamp),
                "open": float(row.get("open")),
                "high": float(row.get("high")),
                "low": float(row.get("low")),
                "close": float(row.get("close")),
                "volume": float(row.get("volume", 0) or 0),
            }

        if len(row) < 6:
            return None

        return {
            "time": _normalize_timestamp(row[0]),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5] or 0),
        }

    except (TypeError, ValueError, IndexError):
        return None


def _clean_candles(rows):
    result = []

    for row in rows or []:
        candle = _normalize_candle(row)

        if not candle or not candle["time"]:
            continue

        values = [
            candle["open"],
            candle["high"],
            candle["low"],
            candle["close"],
            candle["volume"],
        ]

        if not all(math.isfinite(x) for x in values):
            continue

        if (
            candle["open"] <= 0
            or candle["high"] <= 0
            or candle["low"] <= 0
            or candle["close"] <= 0
        ):
            continue

        if candle["high"] < candle["low"]:
            continue

        result.append(candle)

    result.sort(key=lambda x: x["time"])

    unique = {}

    for candle in result:
        unique[candle["time"]] = candle

    return list(unique.values())


def _get_range_days(timeframe):
    """
    Fetch enough historical data for:
    - 90 calendar days of backtesting
    - Additional HTF warmup candles
    """
    if timeframe in ("15m", "1h"):
        return 180

    return 365

def _chunk_days(timeframe):
    if timeframe in ("15m", "1h"):
        return 25

    return 300


def _fetch_candles_range(
    exchange,
    symboltoken,
    interval,
    timeframe,
):
    end = _now()
    start = end - timedelta(
        days=_get_range_days(timeframe)
    )

    chunk_days = _chunk_days(timeframe)
    all_rows = []

    cursor = start

    while cursor < end:
        chunk_end = min(
            cursor + timedelta(days=chunk_days),
            end,
        )

        params = {
            "exchange": exchange,
            "symboltoken": str(symboltoken),
            "interval": interval,
            "fromdate": cursor.strftime("%Y-%m-%d %H:%M"),
            "todate": chunk_end.strftime("%Y-%m-%d %H:%M"),
        }

        response = _api_request(
            "getCandleData",
            params,
        )

        if not isinstance(response, dict):
            raise RuntimeError(
                "Invalid historical candle response"
            )

        if response.get("status") is False:
            raise RuntimeError(
                response.get(
                    "message",
                    "Historical candle request failed",
                )
            )

        rows = response.get("data") or []
        all_rows.extend(rows)
        cursor = chunk_end

    return _clean_candles(all_rows)


def get_market_status():
    now = _now()

    is_weekday = now.weekday() < 5
    market_start = datetime_time(9, 15)
    market_end = datetime_time(15, 30)

    is_open = (
        is_weekday
        and market_start <= now.time() <= market_end
    )

    return {
        "status": "OPEN" if is_open else "CLOSED",
        "market_open": is_open,
        "date": now.date().isoformat(),
        "time": now.isoformat(),
        "timezone": "Asia/Kolkata",
    }


def get_market_quote(symbol):
    symbol = _valid_symbol(symbol)

    cached = _cache_get(
        _quote_cache,
        symbol,
        QUOTE_CACHE_TTL,
    )

    if cached is not None:
        return cached

    with _get_key_lock(("quote", symbol)):
        cached = _cache_get(
            _quote_cache,
            symbol,
            QUOTE_CACHE_TTL,
        )

        if cached is not None:
            return cached

        config = SYMBOLS[symbol]

        try:
            response = _api_request(
                "getMarketData",
                "FULL",
                {
                    config["exchange"]: [
                        str(config["token"])
                    ]
                },
            )

            if not isinstance(response, dict):
                raise RuntimeError(
                    "Invalid Angel One FULL market-data response"
                )

            if response.get("status") is not True:
                raise RuntimeError(
                    "Angel One FULL quote rejected: "
                    + str(response.get("message", "Unknown error"))
                    + " | "
                    + str(response.get("errorcode", ""))
                )

            response_data = response.get("data") or {}

            if not isinstance(response_data, dict):
                raise RuntimeError(
                    "Angel One market data missing"
                )

            fetched = response_data.get("fetched") or []

            if not fetched:
                unfetched = response_data.get("unfetched") or []
                raise RuntimeError(
                    "Angel One returned no fetched quote. "
                    + str(unfetched)[:300]
                )

            quote = fetched[0]

            if not isinstance(quote, dict):
                raise RuntimeError(
                    "Invalid fetched quote format"
                )

            price = (
                quote.get("ltp")
                or quote.get("LTP")
            )

            if price is None:
                raise RuntimeError(
                    "LTP missing in FULL market-data response"
                )

            price = float(price)

            if not math.isfinite(price) or price <= 0:
                raise RuntimeError("Invalid LTP price")

            timestamp = (
                quote.get("exchFeedTime")
                or quote.get("exch_feed_time")
                or quote.get("exchange_timestamp")
                or quote.get("exchangeTimestamp")
                or quote.get("exchTradeTime")
                or quote.get("exch_trade_time")
                or quote.get("timestamp")
            )

            normalized_timestamp = _normalize_timestamp(
                timestamp
            )

            result = {
                "status": "QUOTE_RECEIVED",
                "symbol": symbol,
                "price": price,
                "timestamp": normalized_timestamp,
                "exchange": config["exchange"],
                "live": False,
                "message": (
                    "FULL market quote received; "
                    "freshness must be verified"
                ),
            }

            _cache_set(
                _quote_cache,
                symbol,
                result,
            )

            return result

        except Exception as error:
            return {
                "status": "DATA_UNAVAILABLE",
                "symbol": symbol,
                "price": None,
                "timestamp": None,
                "exchange": config["exchange"],
                "live": False,
                "message": str(error)[:500],
            }

def get_historical_candles(symbol, timeframe="15m"):
    symbol = _valid_symbol(symbol)
    timeframe = _valid_timeframe(timeframe)

    cache_key = (symbol, timeframe)

    cached = _cache_get(
        _candle_cache,
        cache_key,
        CANDLE_CACHE_TTL[timeframe],
    )

    if cached is not None:
        return cached

    with _get_key_lock(("candles", cache_key)):
        cached = _cache_get(
            _candle_cache,
            cache_key,
            CANDLE_CACHE_TTL[timeframe],
        )

        if cached is not None:
            return cached

        config = SYMBOLS[symbol]

        try:
            candles = _fetch_candles_range(
                config["exchange"],
                config["token"],
                INTERVALS[timeframe],
                timeframe,
            )

            result = {
                "status": (
                    "SUCCESS"
                    if candles
                    else "DATA_UNAVAILABLE"
                ),
                "symbol": symbol,
                "timeframe": timeframe,
                "candle_count": len(candles),
                "candles": candles,
                "live": False,
                "message": (
                    "Historical candles received"
                    if candles
                    else "No candles received"
                ),
            }

            if candles:
                _cache_set(
                    _candle_cache,
                    cache_key,
                    result,
                )

            return result

        except Exception as error:
            return {
                "status": "DATA_UNAVAILABLE",
                "symbol": symbol,
                "timeframe": timeframe,
                "candle_count": 0,
                "candles": [],
                "live": False,
                "message": str(error)[:500],
            }


def _get_futures_contract(symbol):
    symbol = _valid_symbol(symbol)

    cached = _cache_get(
        _futures_contract_cache,
        symbol,
        3600,
    )

    if cached is not None:
        return cached

    with _get_key_lock(("futures_contract", symbol)):
        cached = _cache_get(
            _futures_contract_cache,
            symbol,
            3600,
        )

        if cached is not None:
            return cached

        try:
            from angel_option_chain import (
                get_index_futures_contract,
            )

            contract = get_index_futures_contract(symbol)

            if not isinstance(contract, dict):
                raise RuntimeError(
                    "Invalid futures contract response"
                )

            token = (
                contract.get("token")
                or contract.get("symboltoken")
            )

            if not token:
                raise RuntimeError(
                    "Futures token unavailable"
                )

            result = {
                "symbol": contract.get(
                    "tradingsymbol",
                    contract.get("symbol", ""),
                ),
                "token": str(token),
                "exchange": contract.get(
                    "exchange",
                    "NFO" if symbol == "NIFTY" else "BFO",
                ),
                "expiry": contract.get("expiry"),
            }

            _cache_set(
                _futures_contract_cache,
                symbol,
                result,
            )

            return result

        except Exception as error:
            raise RuntimeError(
                f"Futures contract unavailable: {error}"
            ) from error


def get_index_futures_candles(
    symbol="NIFTY",
    timeframe="15m",
):
    symbol = _valid_symbol(symbol)
    timeframe = _valid_timeframe(timeframe)

    cache_key = (symbol, timeframe)

    cached = _cache_get(
        _futures_cache,
        cache_key,
        FUTURES_CACHE_TTL[timeframe],
    )

    if cached is not None:
        return cached

    with _get_key_lock(("futures_candles", cache_key)):
        cached = _cache_get(
            _futures_cache,
            cache_key,
            FUTURES_CACHE_TTL[timeframe],
        )

        if cached is not None:
            return cached

        try:
            contract = _get_futures_contract(symbol)

            candles = _fetch_candles_range(
                contract["exchange"],
                contract["token"],
                INTERVALS[timeframe],
                timeframe,
            )

            result = {
                "status": (
                    "SUCCESS"
                    if candles
                    else "DATA_UNAVAILABLE"
                ),
                "underlying": symbol,
                "symbol": contract["symbol"],
                "token": contract["token"],
                "expiry": contract.get("expiry"),
                "timeframe": timeframe,
                "candle_count": len(candles),
                "candles": candles,
                "live": False,
                "trading_signal_allowed": False,
                "message": (
                    "Historical futures candles received"
                    if candles
                    else "No futures candles received"
                ),
            }

            if candles:
                _cache_set(
                    _futures_cache,
                    cache_key,
                    result,
                )

            return result

        except Exception as error:
            return {
                "status": "UNAVAILABLE",
                "underlying": symbol,
                "timeframe": timeframe,
                "message": str(error)[:500],
                "candles": [],
                "live": False,
                "trading_signal_allowed": False,
            }


# Backward compatibility
def get_nifty_futures_candles(timeframe="15m"):
    return get_index_futures_candles(
        "NIFTY",
        timeframe,
    )


def calculate_vwap_volume_profile(candles):
    """
    Approximate session VWAP and volume profile.
    Uses supplied candles only; does not create a live signal.
    """

    if not candles:
        return {
            "status": "UNAVAILABLE",
            "vwap": None,
            "volume_profile": [],
            "message": "No candles available",
        }

    try:
        today = _now().date()
        session_candles = []

        for candle in candles:
            timestamp = candle.get("time")

            if not timestamp:
                continue

            dt = datetime.fromisoformat(
                timestamp.replace("Z", "+00:00")
            )

            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)

            dt = dt.astimezone(IST)

            if dt.date() == today:
                session_candles.append(candle)

        if not session_candles:
            return {
                "status": "UNAVAILABLE",
                "vwap": None,
                "volume_profile": [],
                "message": "No current-session candles",
            }

        total_volume = 0.0
        total_price_volume = 0.0
        price_buckets = {}

        for candle in session_candles:
            high = float(candle["high"])
            low = float(candle["low"])
            close = float(candle["close"])
            volume = float(candle.get("volume", 0) or 0)

            typical_price = (
                high + low + close
            ) / 3.0

            total_volume += volume
            total_price_volume += (
                typical_price * volume
            )

            bucket = round(
                typical_price / 10
            ) * 10

            price_buckets[bucket] = (
                price_buckets.get(bucket, 0)
                + volume
            )

        vwap = (
            total_price_volume / total_volume
            if total_volume > 0
            else None
        )

        profile = [
            {
                "price": price,
                "volume": volume,
            }
            for price, volume in sorted(
                price_buckets.items(),
                key=lambda item: item[1],
                reverse=True,
            )[:10]
        ]

        return {
            "status": "SUCCESS",
            "vwap": vwap,
            "volume_profile": profile,
            "total_volume": total_volume,
            "candle_count": len(session_candles),
            "method": "Approximate 10-point price buckets",
            "message": "Session VWAP calculated",
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "vwap": None,
            "volume_profile": [],
            "message": str(error)[:500],
        }
