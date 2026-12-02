
"""Angel One NIFTY options and NIFTY/SENSEX futures instruments and quotes.

Safety:
- Market data only. No orders are placed.
- WebSocket quotes require fresh exchange and receive timestamps.
- OI baseline is the first valid quote captured during market hours,
  not the official 09:15 opening OI.
"""

import math
import threading
import time as time_module
from datetime import datetime, time
from zoneinfo import ZoneInfo

import requests
from SmartApi.smartWebSocketV2 import SmartWebSocketV2


IST = ZoneInfo("Asia/Kolkata")

MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)

MASTER_CACHE_SECONDS = 6 * 60 * 60
DEFAULT_MAX_AGE_SECONDS = 180
FUTURE_TOLERANCE_SECONDS = 60
MAX_STRIKE_COUNT = 50

_option_quotes = {}
_oi_baselines = {}

_quote_lock = threading.RLock()
_ws_lock = threading.Lock()

_option_ws = None
_ws_thread = None
_ws_started = False
_ws_status = "NOT_STARTED"

_subscribed_tokens = set()
_active_contracts = {}

_baseline_date = None

_master_cache = None
_master_cache_at = 0.0


def now_ist():
    return datetime.now(IST)


def _number(value, default=None):
    try:
        if value is None or value == "":
            return default

        number = float(value)

        if not math.isfinite(number):
            return default

        return number

    except (TypeError, ValueError, OverflowError):
        return default


def _expiry_date(value):
    try:
        return datetime.strptime(
            str(value).strip().upper(),
            "%d%b%Y"
        ).date()

    except (TypeError, ValueError):
        return None


def _get_instrument_master(force_refresh=False):
    """Fetch and cache Angel One instrument master."""

    global _master_cache, _master_cache_at

    now_mono = time_module.monotonic()

    if (
        not force_refresh
        and isinstance(_master_cache, list)
        and now_mono - _master_cache_at < MASTER_CACHE_SECONDS
    ):
        return _master_cache

    response = requests.get(
        MASTER_URL,
        timeout=(10, 45),
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        },
    )

    response.raise_for_status()

    payload = response.json()

    if not isinstance(payload, list) or not payload:
        raise ValueError(
            "Angel instrument master returned invalid data"
        )

    _master_cache = payload
    _master_cache_at = now_mono

    return payload


def _base_nifty_instruments(instruments, instrument_type):
    return [
        item for item in instruments
        if isinstance(item, dict)
        and str(item.get("exch_seg", "")).upper() == "NFO"
        and str(item.get("name", "")).upper() == "NIFTY"
        and str(item.get("instrumenttype", "")).upper()
        == instrument_type
    ]


# ============================================================
# NIFTY OPTIONS CONTRACTS
# ============================================================

def get_nifty_option_contracts(
    spot,
    expiry=None,
    strike_count=10
):
    """Return nearest-expiry NIFTY CE/PE contracts around ATM."""

    try:
        spot_value = _number(spot)

        if spot_value is None or spot_value <= 0:
            raise ValueError(
                "Spot price must be greater than zero"
            )

        strike_count = int(strike_count)

        if not 1 <= strike_count <= MAX_STRIKE_COUNT:
            raise ValueError(
                f"strike_count must be between 1 and {MAX_STRIKE_COUNT}"
            )

        instruments = _get_instrument_master()
        today = now_ist().date()

        option_rows = _base_nifty_instruments(
            instruments,
            "OPTIDX"
        )

        expiry_map = {}

        for item in option_rows:
            expiry_text = str(
                item.get("expiry", "")
            ).strip().upper()

            expiry_day = _expiry_date(expiry_text)

            if expiry_day and expiry_day >= today:
                expiry_map[expiry_day] = expiry_text

        if not expiry_map:
            raise ValueError(
                "No valid future NIFTY option expiry found"
            )

        available_days = sorted(expiry_map)

        if expiry:
            requested = _expiry_date(expiry)

            if requested is None or requested not in expiry_map:
                return {
                    "status": "INVALID_EXPIRY",
                    "symbol": "NIFTY",
                    "available_expiries": [
                        expiry_map[d] for d in available_days
                    ],
                    "live": False,
                    "trading_signal_allowed": False,
                    "message": (
                        "Requested expiry is not available "
                        "in Angel instrument master."
                    ),
                }

            selected_day = requested

        else:
            selected_day = available_days[0]

        selected_expiry = expiry_map[selected_day]

        contracts = []

        for item in option_rows:
            if (
                str(item.get("expiry", "")).strip().upper()
                != selected_expiry
            ):
                continue

            symbol_text = str(
                item.get("symbol", "")
            ).strip().upper()

            option_type = symbol_text[-2:]

            if option_type not in ("CE", "PE"):
                continue

            token = str(item.get("token", "")).strip()

            strike_raw = _number(item.get("strike"))
            lot_size_raw = _number(item.get("lotsize"))

            if (
                not token
                or strike_raw is None
                or strike_raw <= 0
            ):
                continue

            # Angel option strikes are stored in paise.
            strike = strike_raw / 100.0

            lot_size = (
                int(lot_size_raw)
                if lot_size_raw and lot_size_raw > 0
                else None
            )

            contracts.append({
                "token": token,
                "symbol": symbol_text,
                "strike": strike,
                "option_type": option_type,
                "expiry": selected_expiry,
                "lot_size": lot_size,
                "exchange": "NFO",
            })

        strikes = sorted({
            item["strike"] for item in contracts
        })

        if not strikes:
            raise ValueError(
                "No valid NIFTY option strikes found"
            )

        atm_index = min(
            range(len(strikes)),
            key=lambda i: abs(strikes[i] - spot_value)
        )

        selected_strikes = set(
            strikes[
                max(0, atm_index - strike_count):
                min(len(strikes), atm_index + strike_count + 1)
            ]
        )

        selected_contracts = [
            item for item in contracts
            if item["strike"] in selected_strikes
        ]

        selected_contracts.sort(
            key=lambda item: (
                item["strike"],
                item["option_type"]
            )
        )

        tokens = list(dict.fromkeys(
            item["token"] for item in selected_contracts
        ))

        if not tokens:
            raise ValueError(
                "No option tokens available for WebSocket"
            )

        return {
            "status": "SUCCESS",
            "symbol": "NIFTY",
            "expiry": selected_expiry,
            "spot": spot_value,
            "atm_strike": strikes[atm_index],
            "strike_count": len(selected_strikes),
            "contracts": selected_contracts,
            "contract_count": len(selected_contracts),
            "websocket_subscription": {
                "mode": 3,
                "tokenList": [
                    {
                        "exchangeType": 2,
                        "tokens": tokens
                    }
                ],
            },
            "source": "Angel One Instrument Master",
            "live": False,
            "trading_signal_allowed": False,
            "note": (
                "Contracts are instrument-master metadata. "
                "Quotes are not live until fresh WebSocket ticks arrive."
            ),
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "symbol": "NIFTY",
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }


# ============================================================
# EXCHANGE TIMESTAMP VALIDATION
# ============================================================

def parse_exchange_timestamp(value):
    """Parse Angel exchange timestamp, normally epoch milliseconds."""

    try:
        if value is None or value == "":
            return None

        if isinstance(value, str) and any(
            ch in value for ch in ("-", "T", ":")
        ):
            parsed = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )

            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=IST)

            return parsed.astimezone(IST)

        timestamp = float(value)

        if not math.isfinite(timestamp) or timestamp <= 0:
            return None

        if timestamp > 100_000_000_000:
            timestamp /= 1000.0

        elif timestamp < 1_000_000_000:
            return None

        return datetime.fromtimestamp(
            timestamp,
            tz=IST
        )

    except (
        TypeError,
        ValueError,
        OverflowError,
        OSError
    ):
        return None


def validate_exchange_timestamp(
    value,
    current_time=None,
    max_age_seconds=DEFAULT_MAX_AGE_SECONDS
):
    current_time = current_time or now_ist()

    exchange_time = parse_exchange_timestamp(value)

    if exchange_time is None:
        return False

    age = (
        current_time - exchange_time
    ).total_seconds()

    return (
        -FUTURE_TOLERANCE_SECONDS
        <= age
        <= max_age_seconds
    )


def _quote_is_fresh(
    quote,
    current_time,
    max_age_seconds
):
    try:
        received_at = datetime.fromisoformat(
            str(quote["received_at"])
        )

        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=IST)

        received_at = received_at.astimezone(IST)

        received_age = (
            current_time - received_at
        ).total_seconds()

        exchange_time = parse_exchange_timestamp(
            quote.get("exchange_timestamp")
        )

        if exchange_time is None:
            return False, None, None

        exchange_age = (
            current_time - exchange_time
        ).total_seconds()

        received_ok = (
            0 <= received_age <= max_age_seconds
        )

        exchange_ok = (
            -FUTURE_TOLERANCE_SECONDS
            <= exchange_age
            <= max_age_seconds
        )

        if not (received_ok and exchange_ok):
            return False, exchange_time, exchange_age

        return True, exchange_time, exchange_age

    except (
        ValueError,
        TypeError,
        KeyError,
        OverflowError
    ):
        return False, None, None


# ============================================================
# NIFTY OPTION WEBSOCKET
# ============================================================

def start_nifty_option_websocket(
    smart_api,
    contracts_result
):
    """Start one SmartAPI WebSocket V2 subscription."""

    global _option_ws
    global _ws_thread
    global _ws_started
    global _ws_status
    global _subscribed_tokens
    global _active_contracts
    global _baseline_date

    with _ws_lock:

        if _ws_started:
            return {
                "status": _ws_status,
                "message": "Option WebSocket is already started.",
            }

        if (
            not isinstance(contracts_result, dict)
            or contracts_result.get("status") != "SUCCESS"
        ):
            return {
                "status": "ERROR",
                "message": (
                    "A successful option-contract response is required."
                ),
            }

        jwt_token = getattr(
            smart_api, "jwt_token", None
        )

        feed_token = getattr(
            smart_api, "feed_token", None
        )

        api_key = getattr(
            smart_api, "api_key", None
        )

        client_code = getattr(
            smart_api, "client_code", None
        )

        if not all((
            jwt_token,
            feed_token,
            api_key,
            client_code
        )):
            return {
                "status": "ERROR",
                "message": (
                    "Angel One session details are missing; "
                    "reconnect SmartAPI."
                ),
            }

        subscription = (
            contracts_result.get("websocket_subscription") or {}
        )

        token_list = subscription.get("tokenList")
        mode = subscription.get("mode", 3)

        _active_contracts = {
            str(item.get("token")): item
            for item in contracts_result.get("contracts", [])
            if isinstance(item, dict) and item.get("token")
        }

        _subscribed_tokens = set(_active_contracts)

        if (
            not _subscribed_tokens
            or not isinstance(token_list, list)
            or not token_list
        ):
            _active_contracts = {}
            _subscribed_tokens = set()

            return {
                "status": "ERROR",
                "message": (
                    "No valid option tokens are available."
                ),
            }

        with _quote_lock:
            _option_quotes.clear()
            _oi_baselines.clear()
            _baseline_date = now_ist().date()

        try:
            _option_ws = SmartWebSocketV2(
                jwt_token,
                api_key,
                client_code,
                feed_token,
            )

            def on_open(wsapp):
                global _ws_status

                try:
                    _option_ws.subscribe(
                        "nifty-options",
                        mode,
                        token_list,
                    )

                    _ws_status = "CONNECTED_SUBSCRIBED"

                except Exception:
                    _ws_status = "SUBSCRIPTION_ERROR"

            def on_data(wsapp, message):
                global _ws_status
                global _baseline_date

                if not isinstance(message, dict):
                    return

                token = str(
                    message.get("token", "")
                ).strip()

                if token not in _subscribed_tokens:
                    return

                raw_ltp = _number(
                    message.get("last_traded_price")
                )

                oi_value = _number(
                    message.get("open_interest")
                )

                volume_value = _number(
                    message.get("volume_trade_for_the_day")
                )

                exchange_timestamp = message.get(
                    "exchange_timestamp"
                )

                if raw_ltp is None or raw_ltp <= 0:
                    return

                if oi_value is None or oi_value < 0:
                    return

                if volume_value is None or volume_value < 0:
                    return

                current_time = now_ist()

                exchange_time = parse_exchange_timestamp(
                    exchange_timestamp
                )

                if exchange_time is None:
                    return

                exchange_age = (
                    current_time - exchange_time
                ).total_seconds()

                if not (
                    -FUTURE_TOLERANCE_SECONDS
                    <= exchange_age
                    <= DEFAULT_MAX_AGE_SECONDS
                ):
                    return

                # SmartAPI prices are conventionally in paise.
                ltp_rupees = raw_ltp / 100.0

                if (
                    not math.isfinite(ltp_rupees)
                    or ltp_rupees <= 0
                ):
                    return

                open_interest = int(oi_value)
                volume = int(volume_value)
                today = current_time.date()

                with _quote_lock:

                    if _baseline_date != today:
                        _oi_baselines.clear()
                        _baseline_date = today

                    if (
                        time(9, 15)
                        <= current_time.time()
                        <= time(15, 30)
                    ):
                        if token not in _oi_baselines:
                            _oi_baselines[token] = {
                                "open_interest": open_interest,
                                "captured_at": current_time.isoformat(),
                            }

                    baseline = _oi_baselines.get(token)

                    baseline_oi = (
                        baseline.get("open_interest")
                        if baseline else None
                    )

                    baseline_at = (
                        baseline.get("captured_at")
                        if baseline else None
                    )

                    oi_change = (
                        open_interest - baseline_oi
                        if baseline_oi is not None
                        else None
                    )

                    oi_change_percent = (
                        (oi_change / baseline_oi) * 100.0
                        if baseline_oi
                        else None
                    )

                    if baseline_oi is None:
                        change_status = "BASELINE_NOT_CAPTURED"

                    elif oi_change == 0:
                        change_status = "BASELINE_CAPTURED"

                    else:
                        change_status = "CALCULATED_SINCE_CAPTURE"

                    contract = _active_contracts.get(
                        token, {}
                    )

                    _option_quotes[token] = {
                        "token": token,
                        "symbol": contract.get("symbol"),
                        "strike": contract.get("strike"),
                        "option_type": contract.get("option_type"),
                        "expiry": contract.get("expiry"),
                        "lot_size": contract.get("lot_size"),
                        "ltp": ltp_rupees,
                        "open_interest": open_interest,
                        "volume": volume,
                        "baseline_oi": baseline_oi,
                        "baseline_at": baseline_at,
                        "oi_change": oi_change,
                        "oi_change_percent": oi_change_percent,
                        "oi_change_status": change_status,
                        "exchange_timestamp": exchange_timestamp,
                        "exchange_timestamp_ist": exchange_time.isoformat(),
                        "received_at": current_time.isoformat(),
                    }

                _ws_status = "RECEIVING_DATA"

            def on_error(wsapp, error):
                global _ws_status
                global _ws_started

                _ws_status = "ERROR"
                _ws_started = False

            def on_close(wsapp):
                global _ws_status
                global _ws_started

                _ws_status = "CLOSED"
                _ws_started = False

            _option_ws.on_open = on_open
            _option_ws.on_data = on_data
            _option_ws.on_error = on_error
            _option_ws.on_close = on_close

            _ws_status = "CONNECTING"
            _ws_started = True

            _ws_thread = threading.Thread(
                target=_option_ws.connect,
                name="nifty-option-websocket",
                daemon=True,
            )

            _ws_thread.start()

            return {
                "status": "CONNECTING",
                "message": (
                    "NIFTY option WebSocket connection started."
                ),
            }

        except Exception as error:
            _ws_status = "ERROR"
            _ws_started = False
            _option_ws = None

            return {
                "status": "ERROR",
                "message": str(error),
            }


def get_live_option_quotes(
    max_age_seconds=DEFAULT_MAX_AGE_SECONDS
):
    """Return only quotes passing both freshness checks."""

    try:
        max_age_seconds = int(max_age_seconds)

    except (TypeError, ValueError):
        max_age_seconds = DEFAULT_MAX_AGE_SECONDS

    max_age_seconds = max(
        1,
        min(max_age_seconds, 900)
    )

    current_time = now_ist()

    with _quote_lock:
        all_quotes = [
            dict(item)
            for item in _option_quotes.values()
        ]

    fresh_quotes = []

    for quote in all_quotes:
        fresh, exchange_time, exchange_age = _quote_is_fresh(
            quote,
            current_time,
            max_age_seconds
        )

        if not fresh:
            continue

        quote["exchange_timestamp_ist"] = (
            exchange_time.isoformat()
        )

        quote["exchange_age_seconds"] = round(
            max(0.0, exchange_age),
            2
        )

        fresh_quotes.append(quote)

    fresh_quotes.sort(
        key=lambda item: (
            item.get("strike") or 0,
            item.get("option_type") or ""
        )
    )

    is_live = (
        _ws_status == "RECEIVING_DATA"
        and bool(fresh_quotes)
    )

    baseline_count = sum(
        1
        for quote in fresh_quotes
        if quote.get("baseline_oi") is not None
    )

    return {
        "status": (
            "RECEIVING_DATA"
            if is_live
            else _ws_status
        ),
        "symbol": "NIFTY",
        "quote_count": len(fresh_quotes),
        "baseline_count": baseline_count,
        "quotes": fresh_quotes,
        "live": is_live,
        "trading_signal_allowed": False,
        "oi_change_basis": (
            "Change from the first valid OI captured by this "
            "running process during market hours; not official "
            "09:15 opening OI."
        ),
        "updated_at": current_time.isoformat(),
        "note": (
            "A quote must pass both exchange timestamp and "
            "server receive time checks. OI baseline is in RAM "
            "and resets after a process restart. No trade order "
            "is placed."
        ),
    }


# ============================================================
# NIFTY + SENSEX INDEX FUTURES CONTRACTS
# ============================================================

def get_index_futures_contract(
    symbol="NIFTY",
    expiry=None
):
    """Find nearest valid NIFTY or SENSEX index futures contract."""

    symbol = str(
        symbol or ""
    ).strip().upper()

    exchange_map = {
        "NIFTY": "NFO",
        "SENSEX": "BFO",
    }

    if symbol not in exchange_map:
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "message": "Unsupported futures symbol",
            "live": False,
            "trading_signal_allowed": False,
        }

    exchange = exchange_map[symbol]

    try:
        instruments = _get_instrument_master()
        today = now_ist().date()

        futures = []

        for item in instruments:

            if not isinstance(item, dict):
                continue

            item_name = str(
                item.get("name", "")
            ).strip().upper()

            item_exchange = str(
                item.get("exch_seg", "")
            ).strip().upper()

            item_type = str(
                item.get("instrumenttype", "")
            ).strip().upper()

            if item_name != symbol:
                continue

            if item_exchange != exchange:
                continue

            if item_type != "FUTIDX":
                continue

            expiry_text = str(
                item.get("expiry", "")
            ).strip().upper()

            expiry_day = _expiry_date(expiry_text)

            if expiry_day is None or expiry_day < today:
                continue

            if (
                expiry
                and expiry_text != str(expiry).strip().upper()
            ):
                continue

            token = str(
                item.get("token", "")
            ).strip()

            trading_symbol = str(
                item.get("symbol", "")
            ).strip()

            lot_size_raw = _number(
                item.get("lotsize")
            )

            if not token or not trading_symbol:
                continue

            futures.append({
                "token": token,
                "symbol": trading_symbol,
                "name": symbol,
                "exchange": exchange,
                "expiry": expiry_text,
                "expiry_date": expiry_day,
                "lot_size": (
                    int(lot_size_raw)
                    if lot_size_raw is not None
                    and lot_size_raw > 0
                    else None
                ),
            })

        if not futures:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "exchange": exchange,
                "message": (
                    f"No valid {symbol} FUTIDX contract "
                    f"found in {exchange} instrument master."
                ),
                "live": False,
                "trading_signal_allowed": False,
            }

        futures.sort(
            key=lambda item: item["expiry_date"]
        )

        selected = futures[0]

        return {
            "status": "SUCCESS",
            "symbol": symbol,
            "instrument_type": "FUTIDX",
            "token": selected["token"],
            "tradingsymbol": selected["symbol"],
            "exchange": selected["exchange"],
            "expiry": selected["expiry"],
            "lot_size": selected["lot_size"],
            "source": "Angel One Instrument Master",
            "live": False,
            "trading_signal_allowed": False,
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "exchange": exchange,
            "message": str(error),
            "live": False,
            "trading_signal_allowed": False,
        }


def get_nifty_futures_contract(expiry=None):
    """Backward-compatible NIFTY futures function."""

    return get_index_futures_contract(
        "NIFTY",
        expiry
    )


def get_sensex_futures_contract(expiry=None):
    """Return nearest valid SENSEX futures contract."""

    return get_index_futures_contract(
        "SENSEX",
        expiry
    )


# ============================================================
# NIFTY OPTION GREEKS
# ============================================================

def get_nifty_option_greeks(
    smart_api,
    expiry
):
    """Fetch NIFTY expiry-wise IV and Greeks from Angel SmartAPI."""

    expiry_text = str(
        expiry or ""
    ).strip().upper()

    try:
        if _expiry_date(expiry_text) is None:
            raise ValueError(
                "Expiry must use DDMMMYYYY format, e.g. 31DEC2026"
            )

        if (
            smart_api is None
            or not callable(
                getattr(smart_api, "optionGreek", None)
            )
        ):
            raise ValueError(
                "Angel SmartAPI optionGreek method is unavailable"
            )

        response = smart_api.optionGreek({
            "name": "NIFTY",
            "expirydate": expiry_text,
        })

        if not isinstance(response, dict):
            raise ValueError(
                "Invalid Option Greeks response"
            )

        if response.get("status") is not True:
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "expiry": expiry_text,
                "live": False,
                "trading_signal_allowed": False,
                "message": (
                    response.get("message")
                    or "Angel One Option Greeks API failed"
                ),
            }

        rows = response.get("data") or []

        if not isinstance(rows, list) or not rows:
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "expiry": expiry_text,
                "live": False,
                "trading_signal_allowed": False,
                "message": "Option Greeks data unavailable",
            }

        greeks = []

        for row in rows:

            if not isinstance(row, dict):
                continue

            strike = _number(
                row.get("strikePrice")
            )

            iv = _number(
                row.get("impliedVolatility")
            )

            option_type = str(
                row.get("optionType", "")
            ).strip().upper()

            if (
                strike is None
                or strike <= 0
                or iv is None
                or iv < 0
            ):
                continue

            if option_type not in ("CE", "PE"):
                continue

            greeks.append({
                "strike": strike,
                "option_type": option_type,
                "iv": iv,
                "delta": _number(row.get("delta")),
                "gamma": _number(row.get("gamma")),
                "theta": _number(row.get("theta")),
                "vega": _number(row.get("vega")),
                "trade_volume": _number(
                    row.get("tradeVolume")
                ),
            })

        if not greeks:
            raise ValueError(
                "No valid NIFTY Greeks records in Angel response"
            )

        return {
            "status": "SUCCESS",
            "symbol": "NIFTY",
            "expiry": expiry_text,
            "count": len(greeks),
            "greeks": greeks,
            "source": "Angel One Option Greeks API",
            "live": False,
            "trading_signal_allowed": False,
            "note": (
                "Angel Greeks response parsed successfully. "
                "This endpoint does not independently prove "
                "quote freshness; use as reference data."
            ),
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "symbol": "NIFTY",
            "expiry": expiry_text or None,
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }
