import json
import re
from pathlib import Path


BASE = Path(__file__).resolve().parent
EXAMPLE_PUBLIC_URL = "https://mcp.example.com"
INIT_CONFIG = r".\scripts\init-config.ps1 -PublicUrl https://mcp.yourdomain.com"


def load_config() -> dict:
    defaults = json.loads((BASE / "config.example.json").read_text(encoding="utf-8-sig"))
    try:
        overrides = json.loads((BASE / "config.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return defaults
    if not isinstance(overrides, dict):
        raise ValueError("config.json must contain a JSON object.")
    return {**defaults, **overrides}


def config_port(config: dict, name: str) -> int:
    port = config[name]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(f"{name} in config.json must be an integer between 1 and 65535.")
    return port


def public_origin(value: str | None) -> str:
    origin = value.strip() if isinstance(value, str) else ""
    if not origin or origin == EXAMPLE_PUBLIC_URL:
        raise ValueError(f"Set your public HTTPS origin by running {INIT_CONFIG}.")
    if not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", origin):
        raise ValueError("Enter an HTTPS origin hostname without a path or port.")
    return origin
