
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
    Credentials and authentication tokens are never logged.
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
            "Missing Angel One configuration: "
            + ", ".join(missing)
        )

    api_key = ANGEL_API_KEY.strip()
    client_code = ANGEL_CLIENT_CODE.strip()
    password = ANGEL_PASSWORD.strip()
    totp_secret = ANGEL_TOTP_SECRET.strip().replace(" ", "")

    try:
        totp_code = pyotp.TOTP(totp_secret).now()
    except Exception as exc:
        raise RuntimeError(
            "TOTP generation failed. Check TOTP secret."
        ) from exc

    if len(totp_code) != 6 or not totp_code.isdigit():
        raise RuntimeError("Invalid generated TOTP code")

    try:
        smart_api = SmartConnect(api_key=api_key)

        session = smart_api.generateSession(
            client_code,
            password,
            totp_code,
        )

    except Exception as exc:
        # Show the real error without exposing credentials.
        raise RuntimeError(
            "Angel One authentication request failed: "
            f"{type(exc).__name__}: {str(exc)[:300]}"
        ) from exc

    if not isinstance(session, dict):
        raise RuntimeError("Invalid Angel One session response")

    if session.get("status") is not True:
        message = session.get("message") or "Login rejected"
        error_code = session.get("errorcode") or "Unknown"

        raise RuntimeError(
            f"Angel One login rejected: {message}; "
            f"error code: {error_code}"
        )

    session_data = session.get("data")

    if not isinstance(session_data, dict):
        raise RuntimeError(
            "Angel One profile/session data unavailable"
        )

    jwt_token = session_data.get("jwtToken")
    feed_token = session_data.get("feedToken")
    refresh_token = session_data.get("refreshToken")

    if not jwt_token or not feed_token:
        raise RuntimeError(
            "Angel One JWT or Feed Token unavailable"
        )

    # Keep tokens in memory only.
    smart_api.jwt_token = jwt_token
    smart_api.feed_token = feed_token

    if refresh_token:
        smart_api.refresh_token = refresh_token

    smart_api.client_code = client_code
    smart_api.api_key = api_key

    return smart_api
