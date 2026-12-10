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


def protected_mode(config: dict) -> bool:
    value = config.get("protected_mode", True)
    if type(value) is not bool:
        raise ValueError("protected_mode must be true or false.")
    return value


def control_ports(config: dict) -> set[int]:
    names = ("mcp_port", "identity_port", "monitor_port", "tunnel_metrics_port")
    return {17658, 17660, 17661, 17662} | {config_port(config, name) for name in names if name in config}


_GEMINI_PROCESS = re.compile(r"(?<![\w.-])gemini(?:\.exe)?(?![\w.-])")
_PROCESS_ACTION = re.compile(
    r"--remote-debugging(?:-port|-pipe|-address)\b|\b(?:taskkill|tskill|stop-process|kill|spps|"
    r"terminate(?:process)?|inject\w*|writeprocessmemory|createremotethread|debugactiveprocess|frida)\b"
    r"|\.kill\s*\(|\bcall\s+terminate|结束|终止|注入"
)
_ACCOUNT_STATE = re.compile(
    r"cookie|login[\s_-]*(?:data|state)|storage[\s_.-]*state|session(?:id|storage|[_-]?token)?\b|"
    r"localstorage|authorization|access[_-]?token|refresh[_-]?token|登录态|登录状态|(?:^|\s)-[bc]\s"
)


_ENCODED_SHELL = re.compile(
    r"(?:^|[\s;|&])-(?:ec|enc|enco|encod|encode|encoded|encodedc|encodedco|encodedcom|encodedcomm|encodedcomma|encodedcomman|encodedcommand)\s+[a-z0-9+/=]{12,}"
    r"|\b(?:powershell|pwsh)(?:\.exe)?\b[^\n;|&]*?\s-e\s+[a-z0-9+/=]{16,}"
)
_PRIVATE_PARTS = (re.compile(r"geminilocalmcp"), re.compile(r"(?<![\w.-])\.private(?![\w.-])"))


def check_protected_command(command: str) -> None:
    """Best-effort lexical guardrail against explicit operations on protected runtime paths or clients.

    Note: Command regex checks prevent accidental access and obvious obfuscation; they are
    a defense-in-depth guardrail, not an OS-level kernel/AppContainer sandbox.
    """
    from fastmcp.exceptions import ToolError

    normalized = command.casefold().replace("/", "\\")
    if _ENCODED_SHELL.search(normalized):
        raise ToolError("Encoded PowerShell commands are blocked in protected mode.")
    if re.search(r"(?<![\w.-])geminilocalmcp\\+(?:\.\\+)*\.private(?![\w.-])", normalized) or (
        _PRIVATE_PARTS[0].search(normalized) and _PRIVATE_PARTS[1].search(normalized)
    ):
        raise ToolError("Access to the private GeminiLocalMcp runtime directory is blocked.")
    if _GEMINI_PROCESS.search(normalized) and _PROCESS_ACTION.search(normalized):
        raise ToolError("Debugging, injecting into or terminating the protected Gemini process is blocked.")
    if re.search(r"(?<![\w-])gemini\.google\.com\.?(?![\w.-])", normalized) and _ACCOUNT_STATE.search(normalized):
        raise ToolError("Access to protected Gemini account state is blocked.")


def public_origin(value: str | None) -> str:
    origin = value.strip() if isinstance(value, str) else ""
    if not origin or origin == EXAMPLE_PUBLIC_URL:
        raise ValueError(f"Set your public HTTPS origin by running {INIT_CONFIG}.")
    if not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", origin):
        raise ValueError("Enter an HTTPS origin hostname without a path or port.")
    return origin
