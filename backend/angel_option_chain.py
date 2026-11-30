
import requests
import threading

from datetime import datetime, time
from zoneinfo import ZoneInfo

from SmartApi.smartWebSocketV2 import SmartWebSocketV2


IST = ZoneInfo("Asia/Kolkata")

MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)

_option_quotes = {}
_oi_baselines = {}

_quote_lock = threading.Lock()

_option_ws = None
_ws_thread = None
_ws_started = False
_ws_status = "NOT_STARTED"

_subscribed_tokens = set()
_active_contracts = {}
_baseline_date = None


def now_ist():
    return datetime.now(IST)


def get_nifty_option_contracts(
    spot,
    expiry=None,
    strike_count=10,
):
    try:
        spot = float(spot)
        strike_count = int(strike_count)

        if spot <= 0 or strike_count < 1:
            raise ValueError("Invalid spot or strike count")

        response = requests.get(
            MASTER_URL,
            timeout=40,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json",
            },
        )
        response.raise_for_status()

        instruments = response.json()
        today = now_ist().date()

        expiry_map = {}

        for item in instruments:
            if (
                item.get("exch_seg") != "NFO"
                or item.get("name") != "NIFTY"
                or item.get("instrumenttype") != "OPTIDX"
            ):
                continue

            expiry_text = item.get("expiry", "")

            try:
                expiry_date = datetime.strptime(
                    expiry_text,
                    "%d%b%Y",
                ).date()
            except (ValueError, TypeError):
                continue

            if expiry_date >= today:
                expiry_map[expiry_date] = expiry_text

        if not expiry_map:
            raise ValueError("No valid NIFTY expiry found")

        available = sorted(expiry_map.keys())

        if expiry:
            selected_date = datetime.strptime(
                expiry,
                "%d%b%Y",
            ).date()

            if selected_date not in expiry_map:
                return {
                    "status": "INVALID_EXPIRY",
                    "available_expiries": [
                        expiry_map[d] for d in available
                    ],
                    "live": False,
                    "trading_signal_allowed": False,
                }
        else:
            selected_date = available[0]

        selected_expiry = expiry_map[selected_date]

        contracts = []

        for item in instruments:
            if (
                item.get("exch_seg") != "NFO"
                or item.get("name") != "NIFTY"
                or item.get("instrumenttype") != "OPTIDX"
                or item.get("expiry") != selected_expiry
            ):
                continue

            try:
                strike = float(item["strike"]) / 100
                lot_size = int(item.get("lotsize", 0))
            except (ValueError, TypeError, KeyError):
                continue

            option_type = item.get("symbol", "")[-2:]

            if option_type not in ("CE", "PE"):
                continue

            contracts.append({
                "token": str(item["token"]),
                "symbol": item["symbol"],
                "strike": strike,
                "option_type": option_type,
                "expiry": selected_expiry,
                "lot_size": lot_size,
            })

        strikes = sorted({
            contract["strike"]
            for contract in contracts
        })

        if not strikes:
            raise ValueError("No option strikes found")

        atm_index = min(
            range(len(strikes)),
            key=lambda index: abs(strikes[index] - spot),
        )

        start = max(0, atm_index - strike_count)
        end = min(
            len(strikes),
            atm_index + strike_count + 1,
        )

        selected_strikes = set(strikes[start:end])

        selected_contracts = [
            contract
            for contract in contracts
            if contract["strike"] in selected_strikes
        ]

        if not selected_contracts:
            raise ValueError("No matching contracts found")

        tokens = list(dict.fromkeys(
            contract["token"]
            for contract in selected_contracts
        ))

        return {
            "status": "SUCCESS",
            "symbol": "NIFTY",
            "expiry": selected_expiry,
            "spot": spot,
            "atm_strike": strikes[atm_index],
            "strike_count": len(selected_strikes),
            "contract_count": len(selected_contracts),
            "contracts": selected_contracts,
            "websocket_subscription": {
                "mode": 3,
                "tokenList": [{
                    "exchangeType": 2,
                    "tokens": tokens,
                }],
            },
            "source": "Angel One Instrument Master",
            "live": False,
            "trading_signal_allowed": False,
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }


def start_nifty_option_websocket(
    smart_api,
    contracts_result,
):
    global _option_ws
    global _ws_thread
    global _ws_started
    global _ws_status
    global _subscribed_tokens
    global _active_contracts
    global _baseline_date

    if _ws_started:
        return {
            "status": _ws_status,
            "message": "Option WebSocket already started.",
        }

    if contracts_result.get("status") != "SUCCESS":
        return {
            "status": "ERROR",
            "message": "Valid option contracts are required.",
        }

    jwt_token = getattr(smart_api, "jwt_token", None)
    feed_token = getattr(smart_api, "feed_token", None)
    api_key = getattr(smart_api, "api_key", None)
    client_code = getattr(smart_api, "client_code", None)

    if not all([
        jwt_token,
        feed_token,
        api_key,
        client_code,
    ]):
        return {
            "status": "ERROR",
            "message": "Angel One session details unavailable.",
        }

    try:
        subscription = contracts_result[
            "websocket_subscription"
        ]

        _active_contracts = {
            str(item["token"]): item
            for item in contracts_result.get("contracts", [])
            if item.get("token")
        }

        _subscribed_tokens = set(_active_contracts)

        if not _subscribed_tokens:
            return {
                "status": "ERROR",
                "message": "No option tokens available.",
            }

        with _quote_lock:
            _option_quotes.clear()
            _oi_baselines.clear()
            _baseline_date = None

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
                    subscription["mode"],
                    subscription["tokenList"],
                )
                _ws_status = "CONNECTED_SUBSCRIBED"

            except Exception:
                _ws_status = "SUBSCRIPTION_ERROR"

        def on_data(wsapp, message):
            global _ws_status
            global _baseline_date

            if not isinstance(message, dict):
                return

            token = str(message.get("token", ""))

            if token not in _subscribed_tokens:
                return

            try:
                raw_ltp = int(
                    message.get("last_traded_price", 0)
                )

                open_interest = int(
                    message.get("open_interest", 0)
                )

                volume = int(
                    message.get("volume_trade_for_the_day", 0)
                )

                exchange_timestamp = int(
                    message.get("exchange_timestamp", 0)
                )

                if raw_ltp <= 0:
                    return

                if open_interest <= 0 or volume < 0:
                    return

                current_time = now_ist()
                today = current_time.date()

                # Existing feed conversion assumption.
                ltp_rupees = raw_ltp / 100.0

                oi_change = None
                oi_change_percent = None
                baseline_oi = None
                baseline_at = None

                oi_change_status = "BASELINE_NOT_CAPTURED"

                with _quote_lock:

                    # Reset baseline on a new IST date.
                    if _baseline_date != today:
                        _oi_baselines.clear()
                        _baseline_date = today

                    market_open = time(9, 15)
                    market_close = time(15, 30)

                    # Capture first received OI during market hours.
                    if (
                        market_open <= current_time.time()
                        <= market_close
                    ):
                        if token not in _oi_baselines:
                            _oi_baselines[token] = {
                                "open_interest": open_interest,
                                "captured_at": current_time.isoformat(),
                            }

                    baseline = _oi_baselines.get(token)

                    if baseline:
                        baseline_oi = baseline["open_interest"]
                        baseline_at = baseline["captured_at"]

                        oi_change = (
                            open_interest - baseline_oi
                        )

                        if baseline_oi > 0:
                            oi_change_percent = (
                                oi_change / baseline_oi
                            ) * 100.0

                        if open_interest == baseline_oi:
                            oi_change_status = "BASELINE_CAPTURED"
                        else:
                            oi_change_status = "CALCULATED_SINCE_CAPTURE"

                    contract = _active_contracts.get(token, {})

                    quote = {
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
                        "oi_change_status": oi_change_status,

                        "exchange_timestamp": exchange_timestamp,
                        "received_at": current_time.isoformat(),
                    }

                    _option_quotes[token] = quote

                _ws_status = "RECEIVING_DATA"

            except (
                ValueError,
                TypeError,
                OverflowError,
            ):
                return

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
            daemon=True,
        )

        _ws_thread.start()

        return {
            "status": "CONNECTING",
            "message": "Option WebSocket connection started.",
        }

    except Exception as error:
        _ws_status = "ERROR"
        _ws_started = False

        return {
            "status": "ERROR",
            "message": str(error),
        }


def get_live_option_quotes(max_age_seconds=180):
    current_time = now_ist()

    with _quote_lock:
        all_quotes = list(_option_quotes.values())

    fresh_quotes = []

    for quote in all_quotes:
        try:
            received_at = datetime.fromisoformat(
                quote["received_at"]
            )

            age = (
                current_time - received_at
            ).total_seconds()

            if 0 <= age <= max_age_seconds:
                fresh_quotes.append(quote)

        except (
            ValueError,
            TypeError,
            KeyError,
        ):
            continue

    is_live = (
        _ws_status == "RECEIVING_DATA"
        and len(fresh_quotes) > 0
    )

    baseline_count = sum(
        1 for quote in fresh_quotes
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

        # Trading signals remain disabled pending validation.
        "trading_signal_allowed": False,

        "oi_change_basis": (
            "Change from the first valid OI captured during "
            "the current trading session, not official 9:15 OI."
        ),

        "updated_at": current_time.isoformat(),

        "note": (
            "OI baseline is stored in RAM and resets after "
            "a Render restart. PCR, IV, Max Pain and trading "
            "signals remain disabled until independently verified."
        ),
    }
def get_nifty_futures_contract(expiry=None):
    """
    Angel One Instrument Master se nearest
    NIFTY Futures contract find karta hai.
    """

    try:
        response = requests.get(
            MASTER_URL,
            timeout=40,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json",
            },
        )
        response.raise_for_status()

        instruments = response.json()
        today = now_ist().date()

        futures = []

        for item in instruments:
            if (
                item.get("exch_seg") != "NFO"
                or item.get("name") != "NIFTY"
                or item.get("instrumenttype") != "FUTIDX"
            ):
                continue

            expiry_text = item.get("expiry", "")

            try:
                expiry_date = datetime.strptime(
                    expiry_text,
                    "%d%b%Y",
                ).date()
            except (ValueError, TypeError):
                continue

            if expiry_date < today:
                continue

            futures.append({
                "token": str(item.get("token", "")),
                "symbol": item.get("symbol"),
                "name": item.get("name"),
                "exchange": item.get("exch_seg"),
                "expiry": expiry_text,
                "expiry_date": expiry_date,
                "lot_size": int(item.get("lotsize", 0)),
            })

        if expiry:
            futures = [
                item for item in futures
                if item["expiry"] == expiry
            ]

        if not futures:
            return {
                "status": "UNAVAILABLE",
                "message": "NIFTY Futures contract not found.",
                "live": False,
                "trading_signal_allowed": False,
            }

        futures.sort(
            key=lambda item: item["expiry_date"]
        )

        selected = futures[0]

        return {
            "status": "SUCCESS",
            "symbol": "NIFTY",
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
            "message": str(error),
            "live": False,
            "trading_signal_allowed": False,
        }
def get_nifty_option_greeks(smart_api, expiry):
    """
    Angel One se NIFTY ke strike-wise Option Greeks aur IV.
    """

    try:
        expiry = str(expiry).strip().upper()

        datetime.strptime(expiry, "%d%b%Y")

        response = smart_api.optionGreek({
            "name": "NIFTY",
            "expirydate": expiry,
        })

        if not isinstance(response, dict):
            raise ValueError("Invalid Option Greeks response")

        if response.get("status") is not True:
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "expiry": expiry,
                "live": False,
                "trading_signal_allowed": False,
                "message": response.get("message", "Angel One API failed"),
            }

        rows = response.get("data") or []

        if not isinstance(rows, list) or not rows:
            return {
                "status": "UNAVAILABLE",
                "symbol": "NIFTY",
                "expiry": expiry,
                "live": False,
                "trading_signal_allowed": False,
                "message": "Option Greeks data unavailable",
            }

        greeks = []

        for row in rows:
            try:
                strike = float(row["strikePrice"])
                iv = float(row["impliedVolatility"])

                if strike <= 0 or iv < 0:
                    continue

                option_type = str(row.get("optionType", "")).upper()

                if option_type not in ("CE", "PE"):
                    continue

                greeks.append({
                    "strike": strike,
                    "option_type": option_type,
                    "iv": iv,
                    "delta": float(row.get("delta", 0)),
                    "gamma": float(row.get("gamma", 0)),
                    "theta": float(row.get("theta", 0)),
                    "vega": float(row.get("vega", 0)),
                    "trade_volume": float(row.get("tradeVolume", 0)),
                })

            except (ValueError, TypeError, KeyError):
                continue

        if not greeks:
            raise ValueError("No valid NIFTY Greeks records")

        return {
            "status": "SUCCESS",
            "symbol": "NIFTY",
            "expiry": expiry,
            "count": len(greeks),
            "greeks": greeks,
            "source": "Angel One Option Greeks API",
            "live": False,
            "trading_signal_allowed": False,
            "note": "IV and Greeks data received. Freshness and market-time validation pending.",
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "symbol": "NIFTY",
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": str(error),
        }
