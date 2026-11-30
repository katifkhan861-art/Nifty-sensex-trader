
import requests
import threading
import time

from datetime import datetime
from zoneinfo import ZoneInfo

from SmartApi.smartWebSocketV2 import SmartWebSocketV2


IST = ZoneInfo("Asia/Kolkata")

MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)

# Live option quote cache
_option_quotes = {}
_quote_lock = threading.Lock()

_option_ws = None
_ws_thread = None
_ws_started = False
_ws_status = "NOT_STARTED"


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

        today = datetime.now(IST).date()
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
                    expiry_text, "%d%b%Y"
                ).date()
            except (ValueError, TypeError):
                continue

            if expiry_date < today:
                continue

            expiry_map[expiry_date] = expiry_text

        if not expiry_map:
            raise ValueError("No valid NIFTY expiry found")

        available = sorted(expiry_map.keys())

        if expiry:
            selected_date = datetime.strptime(
                expiry, "%d%b%Y"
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
                "lot_size": int(item.get("lotsize", 0)),
            })

        strikes = sorted({
            c["strike"] for c in contracts
        })

        if not strikes:
            raise ValueError("No option strikes found")

        atm_index = min(
            range(len(strikes)),
            key=lambda i: abs(strikes[i] - spot)
        )

        start = max(0, atm_index - strike_count)
        end = min(len(strikes), atm_index + strike_count + 1)

        selected_strikes = set(strikes[start:end])

        selected_contracts = [
            c for c in contracts
            if c["strike"] in selected_strikes
        ]

        if not selected_contracts:
            raise ValueError("No matching contracts found")

        tokens = list(dict.fromkeys(
            c["token"] for c in selected_contracts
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
            "note": (
                "Contracts found. Live quotes require "
                "a verified WebSocket connection."
            ),
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "live": False,
            "message": str(error),
            "trading_signal_allowed": False,
        }


def start_nifty_option_websocket(
    smart_api,
    contracts_result,
):
    global _option_ws, _ws_thread, _ws_started, _ws_status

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

    if not jwt_token or not feed_token:
        return {
            "status": "ERROR",
            "message": "Angel One session tokens unavailable.",
        }

    try:
        _option_ws = SmartWebSocketV2(
            jwt_token,
            smart_api.api_key,
            smart_api.client_code,
            feed_token,
        )

        subscription = contracts_result[
            "websocket_subscription"
        ]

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

            if not token:
                return

            quote = {
                "token": token,
                "ltp": message.get("last_traded_price"),
                "open_interest": message.get("open_interest"),
                "volume": message.get("volume_trade_for_the_day"),
                "oi_change_percent": message.get(
                    "open_interest_change_percentage"
                ),
                "exchange_timestamp": message.get(
                    "exchange_timestamp"
                ),
                "received_at": datetime.now(IST).isoformat(),
            }

            with _quote_lock:
                _option_quotes[token] = quote

            _ws_status = "RECEIVING_DATA"

        def on_error(wsapp, error):
            global _ws_status
            _ws_status = "ERROR"

        def on_close(wsapp):
            global _ws_status
            _ws_status = "CLOSED"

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


def get_live_option_quotes():
    with _quote_lock:
        quotes = list(_option_quotes.values())

    return {
        "status": _ws_status,
        "updated_at": datetime.now(IST).isoformat(),
        "quote_count": len(quotes),
        "quotes": quotes,
        "live": bool(quotes),
    }
