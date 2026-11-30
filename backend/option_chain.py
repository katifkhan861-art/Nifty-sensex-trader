
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

NSE_HOME = "https://www.nseindia.com"
NSE_OPTION_CHAIN = (
    "https://www.nseindia.com/api/option-chain-indices"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120.0.0.0 "
        "Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/option-chain",
}


def to_number(value):
    try:
        if value is None:
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def calculate_max_pain(chain):
    strikes = sorted(chain.keys())

    if not strikes:
        return None

    minimum_loss = None
    max_pain = None

    for settlement in strikes:
        total_loss = 0.0

        for strike, data in chain.items():
            call_oi = data["CE"]["oi"]
            put_oi = data["PE"]["oi"]

            call_loss = max(settlement - strike, 0) * call_oi
            put_loss = max(strike - settlement, 0) * put_oi

            total_loss += call_loss + put_loss

        if minimum_loss is None or total_loss < minimum_loss:
            minimum_loss = total_loss
            max_pain = settlement

    return max_pain


def get_option_chain(symbol="NIFTY", expiry=None):
    symbol = str(symbol).upper().strip()

    if symbol != "NIFTY":
        return {
            "status": "UNSUPPORTED",
            "message": "Abhi sirf NIFTY Option Chain supported hai.",
            "live": False,
        }

    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        # NSE homepage se session cookies lena
        home = session.get(
            NSE_HOME,
            timeout=15
        )
        home.raise_for_status()

        # Option Chain data lena
        response = session.get(
            NSE_OPTION_CHAIN,
            params={"symbol": symbol},
            timeout=20
        )
        response.raise_for_status()

        result = response.json()

        records = result.get("records", {})
        raw_data = records.get("data", [])
        expiry_dates = records.get("expiryDates", [])

        if not raw_data or not expiry_dates:
            raise ValueError("NSE ne Option Chain data nahi diya.")

        # Expiry select karna
        if expiry:
            if expiry not in expiry_dates:
                return {
                    "status": "INVALID_EXPIRY",
                    "available_expiries": expiry_dates,
                    "live": False,
                }
            selected_expiry = expiry
        else:
            selected_expiry = expiry_dates[0]

        chain = {}

        for item in raw_data:
            if item.get("expiryDate") != selected_expiry:
                continue

            strike = to_number(item.get("strikePrice"))

            if strike <= 0:
                continue

            ce = item.get("CE", {})
            pe = item.get("PE", {})

            chain[strike] = {
                "CE": {
                    "oi": to_number(ce.get("openInterest")),
                    "change_oi": to_number(
                        ce.get("changeinOpenInterest")
                    ),
                    "volume": to_number(
                        ce.get("totalTradedVolume")
                    ),
                    "iv": to_number(
                        ce.get("impliedVolatility")
                    ),
                    "ltp": to_number(ce.get("lastPrice")),
                },
                "PE": {
                    "oi": to_number(pe.get("openInterest")),
                    "change_oi": to_number(
                        pe.get("changeinOpenInterest")
                    ),
                    "volume": to_number(
                        pe.get("totalTradedVolume")
                    ),
                    "iv": to_number(
                        pe.get("impliedVolatility")
                    ),
                    "ltp": to_number(pe.get("lastPrice")),
                },
            }

        if not chain:
            raise ValueError("Selected expiry ka data nahi mila.")

        total_ce_oi = sum(
            row["CE"]["oi"] for row in chain.values()
        )
        total_pe_oi = sum(
            row["PE"]["oi"] for row in chain.values()
        )

        pcr = (
            total_pe_oi / total_ce_oi
            if total_ce_oi > 0
            else None
        )

        max_pain = calculate_max_pain(chain)

        source_time = records.get("timestamp")
        source_datetime = None
        is_fresh = False

        if source_time:
            try:
                source_datetime = datetime.strptime(
                    source_time,
                    "%d-%b-%Y %H:%M:%S"
                ).replace(tzinfo=IST)

                age = (
                    datetime.now(IST) - source_datetime
                ).total_seconds()

                is_fresh = 0 <= age <= 900

            except (ValueError, TypeError):
                is_fresh = False

        return {
            "status": "SUCCESS",
            "symbol": symbol,
            "expiry": selected_expiry,
            "source": "NSE",
            "source_timestamp": source_time,
            "fetched_at": datetime.now(IST).isoformat(),
            "live": is_fresh,
            "freshness": (
                "FRESH" if is_fresh else "STALE_OR_UNVERIFIED"
            ),
            "underlying_value": to_number(
                records.get("underlyingValue")
            ),
            "total_ce_oi": total_ce_oi,
            "total_pe_oi": total_pe_oi,
            "pcr": pcr,
            "max_pain": max_pain,
            "strikes": chain,
            "available_expiries": expiry_dates,
            "message": (
                "Data received. Live status depends on "
                "NSE source timestamp."
            ),
        }

    except Exception as error:
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "live": False,
            "message": str(error),
            "note": (
                "NSE data unavailable. Do not use this "
                "response for trading signals."
            ),
        }

    finally:
        session.close()
