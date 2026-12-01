
import pyotp
from SmartApi import SmartConnect

from config import (
    ANGEL_API_KEY,
    ANGEL_CLIENT_CODE,
    ANGEL_PASSWORD,
    ANGEL_TOTP_SECRET,
)


def connect_angel():
    """
    Connect to Angel One SmartAPI.

    Authentication tokens are stored in server memory only.
    Never print or expose credentials or authentication tokens.
    """

    credentials = {
        "ANGEL_API_KEY": ANGEL_API_KEY,
        "ANGEL_CLIENT_CODE": ANGEL_CLIENT_CODE,
        "ANGEL_PASSWORD": ANGEL_PASSWORD,
        "ANGEL_TOTP_SECRET": ANGEL_TOTP_SECRET,
    }

    missing = [
        name
        for name, value in credentials.items()
        if not isinstance(value, str) or not value.strip()
    ]

    if missing:
        raise ValueError(
            "Angel One credentials missing: "
            + ", ".join(missing)
        )

    # Validate TOTP secret before attempting login.
    try:
        totp_generator = pyotp.TOTP(
            ANGEL_TOTP_SECRET.strip()
        )
        totp_code = totp_generator.now()

    except Exception as exc:
        raise ValueError(
            "Invalid Angel One TOTP secret configuration"
        ) from exc

    if not totp_code or len(totp_code) != 6:
        raise RuntimeError(
            "Could not generate a valid Angel One TOTP"
        )

    smart_api = SmartConnect(
        api_key=ANGEL_API_KEY.strip()
    )

    # These attributes are also used by the option WebSocket module.
    smart_api.api_key = ANGEL_API_KEY.strip()
    smart_api.client_code = ANGEL_CLIENT_CODE.strip()

    try:
        session = smart_api.generateSession(
            ANGEL_CLIENT_CODE.strip(),
            ANGEL_PASSWORD.strip(),
            totp_code,
        )

    except Exception as exc:
        raise RuntimeError(
            "Angel One login request failed"
        ) from exc

    if not isinstance(session, dict):
        raise RuntimeError(
            "Invalid Angel One login response"
        )

    if session.get("status") is not True:
        message = session.get("message") or "Login failed"
        raise RuntimeError(
            f"Angel One login failed: {message}"
        )

    session_data = session.get("data")

    if not isinstance(session_data, dict):
        raise RuntimeError(
            "Angel One session data is missing"
        )

    jwt_token = session_data.get("jwtToken")
    feed_token = session_data.get("feedToken")
    refresh_token = session_data.get("refreshToken")

    if not jwt_token or not feed_token:
        raise RuntimeError(
            "Angel One JWT token or Feed Token unavailable"
        )

    # Keep authentication tokens in memory only.
    smart_api.jwt_token = jwt_token
    smart_api.feed_token = feed_token

    if refresh_token:
        smart_api.refresh_token = refresh_token

    return smart_api
