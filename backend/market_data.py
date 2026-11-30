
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

_api = None
_api_time = 0

_api_lock = Lock()
_request_lock = Lock()

_last_request = 0
_blocked_until = 0

_cache = {}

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


def get_api():
    global _api, _api_time

    with _api_lock:
        now = time.time()

        if _api is not None and now - _api_time < 1200:
            return _api

        _api = connect_angel()
        _api_time = now

        return _api


def api_request(function):
    global _last_request, _blocked_until

    with _request_lock:
        now = time.time()

        if now < _blocked_until:
            raise RuntimeError(
                "Angel One rate limit active. Please wait."
            )

        wait = 1.5 - (now - _last_request)

        if wait > 0:
            time.sleep(wait)

        try:
            result = function()
            _last_request = time.time()

            if not isinstance(result, dict):
                raise RuntimeError(
                    "Invalid Angel One response"
                )

            if not result.get("status"):
                raise RuntimeError(
                    result.get("message")
                    or result.get("error")
                    or "Angel One request failed"
                )

            return result

        except Exception as error:
            _last_request = time.time()

            message = str(error).lower()

            if (
                "access denied" in message
                or "rate" in message
                or "too many" in message
            ):
                _blocked_until = time.time() + 60

            raise


def normalize_timestamp(value):
    if value is None:
        return None

    if isinstance(value, (int, float)):
        try:
            stamp = float(value)

            if stamp > 100000000000:
                stamp = stamp / 1000

            parsed = datetime.fromtimestamp(
                stamp,
                tz=IST
            )

            return parsed.isoformat()

        except (
            ValueError,
            OSError,
            OverflowError
        ):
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

    for fmt in formats:
        try:
            parsed = datetime.strptime(value, fmt)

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


def get_market_status():
    try:
        get_api()

        return {
            "connected": True,
            "mode": "BROKER_CONNECTED",
            "message": "Angel One login successful"
        }

    except Exception as error:
        return {
            "connected": False,
            "mode": "DEMO",
            "message": str(error)
        }


def get_market_quote(symbol="NIFTY"):
    symbol = symbol.upper()

    if symbol not in SYMBOLS:
        return {
            "connected": False,
            "error": "Unsupported symbol"
        }

    cache_key = ("quote", symbol)
    now = time.time()

    cached = _cache.get(cache_key)

    if cached and now - cached["time"] < 15:
        return cached["data"]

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
                }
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

            if str(
                quote.get("symbolToken", "")
            ) == item["token"]:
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
            "quote_received_at": datetime.now(
                IST
            ).isoformat()
        }

        _cache[cache_key] = {
            "time": time.time(),
            "data": data
        }

        return data

    except Exception as error:
        return {
            "connected": False,
            "symbol": symbol,
            "error": str(error)
        }


def get_historical_candles(
    symbol="NIFTY",
    timeframe="15m"
):
    symbol = symbol.upper()

    if symbol not in SYMBOLS:
        raise ValueError("Unsupported symbol")

    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")

    cache_key = ("candles", symbol, timeframe)
    now = time.time()

    cached = _cache.get(cache_key)

    if cached and now - cached["time"] < 60:
        return cached["data"]

    item = SYMBOLS[symbol]
    api = get_api()

    now_ist = datetime.now(IST)

    days = {
        "15m": 30,
        "1h": 60,
        "1d": 365
    }[timeframe]

    params = {
        "exchange": item["exchange"],
        "symboltoken": item["token"],
        "interval": INTERVALS[timeframe],
        "fromdate": (
            now_ist - timedelta(days=days)
        ).strftime("%Y-%m-%d 09:00"),
        "todate": now_ist.strftime(
            "%Y-%m-%d 15:30"
        )
    }

    result = api_request(
        lambda: api.getCandleData(params)
    )

    candles = result.get("data") or []
    data = []

    for candle in candles:

        if (
            not isinstance(candle, (list, tuple))
            or len(candle) < 6
        ):
            continue

        try:
            data.append({
                "time": candle[0],
                "open": float(candle[1]),
                "high": float(candle[2]),
                "low": float(candle[3]),
                "close": float(candle[4]),
                "volume": float(candle[5])
            })

        except (TypeError, ValueError):
            continue

    _cache[cache_key] = {
        "time": time.time(),
        "data": data
    }

    return data


def _candle_datetime(value):
    timestamp = normalize_timestamp(value)

    if not timestamp:
        return None

    try:
        return datetime.fromisoformat(timestamp)
    except ValueError:
        return None


def calculate_vwap_volume_profile(
    candles,
    value_area_percent=70,
    bin_size=10
):
    """
    Latest trading session ka VWAP aur approximate
    Volume Profile calculate karta hai.

    Volume ko candle ke typical price par assign kiya jata hai.
    Yeh tick-by-tick exchange Volume Profile nahi hai.
    """

    try:
        if not candles:
            return {
                "status": "UNAVAILABLE",
                "message": "Candle data unavailable."
            }

        if not 1 <= value_area_percent <= 100:
            raise ValueError("Invalid value area percentage")

        if bin_size <= 0:
            raise ValueError("Bin size must be positive")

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
                    "typical_price": typical_price
                })

            except (
                TypeError,
                ValueError,
                KeyError,
            ):
                continue

        if not valid:
            return {
                "status": "UNAVAILABLE",
                "message": "No valid candles available."
            }

        # Latest trading date only.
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
            item["volume"] for item in session
        )

        if total_volume <= 0:
            return {
                "status": "UNAVAILABLE",
                "message": "Session volume is zero."
            }

        # Session VWAP.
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

        # Approximate Volume Profile.
        profile = defaultdict(float)

        for item in session:
            price = item["typical_price"]

            bucket = (
                math.floor(price / bin_size)
                * bin_size
            )

            profile[bucket] += item["volume"]

        if not profile:
            return {
                "status": "UNAVAILABLE",
                "message": "Volume Profile unavailable."
            }

        prices = sorted(profile.keys())

        poc = max(
            prices,
            key=lambda price: profile[price]
        )

        # Build contiguous 70% Value Area around POC.
        target_volume = (
            total_volume * value_area_percent / 100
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
                "poc": round(poc + bin_size / 2, 2),
                "vah": round(vah, 2),
                "val": round(val, 2),
                "value_area_percent": value_area_percent,
                "bin_size": bin_size,
                "total_volume": total_volume,
                "method": "Candle typical-price approximation"
            },

            "note": (
                "VWAP and Volume Profile are calculated "
                "from available candles for the latest session. "
                "Volume Profile is approximate, not tick-level."
            )
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "message": str(error)
        }
def get_nifty_futures_candles(timeframe="15m"):
    """
    Nearest expiry NIFTY Futures ki historical candles
    aur actual traded volume fetch karta hai.
    """

    if timeframe not in INTERVALS:
        raise ValueError("Unsupported timeframe")

    from angel_option_chain import get_nifty_futures_contract

    contract = get_nifty_futures_contract()

    if contract.get("status") != "SUCCESS":
        return {
            "status": "UNAVAILABLE",
            "message": contract.get("message", "Futures contract unavailable"),
            "candles": [],
        }

    now_ist = datetime.now(IST)

    days = {
        "15m": 30,
        "1h": 60,
        "1d": 365,
    }[timeframe]

    params = {
        "exchange": "NFO",
        "symboltoken": contract["token"],
        "interval": INTERVALS[timeframe],
        "fromdate": (
            now_ist - timedelta(days=days)
        ).strftime("%Y-%m-%d 09:00"),
        "todate": now_ist.strftime("%Y-%m-%d 15:30"),
    }

    try:
        api = get_api()

        result = api_request(
            lambda: api.getCandleData(params)
        )

        candles = []

        for candle in result.get("data") or []:
            if not isinstance(candle, (list, tuple)) or len(candle) < 6:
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

        return {
            "status": "SUCCESS" if candles else "UNAVAILABLE",
            "symbol": contract["tradingsymbol"],
            "token": contract["token"],
            "expiry": contract["expiry"],
            "timeframe": timeframe,
            "candle_count": len(candles),
            "candles": candles,
            "total_volume": sum(c["volume"] for c in candles),
            "live": False,
            "trading_signal_allowed": False,
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "message": str(error),
            "candles": [],
            "live": False,
            "trading_signal_allowed": False,
        }
