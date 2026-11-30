
import requests
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)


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
                "Contract tokens found. Live prices and OI "
                "will be verified separately through WebSocket."
            ),
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "live": False,
            "message": str(error),
            "trading_signal_allowed": False,
        }
