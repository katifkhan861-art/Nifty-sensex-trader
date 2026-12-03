
from datetime import datetime
import math


def _number(value):
    """Safely convert a value to a finite float."""
    try:
        if value is None or value == "":
            return None
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _normalise_expiry(value):
    if value is None:
        return ""
    return "".join(
        char for char in str(value).upper()
        if char.isalnum()
    )


def _get_rows(max_age_seconds=180):
    """Accept only fresh live Angel One WebSocket option quotes."""
    try:
        from angel_option_chain import get_live_option_quotes

        result = get_live_option_quotes(
            max_age_seconds=max_age_seconds
        )

        if not isinstance(result, dict):
            return []

        if result.get("live") is not True:
            return []

        rows = result.get("quotes")
        if not isinstance(rows, list):
            rows = result.get("data", [])

        if not isinstance(rows, list):
            return []

        return [
            row for row in rows
            if isinstance(row, dict)
        ]

    except Exception:
        return []


def _empty_result(symbol, expiry, message):
    return {
        "status": "UNAVAILABLE",
        "symbol": symbol,
        "expiry": expiry,
        "live": False,
        "trading_signal_allowed": False,
        "quote_count": 0,
        "oi_record_count": 0,
        "total_CE_OI": 0,
        "total_PE_OI": 0,
        "PCR": None,
        "max_pain": None,
        "IV": None,
        "option_chain": [],
        "message": message,
        "premium_entry": None,
        "premium_stop_loss": None,
        "premium_target_1": None,
        "premium_target_2": None,
        "premium_status": "UNAVAILABLE",
    }


def _calculate_max_pain(chain):
    """Estimate Max Pain from the received strike-wise OI."""
    if not chain:
        return None

    candidates = sorted({
        item["strike"] for item in chain
    })

    best_strike = None
    minimum_payout = None

    for settlement_price in candidates:
        payout = 0.0

        for item in chain:
            strike = item["strike"]

            call_intrinsic = max(
                settlement_price - strike, 0
            )
            put_intrinsic = max(
                strike - settlement_price, 0
            )

            payout += item["CE_OI"] * call_intrinsic
            payout += item["PE_OI"] * put_intrinsic

        if (
            minimum_payout is None
            or payout < minimum_payout
        ):
            minimum_payout = payout
            best_strike = settlement_price

    return best_strike


def get_option_chain(symbol="NIFTY", expiry=None):
    symbol = str(symbol).upper().strip()

    if symbol != "NIFTY":
        return _empty_result(
            symbol,
            expiry,
            "Currently only NIFTY option chain is supported. "
            "SENSEX option premium feed is not available here."
        )

    rows = _get_rows(max_age_seconds=180)

    if not rows:
        return _empty_result(
            symbol,
            expiry,
            "No fresh Angel One option WebSocket quotes received."
        )

    if expiry:
        wanted_expiry = _normalise_expiry(expiry)
        rows = [
            row for row in rows
            if _normalise_expiry(row.get("expiry"))
            == wanted_expiry
        ]

    if not rows:
        return _empty_result(
            symbol,
            expiry,
            "No fresh option quotes found for requested expiry."
        )

    strikes = {}
    valid_quote_count = 0
    oi_record_count = 0
    latest_quote_time = None

    for row in rows:
        strike = _number(row.get("strike"))

        if strike is None or strike <= 0:
            continue

        option_type = str(
            row.get("option_type", "")
        ).upper().strip()

        if option_type in ("CALL", "CE"):
            option_type = "CE"
        elif option_type in ("PUT", "PE"):
            option_type = "PE"
        else:
            continue

        ltp = _number(row.get("ltp"))

        if ltp is None or ltp <= 0:
            continue

        raw_oi = row.get("open_interest")
        if raw_oi is None:
            raw_oi = row.get("oi")

        oi = _number(raw_oi)

        if oi is None or oi < 0:
            continue

        oi_change = _number(row.get("oi_change"))
        volume = _number(row.get("volume"))

        if volume is None or volume < 0:
            volume = 0

        bid = _number(row.get("bid"))
        ask = _number(row.get("ask"))

        if strike not in strikes:
            strikes[strike] = {
                "strike": strike,
                "CE_OI": 0,
                "PE_OI": 0,
                "CE_OI_change": 0,
                "PE_OI_change": 0,
                "CE_volume": 0,
                "PE_volume": 0,
                "CE_LTP": None,
                "PE_LTP": None,
                "CE_bid": None,
                "PE_bid": None,
                "CE_ask": None,
                "PE_ask": None,
            }

        valid_quote_count += 1

        if oi > 0:
            oi_record_count += 1

        strikes[strike][f"{option_type}_OI"] += oi

        if oi_change is not None:
            strikes[strike][
                f"{option_type}_OI_change"
            ] += oi_change

        strikes[strike][
            f"{option_type}_volume"
        ] += volume

        strikes[strike][
            f"{option_type}_LTP"
        ] = ltp

        strikes[strike][f"{option_type}_bid"] = bid
        strikes[strike][f"{option_type}_ask"] = ask

        timestamp = row.get("exchange_timestamp_ist")

        if timestamp:
            try:
                parsed = datetime.fromisoformat(
                    str(timestamp)
                )

                if (
                    latest_quote_time is None
                    or parsed > latest_quote_time
                ):
                    latest_quote_time = parsed

            except (TypeError, ValueError):
                pass

    if not strikes or valid_quote_count == 0:
        return _empty_result(
            symbol,
            expiry,
            "No valid option quote records received."
        )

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

    pcr = None
    if oi_record_count > 0 and total_ce_oi > 0:
        pcr = round(total_pe_oi / total_ce_oi, 4)

    max_pain = None
    if oi_record_count > 0:
        max_pain = _calculate_max_pain(chain)

    detected_expiries = sorted({
        str(row.get("expiry"))
        for row in rows
        if row.get("expiry")
    })

    selected_expiry = (
        expiry
        or (
            detected_expiries[0]
            if detected_expiries
            else None
        )
    )

    return {
        "status": "SUCCESS",
        "symbol": symbol,
        "expiry": selected_expiry,
        "live": True,
        "trading_signal_allowed": False,

        "last_updated": (
            latest_quote_time.isoformat()
            if latest_quote_time
            else None
        ),

        "quote_count": valid_quote_count,
        "oi_record_count": oi_record_count,
        "strike_count": len(chain),

        "total_CE_OI": total_ce_oi,
        "total_PE_OI": total_pe_oi,
        "total_CE_OI_change": total_ce_change,
        "total_PE_OI_change": total_pe_change,
        "total_CE_volume": total_ce_volume,
        "total_PE_volume": total_pe_volume,

        "PCR": pcr,
        "max_pain": max_pain,
        "option_chain": chain,

        # IV and premium risk levels are not fabricated.
        "IV": None,
        "premium_entry": None,
        "premium_stop_loss": None,
        "premium_target_1": None,
        "premium_target_2": None,
        "premium_status": "UNAVAILABLE",

        "message": "Angel One option quotes processed.",

        "note": (
            "PCR and Max Pain are estimates from received contracts "
            "and OI. OI change uses the first captured process "
            "baseline, not official 09:15 opening OI. IV requires "
            "a separate verified Greeks feed. Premium entry, SL "
            "and targets remain unavailable until verified option "
            "premium history and risk levels are available. "
            "Option-chain data alone never authorizes a trade."
        ),
    }
