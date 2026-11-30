
def get_option_chain(symbol="NIFTY", expiry=None):
    return {
        "status": "UNAVAILABLE",
        "symbol": symbol,
        "expiry": expiry,
        "live": False,
        "trading_signal_allowed": False,
        "message": "NSE option chain data is unavailable. Live PCR, IV and Max Pain are disabled.",
        "note": "Do not use this response for trading signals."
    }
