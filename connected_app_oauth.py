import base64
import binascii
import html
import json
import logging
from urllib.parse import parse_qs, unquote, urlsplit

from fastmcp.server.auth.auth import TokenHandler
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.revocation import RevocationProvider
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull
from starlette.datastructures import FormData
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.routing import Route


CONFIDENTIAL_METHODS = ("client_secret_basic", "client_secret_post")
TOKEN_ERRORS = {"invalid_client", "invalid_grant", "invalid_request", "invalid_scope", "unsupported_grant_type", "server_error"}
TOKEN_LOG = logging.getLogger("uvicorn.error")
GOOGLE_RELAY_HOSTS = {
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
}
OAUTH_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
}


class RegisteredClientLookup:
    def __init__(self, client: OAuthClientInformationFull):
        self.client = client

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.client if self.client.client_id == client_id else None


class BasicHeaderClientAuthenticator(ClientAuthenticator):
    def __init__(self, provider, gemini_client_id: str | None = None):
        super().__init__(provider)
        self.gemini_client_id = gemini_client_id

    async def authenticate_request(self, request: Request) -> OAuthClientInformationFull:
        form = await request.form()
        authorization = request.headers.get("Authorization", "")
        scheme, _, payload = authorization.partition(" ")
        if (
            self.gemini_client_id
            and form.get("client_id") == self.gemini_client_id
            and not authorization
            and isinstance(form.get("client_secret"), str)
        ):
            client = await self.provider.get_client(self.gemini_client_id)
            if client and client.token_endpoint_auth_method == "client_secret_basic" and client.client_secret:
                # Google Account Linking can send the confidential client's credentials in the form.
                # The SDK compares the same registered secret and validates its expiry.
                form_client = client.model_copy(update={"token_endpoint_auth_method": "client_secret_post"})
                return await ClientAuthenticator(RegisteredClientLookup(form_client)).authenticate_request(request)

        if scheme.lower() == "basic" and not form.get("client_id"):
            try:
                basic = base64.b64decode(payload, validate=True).decode("utf-8")
                identifier, delimiter, _ = basic.partition(":")
            except (binascii.Error, UnicodeDecodeError):
                return await super().authenticate_request(request)

            if delimiter and identifier:
                client_id = unquote(identifier)
                client = await self.provider.get_client(client_id)
                if client and client.token_endpoint_auth_method == "client_secret_basic":
                    # The SDK still validates the Basic secret and all grant parameters.
                    request._form = FormData([*form.multi_items(), ("client_id", client_id)])
        return await super().authenticate_request(request)


class RevocationClientAuthenticator(BasicHeaderClientAuthenticator):
    async def authenticate_request(self, request: Request) -> OAuthClientInformationFull:
        client = await super().authenticate_request(request)
        form = await request.form()
        if "client_secret" not in form:
            # The SDK's RevocationRequest requires this key even for public and Basic clients.
            request._form = FormData([*form.multi_items(), ("client_secret", "")])
        return client


class ConnectedAppOAuthProxy(OAuthProxy):
    def __init__(self, *, gemini_client_id: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self.gemini_client_id = gemini_client_id

    async def _handle_consent(self, request: Request):
        response = await super()._handle_consent(request)
        if response.status_code == 400 and b"Invalid or expired transaction" in response.body:
            return HTMLResponse(
                '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<title>授权窗口已结束</title><h1>授权窗口已结束</h1>'
                '<p>请关闭这个窗口，回到 Gemini 查看关联结果。若需要重试，请从 Gemini 重新发起关联。</p></html>',
                status_code=400,
                headers=OAUTH_PAGE_HEADERS,
            )
        return response

    async def _handle_idp_callback(self, request: Request):
        response = await super()._handle_idp_callback(request)
        is_navigation = request.headers.get("Sec-Fetch-Mode") == "navigate" or "text/html" in request.headers.get("Accept", "")
        location = response.headers.get("Location")
        if response.status_code != 302 or not is_navigation or not location:
            return response

        target = urlsplit(location)
        parameters = parse_qs(target.query)
        if (
            target.scheme != "https"
            or target.netloc not in GOOGLE_RELAY_HOSTS
            or not target.path.startswith(("/r/", "/a/"))
            or target.fragment
            or not parameters.get("code")
            or not parameters.get("state")
        ):
            return response

        # Start a new browser navigation to the already validated Google OAuth callback.
        escaped = html.escape(location, quote=True)
        handoff = HTMLResponse(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<title>返回 Gemini</title>'
            f'<meta http-equiv="refresh" content="0;url={escaped}"></head>'
            '<body><h1>返回 Gemini</h1><p>本机授权已完成，正在返回 Gemini。</p>'
            f'<p><a id="return-to-gemini" href="{escaped}" rel="noreferrer">返回 Gemini</a></p></body></html>',
            headers=OAUTH_PAGE_HEADERS,
        )
        handoff.raw_headers.extend((key, value) for key, value in response.raw_headers if key.lower() == b"set-cookie")
        TOKEN_LOG.info("Gemini OAuth browser handoff prepared")
        return handoff

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        confidential = {
            "token_endpoint_auth_method": client_info.token_endpoint_auth_method,
            "client_secret": client_info.client_secret,
            "client_secret_expires_at": client_info.client_secret_expires_at,
        }
        await super().register_client(client_info)
        if confidential["token_endpoint_auth_method"] not in CONFIDENTIAL_METHODS or not confidential["client_secret"]:
            return

        # The registration handler created the secret. Keep it in the same encrypted
        # store as the redirect rules that OAuthProxy just validated for this client.
        registered = await self._client_store.get(key=client_info.client_id)
        await self._client_store.put(
            key=client_info.client_id,
            value=registered.model_copy(update=confidential),
            ttl=self._client_registration_ttl_seconds,
        )
        for name, value in confidential.items():
            setattr(client_info, name, value)

    def get_routes(self, mcp_path: str | None = None):
        existing = super().get_routes(mcp_path)
        metadata = build_metadata(
            self.base_url, self.service_documentation_url,
            self.client_registration_options or ClientRegistrationOptions(),
            self.revocation_options or RevocationOptions(),
        )
        metadata.issuer = self.issuer_url
        metadata.authorization_response_iss_parameter_supported = True
        metadata.token_endpoint_auth_methods_supported = [*CONFIDENTIAL_METHODS, "none"]

        token = TokenHandler(self, BasicHeaderClientAuthenticator(self, self.gemini_client_id))
        revocation = RevocationProvider(self)
        revoke = RevocationHandler(revocation, RevocationClientAuthenticator(revocation, self.gemini_client_id))

        async def exchange_token(request: Request):
            response = await token.handle(request)
            form = await request.form()
            if self.gemini_client_id and form.get("client_id") == self.gemini_client_id:
                header_method = request.headers.get("Authorization", "").partition(" ")[0].lower()
                method = "basic" if header_method == "basic" else "post" if "client_secret" in form else "none"
                result = "ok"
                if response.status_code >= 400:
                    error = json.loads(response.body).get("error")
                    result = error if error in TOKEN_ERRORS else "other_error"
                TOKEN_LOG.info("Gemini OAuth token request: method=%s status=%s result=%s", method, response.status_code, result)
            return response

        handlers = {"/token": exchange_token, "/revoke": revoke.handle}

        routes = []
        for route in existing:
            if route.path == "/.well-known/oauth-authorization-server":
                routes.append(Route(route.path, cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]), methods=["GET", "OPTIONS"]))
            elif route.path in handlers:
                routes.append(Route(
                    route.path,
                    cors_middleware(handlers[route.path], ["POST", "OPTIONS"]),
                    methods=["POST", "OPTIONS"],
                    middleware=[Middleware(RequestBodyLimitMiddleware, max_body_size=DEFAULT_MAX_REQUEST_BODY_SIZE)],
                ))
            else:
                routes.append(route)
        return routes
