import hashlib
import ipaddress
import json
import re
import socket
import time
import winreg
import zlib
from html.parser import HTMLParser
from typing import Callable

import httpx2
from fastmcp.exceptions import ToolError

from drive_files import ScopedFiles


BODY_LIMIT = 512 * 1024
MAX_REDIRECTS = 5
_REDIRECTS = {301, 302, 303, 307, 308}
_BLOCKED_HEADERS = {
    "host", "connection", "proxy-connection", "accept-encoding", "content-length", "expect", "keep-alive",
    "te", "trailer", "transfer-encoding", "upgrade", "forwarded", "x-original-url", "x-rewrite-url",
}
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def _validate_public_url(url: str) -> tuple[httpx2.URL, tuple[str, ...]]:
    if not url or "\\" in url or any(ord(character) < 32 or ord(character) == 127 for character in url):
        raise ToolError("Use a valid public HTTP or HTTPS URL.")
    try:
        parsed = httpx2.URL(url)
    except (ValueError, httpx2.InvalidURL):
        raise ToolError("Use a valid public HTTP or HTTPS URL.") from None
    host = parsed.raw_host.decode("ascii").casefold().rstrip(".")
    if parsed.scheme not in ("http", "https") or not host or parsed.userinfo or "%" in host:
        raise ToolError("Use a public HTTP or HTTPS URL without embedded credentials.")
    if host in {"localhost", "local", "internal"} or host.endswith((".localhost", ".local", ".internal")):
        raise ToolError("Only public Internet destinations are allowed.")
    try:
        addresses = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
    except (OSError, ValueError, OverflowError):
        raise ToolError("The public hostname could not be resolved.") from None
    public = {}
    for _, _, _, _, sockaddr in addresses:
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            raise ToolError("The hostname returned an invalid address.") from None
        if isinstance(address, ipaddress.IPv6Address):
            if address.scope_id or address.sixtofour or address.teredo or any(address in prefix for prefix in _NAT64):
                raise ToolError("Only public Internet destinations are allowed.")
            checked = address.ipv4_mapped or address
        else:
            checked = address
        if (
            not checked.is_global or checked.is_private or checked.is_loopback or checked.is_link_local
            or checked.is_multicast or checked.is_reserved or checked.is_unspecified
        ):
            raise ToolError("Only public Internet destinations are allowed.")
        public[str(address)] = None
    if not public:
        raise ToolError("The hostname has no public addresses.")
    return parsed, tuple(public)


def _windows_proxy(scheme: str) -> str | None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            if not winreg.QueryValueEx(key, "ProxyEnable")[0]:
                return None
            setting = str(winreg.QueryValueEx(key, "ProxyServer")[0]).strip()
    except OSError:
        return None
    if "=" in setting:
        proxies = dict(part.strip().partition("=")[::2] for part in setting.split(";") if "=" in part)
        setting = next((value.strip() for name, value in proxies.items() if name.strip().casefold() == scheme), "")
    if not setting:
        return None
    return setting if "://" in setting else "http://" + setting


class _ReadableHTML(HTMLParser):
    _BLOCKS = {"p", "div", "li", "br", "tr", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._hidden: list[str] = []
        self._head = False
        self._title = False
        self.title: list[str] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"script", "style", "template", "noscript"}:
            self._hidden.append(tag)
        elif not self._hidden:
            if tag == "head":
                self._head = True
            elif tag == "title":
                self._title = True
            elif tag in self._BLOCKS and not self._head:
                self.text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag == self._hidden[-1]:
                self._hidden.pop()
        elif tag == "head":
            self._head = False
        elif tag == "title":
            self._title = False
        elif tag in self._BLOCKS and not self._head:
            self.text.append("\n")

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        if self._title:
            self.title.append(data)
        elif not self._head:
            self.text.append(re.sub(r"\s+", " ", data))

    def result(self) -> tuple[str, str]:
        title = " ".join("".join(self.title).split())
        text = "\n".join(line for raw in "".join(self.text).splitlines() if (line := " ".join(raw.split())))
        return title, text


def _response_body(response: httpx2.Response, deadline: float) -> tuple[bytes, bool]:
    received = bytearray()
    truncated = False
    for chunk in response.iter_raw():
        if time.monotonic() >= deadline:
            raise ToolError("The HTTP fetch timed out.")
        allowed = BODY_LIMIT - len(received)
        received.extend(chunk[:allowed])
        if len(chunk) > allowed:
            truncated = True
            break
    encoding = response.headers.get("Content-Encoding", "").strip().casefold()
    if encoding and encoding != "identity":
        if encoding not in {"gzip", "deflate"}:
            raise ToolError("The server returned an unsupported HTTP content encoding.")
        try:
            decoder = zlib.decompressobj(31 if encoding == "gzip" else zlib.MAX_WBITS)
            decoded = decoder.decompress(received, BODY_LIMIT + 1)
        except zlib.error:
            raise ToolError("The server returned invalid compressed HTTP content.") from None
        return decoded[:BODY_LIMIT], truncated or len(decoded) > BODY_LIMIT or not decoder.eof
    return bytes(received), truncated


def _public_request(
    url: str, method: str, headers: dict[str, str] | None, timeout_seconds: int,
    receive: Callable[[httpx2.Response, httpx2.URL, float], dict],
) -> dict:
    deadline = time.monotonic() + timeout_seconds
    custom_headers = {}
    for key, value in (headers or {}).items():
        lower = key.casefold()
        if (lower in _BLOCKED_HEADERS or lower.startswith(("proxy-", "x-forwarded-"))
                or not re.fullmatch(r"[!#$%&'*+.^_|~0-9A-Za-z-]+", key)
                or any(ord(character) < 32 or ord(character) >= 127 for character in value)):
            raise ToolError("A request header is restricted or invalid.")
        custom_headers[lower] = value

    previous_origin = None
    for hop in range(MAX_REDIRECTS + 1):
        current, addresses = _validate_public_url(url)
        origin = (current.scheme, current.raw_host, current.port)
        if previous_origin is not None and previous_origin != origin:
            custom_headers.clear()
        previous_origin = origin
        request_headers = {**custom_headers, "Host": current.netloc.decode("ascii"), "Accept-Encoding": "identity"}
        proxy = _windows_proxy(current.scheme)
        redirect = None
        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ToolError("The HTTP request timed out.")
            # Connect to a vetted numeric address, including through a proxy. TLS still verifies the original hostname.
            pinned = current.copy_with(host=address, fragment=None)
            response_started = False
            try:
                with httpx2.Client(proxy=proxy, trust_env=False, follow_redirects=False, timeout=remaining) as client:
                    with client.stream(
                        method, pinned, headers=request_headers,
                        extensions={"sni_hostname": current.raw_host.decode("ascii").rstrip(".")},
                    ) as response:
                        response_started = True
                        location = response.headers.get("location")
                        if location and response.status_code in _REDIRECTS:
                            if hop == MAX_REDIRECTS:
                                raise ToolError("The public URL exceeded 5 redirects.")
                            if "\\" in location or any(ord(char) < 32 for char in location):
                                raise ToolError("The server returned an invalid redirect URL.")
                            redirect = str(current.join(location))
                            break

                        return receive(response, current, deadline)
            except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as exc:
                if not response_started and isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.ProxyError)):
                    continue
                raise ToolError(f"The public HTTP request failed: {type(exc).__name__}.") from None
        if redirect is None:
            raise ToolError("Could not connect to a validated public address.")
        url = redirect
    raise ToolError("The public URL exceeded 5 redirects.")


def http_fetch(url: str, method: str, headers: dict[str, str] | None, extract_text: bool, max_chars: int, timeout_seconds: int) -> dict:
    if not 1 <= timeout_seconds <= 120 or max_chars < 1:
        raise ToolError("Use a positive max_chars and timeout_seconds between 1 and 120.")

    def receive(response: httpx2.Response, current: httpx2.URL, deadline: float) -> dict:
        content_type = response.headers.get("content-type", "")
        body, truncated = _response_body(response, deadline) if method == "GET" else (b"", False)
        try:
            content = body.decode(response.encoding or "utf-8", errors="replace")
        except LookupError:
            content = body.decode("utf-8", errors="replace")
        title = ""
        if extract_text and "html" in content_type.casefold():
            parser = _ReadableHTML()
            parser.feed(content)
            parser.close()
            title, content = parser.result()
        elif "json" in content_type.casefold() and not truncated:
            try:
                content = json.dumps(json.loads(content), ensure_ascii=False, indent=2)
            except (ValueError, RecursionError):
                pass
        return {
            "status_code": response.status_code, "final_url": str(current), "content_type": content_type,
            "title": title[:512], "content": content[:max_chars],
            "truncated": truncated or len(content) > max_chars,
        }

    return _public_request(url, method, headers, timeout_seconds, receive)


def http_download(
    files: ScopedFiles, url: str, destination_path: str, overwrite: bool = False, max_mb: int = 50,
    timeout_seconds: int = 60, headers: dict[str, str] | None = None,
) -> dict:
    if not 1 <= max_mb <= 200 or not 1 <= timeout_seconds <= 120:
        raise ToolError("Use max_mb between 1 and 200 and timeout_seconds between 1 and 120.")
    limit = max_mb * 1024 * 1024

    checkpoint = {}
    with files.staged_file(destination_path, overwrite=overwrite, checkpoint=checkpoint) as (destination, output):
        def receive(response: httpx2.Response, current: httpx2.URL, deadline: float) -> dict:
            if not response.is_success:
                raise ToolError(f"The server returned HTTP {response.status_code}; the file was not downloaded.")
            if response.headers.get("content-encoding", "identity").strip().casefold() not in ("", "identity"):
                raise ToolError("The server ignored the requested identity HTTP content encoding.")
            length = response.headers.get("content-length")
            if length and length.isascii() and length.isdecimal() and int(length) > limit:
                raise ToolError(f"The download exceeds the {max_mb} MiB limit.")

            digest = hashlib.sha256()
            written = 0
            for chunk in response.iter_raw(chunk_size=64 * 1024):
                if time.monotonic() >= deadline:
                    raise ToolError("The HTTP download timed out.")
                written += len(chunk)
                if written > limit:
                    raise ToolError(f"The download exceeds the {max_mb} MiB limit.")
                output.write(chunk)
                digest.update(chunk)
            if time.monotonic() >= deadline:
                raise ToolError("The HTTP download timed out.")
            return {
                "path": files.display_path(destination), "bytes_written": written, "sha256": digest.hexdigest(),
                "content_type": response.headers.get("content-type", ""), "final_url": str(current),
            }

        result = _public_request(url, "GET", headers, timeout_seconds, receive)
    return {**result, "checkpoint": checkpoint}
