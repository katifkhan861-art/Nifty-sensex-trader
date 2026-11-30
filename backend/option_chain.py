
import requests
import threading

from datetime import datetime
from zoneinfo import ZoneInfo

from SmartApi.smartWebSocketV2 import SmartWebSocketV2


IST = ZoneInfo("Asia/Kolkata")

MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)

_option_quotes = {}
_quote_lock = threading.Lock()

_option_ws = None
_ws_thread = None
_ws_started = False
_ws_status = "NOT_STARTED"

_subscribed_tokens = set()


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

        _subscribed_tokens = {
            str(token)
            for group in subscription["tokenList"]
            for token in group["tokens"]
        }

        with _quote_lock:
            _option_quotes.clear()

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

                if open_interest < 0 or volume < 0:
                    return

                # Angel One LTP is received in paise.
                ltp_rupees = raw_ltp / 100.0

                quote = {
                    "token": token,
                    "ltp": ltp_rupees,
                    "open_interest": open_interest,
                    "volume": volume,

                    # Unverified feed percentage is deliberately ignored.
                    "oi_change": None,
                    "oi_change_percent": None,
                    "oi_change_status": "UNAVAILABLE_UNVERIFIED",

                    "exchange_timestamp": exchange_timestamp,
                    "received_at": now_ist().isoformat(),
                }

                with _quote_lock:
                    _option_quotes[token] = quote

                _ws_status = "RECEIVING_DATA"

            except (ValueError, TypeError, OverflowError):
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

        except (ValueError, TypeError, KeyError):
            continue

    is_live = (
        _ws_status == "RECEIVING_DATA"
        and len(fresh_quotes) > 0
    )

    return {
        "status": (
            "RECEIVING_DATA"
            if is_live
            else _ws_status
        ),
        "symbol": "NIFTY",
        "quote_count": len(fresh_quotes),
        "quotes": fresh_quotes,
        "live": is_live,
        "trading_signal_allowed": False,
        "updated_at": current_time.isoformat(),
        "note": (
            "OI change, PCR and trading signals remain disabled "
            "until independently verified."
        ),
    }
