"""Read the Home Assistant API address and token from local private configuration."""
import os
from pathlib import Path

BASE_URL = os.environ.get("AGILE_HA_URL", "http://homeassistant:8123").rstrip("/")
TOKEN_PATH = Path(os.environ.get("HA_GO_MAX_TOKEN_FILE", "/config/ha_go_max_token"))


def get_access_token() -> str:
    token = os.environ.get("AGILE_HA_TOKEN", "").strip()
    if not token and TOKEN_PATH.is_file():
        token = TOKEN_PATH.read_text().strip()
    if not token:
        raise RuntimeError("Set AGILE_HA_TOKEN or create /config/ha_go_max_token with a Home Assistant long-lived access token")
    return token
