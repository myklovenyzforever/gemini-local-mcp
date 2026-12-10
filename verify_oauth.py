import argparse
import base64
import hashlib
import html
import os
import re
import secrets
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx2

from settings import BASE, config_port, load_config, public_origin

CALLBACK = "https://oauth-redirect.googleusercontent.com/r/windows-mcp-verification"


class LoopbackTransport(httpx2.HTTPTransport):
    def __init__(self, *, origin, mcp_port, identity_port, **kwargs):
        super().__init__(**kwargs)
        self.host = urlsplit(origin).hostname
        self.mcp_port = mcp_port
        self.identity_port = identity_port

    def handle_request(self, request):
        if request.url.host != self.host:
            raise RuntimeError("The local verification only accepts the configured public hostname.")
        target_port = self.identity_port if request.url.path.startswith("/identity/") else self.mcp_port
        headers = request.headers.copy()
        headers["X-Forwarded-Proto"] = "https"
        headers["X-Forwarded-Host"] = request.url.host
        local_url = request.url.copy_with(scheme="http", host="127.0.0.1", port=target_port)
        local_request = httpx2.Request(
            request.method, local_url, headers=headers, stream=request.stream, extensions=request.extensions,
        )
        return super().handle_request(local_request)


class FormParser(HTMLParser):
    def __init__(self, form_id, markup):
        super().__init__()
        self.form_id = form_id
        self.data = {}
        self.action = None
        self.active = False
        self.feed(markup)
        if self.action is None:
            raise RuntimeError(f"Could not find the expected sign-in form ({form_id}).")

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form" and values.get("id") == self.form_id:
            self.action = values.get("action", "")
            self.active = True
        if self.active and tag == "input" and values.get("name"):
            self.data[values["name"]] = values.get("value", "")

    def handle_endtag(self, tag):
        if self.active and tag == "form":
            self.active = False


def submit(client, url, form_id, response, credentials, *, origin):
    form = FormParser(form_id, response.raise_for_status().text)
    action = urljoin(url, form.action)
    target = urlsplit(action)
    if f"{target.scheme}://{target.netloc}" != origin:
        raise RuntimeError("The form action left the configured MCP origin.")
    return client.post(action, data={**form.data, **credentials}, headers={"Origin": origin, "Referer": url})


def next_url(current_url, response):
    if response.status_code not in (302, 303, 307, 308) or "location" not in response.headers:
        raise RuntimeError(f"Expected an OAuth redirect at {urlsplit(current_url).path} (HTTP {response.status_code}).")
    return urljoin(current_url, response.headers["location"])


def resolve_test_directory(directory: Path | None) -> Path:
    if directory is not None:
        return directory.resolve(strict=True)

    from fastmcp.exceptions import ToolError
    from server import configured_scope, scoped_files

    scope = configured_scope()
    files = scoped_files(scope)
    try:
        pilot = files.resolve(str(BASE / "pilot"), allow_root=True)
        files.checked_directory(pilot)
    except (ToolError, OSError):
        return files.resolve(str(scope.default_root), allow_root=True)
    return pilot


def verify_refresh_and_revocation(client, metadata, auth_form, refresh_token, resource_url, resource, headers):
    token_url = metadata["token_endpoint"]
    revoke_url = metadata["revocation_endpoint"]

    def exchange(token):
        return client.post(token_url, **auth_form({"grant_type": "refresh_token", "refresh_token": token, **resource}))

    refreshed = exchange(refresh_token).raise_for_status().json()
    assert refreshed.get("access_token"), "Refresh did not return an access token."
    tools = client.post(resource_url, headers={**headers, "Authorization": f"Bearer {refreshed['access_token']}"},
                        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
                        ).raise_for_status().json()["result"]["tools"]
    assert any(tool["name"] == "read_text" for tool in tools), "Refreshed MCP tool discovery failed."

    current_token = refreshed.get("refresh_token") or refresh_token
    client.post(revoke_url, **auth_form({"token": current_token, "token_type_hint": "refresh_token"})).raise_for_status()
    rejected = exchange(current_token)
    assert rejected.status_code in (400, 401), f"Revoked refresh token returned HTTP {rejected.status_code}."


def verify(client, client_auth="none", *, origin, registered=None, callback=CALLBACK, include_resource=True,
           browser_handoff=False, test_directory=None):
    test_directory = resolve_test_directory(test_directory)
    resource_url = f"{origin}/mcp"
    metadata = client.get(f"{origin}/.well-known/oauth-authorization-server").raise_for_status().json()
    assert "S256" in metadata["code_challenge_methods_supported"]
    assert metadata.get("revocation_endpoint"), "OAuth discovery did not advertise a revocation endpoint."
    headers = {"Accept": "application/json, text/event-stream", "X-MCP-System-Verify": "1"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "oauth-verification", "version": "1"},
    }}
    unauthorized = client.post(resource_url, headers=headers, json=init)
    assert unauthorized.status_code == 401
    assert "resource_metadata=" in unauthorized.headers["WWW-Authenticate"]
    if registered is None:
        registered = client.post(metadata["registration_endpoint"], json={
            "client_name": "MCP OAuth verification", "redirect_uris": [callback],
            "token_endpoint_auth_method": client_auth, "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }).raise_for_status().json()
    assert registered["token_endpoint_auth_method"] == client_auth

    def auth_form(data, *, valid_secret=True):
        if client_auth == "client_secret_basic":
            secret = registered["client_secret"] if valid_secret else "incorrect"
            return {"data": data, "auth": (registered["client_id"], secret)}
        form = {"client_id": registered["client_id"], **data}
        if client_auth == "client_secret_post":
            form["client_secret"] = registered["client_secret"] if valid_secret else "incorrect"
        return {"data": form}

    code_verifier = secrets.token_urlsafe(48)
    code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    resource = {"resource": resource_url} if include_resource else {}
    authorize = client.build_request("GET", metadata["authorization_endpoint"], params={
        "client_id": registered["client_id"], "redirect_uri": callback, "response_type": "code",
        "code_challenge": code_challenge, "code_challenge_method": "S256",
        "state": state, "scope": "openid", **resource,
    })
    authorize_response = client.send(authorize)
    consent_url = next_url(str(authorize.url), authorize_response) if authorize_response.is_redirect else str(authorize.url)
    consent_page = client.get(consent_url) if authorize_response.is_redirect else authorize_response
    consent = submit(client, consent_url, "consentForm", consent_page, {"action": "approve"}, origin=origin)
    login_url = next_url(consent_url, consent)

    owner = dict(line.strip().split(": ", 1) for line in (BASE / ".private" / "owner-login.txt").read_text().splitlines())
    login = submit(client, login_url, "kc-form-login", client.get(login_url), {
        "username": owner["Username"], "password": owner["Password"],
    }, origin=origin)
    callback_url = next_url(login_url, login)
    assert callback_url.startswith(f"{origin}/auth/callback?")
    if browser_handoff:
        handoff = client.get(callback_url, headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"})
        assert handoff.status_code == 200 and handoff.headers["Cache-Control"] == "no-store"
        assert handoff.headers["Referrer-Policy"] == "no-referrer"
        link = re.search(r'id="return-to-gemini" href="([^"]+)"', handoff.text)
        refresh = re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', handoff.text)
        assert link and refresh and link[1] == refresh[1]
        redirect = html.unescape(link[1])
        expired = client.get(consent_url)
        assert expired.status_code == 400 and "授权窗口已结束" in expired.text
    else:
        redirect = next_url(callback_url, client.get(callback_url))
    assert redirect.startswith(f"{callback}?")
    params = parse_qs(urlsplit(redirect).query)
    assert params.get("state") == [state]
    assert params.get("iss") == [metadata["issuer"]]
    returned_code = params["code"][0]

    token_form = {
        "grant_type": "authorization_code",
        "code": returned_code, "code_verifier": code_verifier, "redirect_uri": callback,
        **resource,
    }
    if client_auth != "none":
        rejected = client.post(metadata["token_endpoint"], **auth_form(token_form, valid_secret=False))
        assert rejected.status_code == 401 and rejected.json()["error"] == "invalid_client"
    token_response = client.post(metadata["token_endpoint"], **auth_form(token_form)).raise_for_status().json()
    assert token_response.get("refresh_token")
    headers["Authorization"] = f"Bearer {token_response['access_token']}"
    result = client.post(resource_url, headers=headers, json=init).raise_for_status().json()["result"]
    headers["MCP-Protocol-Version"] = result["protocolVersion"]
    discovery = client.post(resource_url, headers=headers, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
    }).raise_for_status().json()["result"]["tools"]
    tool_names = {entry["name"] for entry in discovery}
    assert {"list_directory", "read_file_chunk", "write_file_chunk", "copy_path", "move_path", "recycle_path"} <= tool_names

    def tool(name, arguments):
        message = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        result = client.post(resource_url, headers=headers, json=message).raise_for_status().json()["result"]
        assert not result.get("isError"), f"Tool failed: {name}"
        return result["structuredContent"]

    name = f"oauth-check-{secrets.token_hex(6)}.py"
    local_file = test_directory / name
    tool_path = str(local_file)
    try:
        contents = 'print("oauth-ok")\n'
        tool("write_text", {"path": tool_path, "text": contents})
        assert local_file.read_text(encoding="utf-8") == contents
        assert tool("read_text", {"path": tool_path})["text"] == contents
        assert tool("run_local_task", {"task": "python_syntax", "path": tool_path})["stdout"] == "Syntax OK"
    finally:
        local_file.unlink(missing_ok=True)
    verify_refresh_and_revocation(client, metadata, auth_form, token_response["refresh_token"], resource_url, resource, headers)
    print(f"OAuth {client_auth}: PKCE, {len(tool_names)} tools, authenticated write/read/command, "
          "refreshed MCP access and revocation rejection passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--public-url", help="HTTPS origin (defaults to GEMINI_MCP_PUBLIC_URL or config.json)")
    parser.add_argument("--public", action="store_true", help="Verify over public HTTPS rather than loopback")
    parser.add_argument("--proxy", help="Explicit HTTP CONNECT proxy for the public verification")
    parser.add_argument("--client-auth", choices=("none", "client_secret_basic", "client_secret_post"), default="none")
    parser.add_argument("--mcp-port", type=int, help="Override the configured MCP port for loopback verification")
    parser.add_argument("--browser-handoff", action="store_true", help="Verify the browser OAuth handoff document")
    parser.add_argument("--test-directory", type=Path,
                        help="Local test directory (defaults to pilot when authorized, otherwise the configured default root)")
    args = parser.parse_args()
    if args.proxy and not args.public:
        parser.error("--proxy requires --public")
    try:
        config = load_config()
        url = args.public_url
        if url is None:
            url = os.environ.get("GEMINI_MCP_PUBLIC_URL", "").strip() or config.get("public_url")
        origin = public_origin(url)
        transport = None if args.public else LoopbackTransport(
            origin=origin,
            mcp_port=args.mcp_port if args.mcp_port is not None else config_port(config, "mcp_port"),
            identity_port=config_port(config, "identity_port"),
            trust_env=False,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    with httpx2.Client(transport=transport, proxy=args.proxy, trust_env=False, follow_redirects=False, timeout=20) as client:
        verify(client, args.client_auth, origin=origin, browser_handoff=args.browser_handoff,
               test_directory=args.test_directory)
