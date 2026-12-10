"""Destination policy for the isolated Chromium profile, including its child targets."""

import ipaddress
import select
import socket
import socketserver
import threading
from contextlib import suppress
from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError

from power_http import _validate_public_url
from settings import control_ports, protected_mode


_ACCOUNT_HOSTS = frozenset({
    "gemini.google.com", "accounts.google.com", "myaccount.google.com", "aistudio.google.com",
    "claude.ai", "console.anthropic.com", "auth.openai.com", "chatgpt.com",
})
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class ProtectedDestination(ToolError):
    pass


def _origin(url: str) -> tuple[str, str, int]:
    try:
        if not isinstance(url, str) or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or "%" in parsed.hostname:
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if not host or not 1 <= port <= 65535:
            raise ValueError
        return parsed.scheme, host, port
    except (ValueError, UnicodeError):
        raise ToolError("Use a valid HTTP or HTTPS URL without embedded credentials.") from None


class BrowserPolicy:
    def __init__(self, config: dict):
        self.enabled = protected_mode(config)
        self.ports = control_ports(config)
        self.runtime_ports: set[int] = set()
        self.hosts = _ACCOUNT_HOSTS
        public_host = urlsplit(config.get("public_url", "")).hostname
        if public_host and public_host != "mcp.example.com":
            self.hosts = self.hosts | {public_host.casefold().rstrip(".")}
        allowed = config.get("browser_allowed_origins", [])
        if not isinstance(allowed, list):
            raise ValueError("browser_allowed_origins must be a list of HTTP(S) origins.")
        self.origins = set()
        for value in allowed:
            try:
                origin = _origin(value)
                parsed = urlsplit(value)
                if parsed.path not in ("", "/") or parsed.query or parsed.fragment or "*" in origin[1]:
                    raise ValueError
            except (ToolError, ValueError):
                raise ValueError("Each browser_allowed_origins entry must be an exact HTTP(S) origin.") from None
            self.origins.add(origin)

    def _check_destination(self, host: str, port: int) -> None:
        if any(host == item or host.endswith("." + item) for item in self.hosts):
            raise ProtectedDestination("This account site is protected from browser automation.")
        try:
            address = ipaddress.ip_address(host)
            local = (getattr(address, "ipv4_mapped", None) or address).is_loopback
        except ValueError:
            local = host == "localhost" or host.endswith(".localhost")
        if local and (port in self.ports or port in self.runtime_ports):
            raise ProtectedDestination("This local management port is protected from browser automation.")

    def addresses(self, host: str, port: int, *, approved: bool) -> tuple[str, ...]:
        """Resolve once and connect only to these checked numeric addresses."""
        self._check_destination(host, port)
        if host in _LOOPBACK:
            return ("::1", "127.0.0.1") if host == "localhost" else (host,)
        if not approved:
            authority = f"[{host}]" if ":" in host else host
            return _validate_public_url(f"http://{authority}:{port}/")[1]
        try:
            addresses = tuple(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        except OSError:
            raise ToolError("The approved development host could not be resolved.") from None
        for value in addresses:
            addr = ipaddress.ip_address(value)
            addr = getattr(addr, "ipv4_mapped", None) or addr
            if not addr.is_global and (port in self.ports or port in self.runtime_ports):
                raise ProtectedDestination("This local management port is protected from browser automation.")
        return addresses

    def validate(self, url: str, *, resolve: bool = True) -> str:
        scheme, host, port = _origin(url)
        approved = (scheme, host, port) in self.origins
        if self.enabled:
            self._check_destination(host, port)
        if host in _LOOPBACK:
            if scheme == "https" and not approved:
                raise ToolError("Local development URLs must use HTTP or an approved HTTPS origin.")
        elif resolve:
            if approved and self.enabled:
                self.addresses(host, port, approved=True)
            elif not approved:
                _validate_public_url(url)
        return url


class _Connection(socketserver.StreamRequestHandler):
    # Chromium sends SOCKS5 CONNECT with remote DNS for HTTP, TLS and WebSockets.
    # Forward the byte stream without decoding application data.
    rbufsize = 0
    timeout = 10

    def _read(self, count: int) -> bytes:
        value = bytearray()
        while len(value) < count:
            chunk = self.request.recv(count - len(value))
            if not chunk:
                raise EOFError
            value.extend(chunk)
        return bytes(value)

    def handle(self):
        try:
            version, count = self._read(2)
            if version != 5 or 0 not in self._read(count):
                return
            self.request.sendall(b"\x05\x00")
            version, command, reserved, family = self._read(4)
            if (version, command, reserved) != (5, 1, 0):
                return
            if family == 3:
                host = self._read(self._read(1)[0]).decode("ascii").casefold().rstrip(".")
            elif family in (1, 4):
                host = str(ipaddress.ip_address(self._read(4 if family == 1 else 16)))
            else:
                return
            port = int.from_bytes(self._read(2), "big")
            policy = self.server.policy
            approved = any(h == host and p == port for _, h, p in policy.origins)
            addresses = policy.addresses(host, port, approved=approved)
            for address in addresses:
                try:
                    upstream = socket.create_connection((address, port), timeout=8)
                    break
                except OSError:
                    continue
            else:
                raise OSError("No reachable address.")
            with upstream:
                self.request.sendall(b"\x05\x00\x00\x01" + bytes(6))
                address_ip = ipaddress.ip_address(address)
                local = not (getattr(address_ip, "ipv4_mapped", None) or address_ip).is_global
                first_payload = True
                while not self.server.stopping.is_set():
                    ready, _, _ = select.select([self.request, upstream], [], [], 1)
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        if first_payload and source is self.request:
                            # CONNECT carries no URL scheme. Check TLS versus plain
                            # HTTP before forwarding bytes to a private origin.
                            scheme = "https" if data[0] == 0x16 else "http"
                            if local and (scheme, host, port) not in policy.origins and not (host in _LOOPBACK and scheme == "http"):
                                raise ProtectedDestination("This development origin is not approved.")
                            first_payload = False
                        (upstream if source is self.request else self.request).sendall(data)
        except ProtectedDestination:
            self.server.blocked.set()
        except (OSError, EOFError, ValueError, ToolError):
            pass
        with suppress(OSError):
            self.request.sendall(b"\x05\x02\x00\x01" + bytes(6))


class BrowserTransport(socketserver.ThreadingTCPServer):
    """One loopback listener per isolated profile. Denials apply even to out-of-process iframes."""
    daemon_threads = True

    def __init__(self, policy: BrowserPolicy):
        self.policy = policy
        self.blocked = threading.Event()
        self.stopping = threading.Event()
        super().__init__(("127.0.0.1", 0), _Connection)
        self.port = self.server_address[1]
        policy.runtime_ports.add(self.port)
        self.worker = threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True)
        self.worker.start()

    def close(self):
        self.stopping.set()
        self.shutdown()
        self.server_close()
        self.worker.join()
        self.policy.runtime_ports.discard(self.port)
