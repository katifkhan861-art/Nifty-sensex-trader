
from SmartApi import SmartConnect
import pyotp

from config import (
    ANGEL_API_KEY,
    ANGEL_CLIENT_CODE,
    ANGEL_PASSWORD,
    ANGEL_TOTP_SECRET,
)


def connect_angel():
    if not all([
        ANGEL_API_KEY,
        ANGEL_CLIENT_CODE,
        ANGEL_PASSWORD,
        ANGEL_TOTP_SECRET,
    ]):
        raise ValueError(
            "Angel One credentials are not configured"
        )

    smart_api = SmartConnect(
        api_key=ANGEL_API_KEY
    )

    totp = pyotp.TOTP(
        ANGEL_TOTP_SECRET
    ).now()

    session = smart_api.generateSession(
        ANGEL_CLIENT_CODE,
        ANGEL_PASSWORD,
        totp
    )

    if not session or not session.get("status"):
        raise RuntimeError(
            "Angel One login failed"
        )

    session_data = session.get("data") or {}

    jwt_token = session_data.get("jwtToken")
    feed_token = session_data.get("feedToken")

    if not jwt_token or not feed_token:
        raise RuntimeError(
            "Angel One JWT or Feed Token unavailable"
        )

    # Keep tokens in memory only.
    # Never print or expose these values.
    smart_api.jwt_token = jwt_token
    smart_api.feed_token = feed_token

    return smart_api
