from datetime import datetime, timezone
import math


def _number(value):
    """Safely convert a value to a finite float."""
    try:
        if value is None or value == "":
            return 0.0

        number = float(value)

        if not math.isfinite(number):
            return 0.0

        return number

    except (TypeError, ValueError, OverflowError):
        return 0.0


def _normalise_expiry(value):
    if value is None:
        return ""

    return "".join(
        char for char in str(value).upper()
        if char.isalnum()
    )


def _get_rows():
    """Get fresh option quotes from the Angel One WebSocket cache."""
    try:
        from angel_option_chain import get_live_option_quotes

        result = get_live_option_quotes(max_age_seconds=180)

        if isinstance(result, list):
            return result

        if isinstance(result, dict):
            rows = result.get("quotes")

            if not isinstance(rows, list):
                rows = result.get("data", [])

            if isinstance(rows, list):
                return rows

        return []

    except Exception:
        return []


def get_option_chain(symbol="NIFTY", expiry=None):
    symbol = str(symbol).upper().strip()

    if symbol != "NIFTY":
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": "Currently only NIFTY option chain is supported."
        }

    rows = _get_rows()

    if not rows:
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": "No fresh Angel One option quotes received.",
            "PCR": None,
            "max_pain": None,
            "note": "PCR, IV and Max Pain are unavailable without fresh data."
        }

    if expiry:
        wanted_expiry = _normalise_expiry(expiry)

        rows = [
            row for row in rows
            if isinstance(row, dict)
            and _normalise_expiry(row.get("expiry")) == wanted_expiry
        ]

    if not rows:
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": "No fresh option quotes found for the requested expiry.",
            "PCR": None,
            "max_pain": None
        }

    strikes = {}
    valid_quote_count = 0
    oi_record_count = 0

    for row in rows:
        if not isinstance(row, dict):
            continue

        strike = _number(row.get("strike"))

        option_type = str(
            row.get("option_type", "")
        ).upper().strip()

        if strike <= 0:
            continue

        if option_type in ("CALL", "CE"):
            option_type = "CE"

        elif option_type in ("PUT", "PE"):
            option_type = "PE"

        else:
            continue

        valid_quote_count += 1

        if strike not in strikes:
            strikes[strike] = {
                "strike": strike,
                "CE_OI": 0,
                "PE_OI": 0,
                "CE_OI_change": 0,
                "PE_OI_change": 0,
                "CE_volume": 0,
                "PE_volume": 0
            }

        # Angel One WebSocket uses open_interest.
        # Older data formats may use oi.
        raw_oi = row.get("open_interest")

        if raw_oi is None:
            raw_oi = row.get("oi")

        oi = max(0, _number(raw_oi))

        oi_change = _number(
            row.get("oi_change")
        )

        volume = max(
            0,
            _number(row.get("volume"))
        )

        if oi > 0:
            oi_record_count += 1

        strikes[strike][f"{option_type}_OI"] += oi

        strikes[strike][f"{option_type}_OI_change"] += oi_change

        strikes[strike][f"{option_type}_volume"] += volume

    if not strikes:
        return {
            "status": "UNAVAILABLE",
            "symbol": symbol,
            "expiry": expiry,
            "live": False,
            "trading_signal_allowed": False,
            "message": "No valid option strike records received.",
            "PCR": None,
            "max_pain": None
        }

    chain = [
        strikes[strike]
        for strike in sorted(strikes)
    ]

    total_ce_oi = sum(
        item["CE_OI"] for item in chain
    )

    total_pe_oi = sum(
        item["PE_OI"] for item in chain
    )

    total_ce_change = sum(
        item["CE_OI_change"] for item in chain
    )

    total_pe_change = sum(
        item["PE_OI_change"] for item in chain
    )

    total_ce_volume = sum(
        item["CE_volume"] for item in chain
    )

    total_pe_volume = sum(
        item["PE_volume"] for item in chain
    )

    # Do not calculate PCR from missing or zero OI.
    pcr = None

    if oi_record_count > 0 and total_ce_oi > 0:
        pcr = round(
            total_pe_oi / total_ce_oi,
            4
        )

    # Max Pain is calculated only when actual OI exists.
    max_pain = None
    minimum_payout = None

    if oi_record_count > 0:

        for settlement_price in sorted(strikes):
            payout = 0

            for item in chain:
                strike = item["strike"]

                call_intrinsic = max(
                    settlement_price - strike,
                    0
                )

                put_intrinsic = max(
                    strike - settlement_price,
                    0
                )

                payout += (
                    item["CE_OI"] * call_intrinsic
                )

                payout += (
                    item["PE_OI"] * put_intrinsic
                )

            if (
                minimum_payout is None
                or payout < minimum_payout
            ):
                minimum_payout = payout
                max_pain = settlement_price

    detected_expiries = sorted({
        str(row.get("expiry"))
        for row in rows
        if isinstance(row, dict) and row.get("expiry")
    })

    return {
        "status": "SUCCESS",
        "symbol": symbol,

        "expiry": expiry or (
            detected_expiries[0]
            if detected_expiries
            else None
        ),

        "live": True,

        # Option-chain data alone must never authorize a trade.
        "trading_signal_allowed": False,

        "last_updated": datetime.now(
            timezone.utc
        ).isoformat(),

        "quote_count": valid_quote_count,
        "oi_record_count": oi_record_count,

        "total_CE_OI": total_ce_oi,
        "total_PE_OI": total_pe_oi,

        "total_CE_OI_change": total_ce_change,
        "total_PE_OI_change": total_pe_change,

        "total_CE_volume": total_ce_volume,
        "total_PE_volume": total_pe_volume,

        "PCR": pcr,
        "max_pain": max_pain,

        "option_chain": chain,

        "IV": None,

        "message": "Angel One option quotes processed.",

        "note": (
            "PCR and Max Pain are estimates from received WebSocket OI. "
            "OI change uses the session baseline, not official opening OI. "
            "IV is not connected in this module. "
            "Trading signals remain disabled until all required data "
            "and option contracts are independently validated."
        )
    }
