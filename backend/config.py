
import os

from dotenv import load_dotenv

# Load environment variables from .env when available.
# On Render, environment variables can be configured
# directly in the service settings.
load_dotenv()


def get_env(name):
    value = os.getenv(name)
    if value is None:
        return ""
    return value.strip()


# Angel One SmartAPI credentials
ANGEL_API_KEY = get_env("ANGEL_API_KEY")
ANGEL_CLIENT_CODE = get_env("ANGEL_CLIENT_CODE")
ANGEL_PASSWORD = get_env("ANGEL_PASSWORD")
ANGEL_TOTP_SECRET = get_env("ANGEL_TOTP_SECRET")


def validate_angel_config():
    """Check whether all required Angel One credentials exist."""

    required = {
        "ANGEL_API_KEY": ANGEL_API_KEY,
        "ANGEL_CLIENT_CODE": ANGEL_CLIENT_CODE,
        "ANGEL_PASSWORD": ANGEL_PASSWORD,
        "ANGEL_TOTP_SECRET": ANGEL_TOTP_SECRET,
    }

    missing = [
        name
        for name, value in required.items()
        if not value
    ]

    if missing:
        return {
            "configured": False,
            "missing": missing,
        }

    return {
        "configured": True,
        "missing": [],
    }
