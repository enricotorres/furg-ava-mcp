"""OAuth de um único dono para rodar o servidor como conector remoto (claude.ai).

Sem banco de dados: códigos e tokens são assinados com HMAC (AUTH_SECRET), então
reinícios do contêiner (scale-to-zero) não derrubam a conexão. Quem libera o acesso
é a senha de dono (OWNER_PASSWORD), digitada numa página de login deste servidor.

Variáveis de ambiente:
  PUBLIC_URL         URL pública do serviço, ex. https://furg-ava-mcp-xxxx.run.app
  AUTH_SECRET        chave aleatória para assinar tokens (openssl rand -hex 32)
  OWNER_PASSWORD     senha de dono, longa e aleatória (openssl rand -base64 24)
  ALLOWED_REDIRECTS  opcional, URIs de callback extras separadas por espaço
Trocar AUTH_SECRET derruba todos os tokens já emitidos (botão de pânico).
"""
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import time

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams,
                                      RefreshToken, RegistrationError, TokenError,
                                      construct_redirect_uri)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

SCOPE = "ava"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
LOGIN_TTL = 600


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class OwnerOnlyProvider:
    def __init__(self, public_url: str, secret: str, password: str, extra_redirects: list[str]):
        if len(secret) < 32 or len(password) < 16:
            raise SystemExit("AUTH_SECRET (>=32) e OWNER_PASSWORD (>=16 caracteres) são obrigatórios.")
        self.public_url = public_url.rstrip("/")
        self._key = hashlib.sha256(secret.encode()).digest()
        self._pw = hashlib.sha256(password.encode()).digest()
        self.redirects = [CLAUDE_CALLBACK, *extra_redirects]
        self._used: dict[str, float] = {}

    def _sign(self, kind: str, ttl: int, **data) -> str:
        data.update(k=kind, exp=int(time.time()) + ttl, jti=secrets.token_urlsafe(12))
        body = _b64(json.dumps(data, separators=(",", ":")).encode())
        mac = _b64(hmac.new(self._key, f"{kind}.{body}".encode(), hashlib.sha256).digest())
        return f"{body}.{mac}"

    def _open(self, kind: str, tok: str) -> dict | None:
        try:
            body, mac = tok.split(".")
            good = _b64(hmac.new(self._key, f"{kind}.{body}".encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(mac, good):
                return None
            d = json.loads(_unb64(body))
        except Exception:
            return None
        if d.get("k") != kind or d.get("exp", 0) < time.time():
            return None
        return d

    def _burn(self, d: dict) -> bool:
        """Marca um código/refresh como usado; False se já tinha sido usado."""
        now = time.time()
        for j, exp in list(self._used.items()):
            if exp < now:
                del self._used[j]
        if d["jti"] in self._used:
            return False
        self._used[d["jti"]] = d["exp"]
        return True

    def _client(self, client_id: str) -> OAuthClientInformationFull:
        return OAuthClientInformationFull(
            client_id=client_id, redirect_uris=self.redirects, token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"], response_types=["code"], scope=SCOPE)

    async def get_client(self, client_id: str):
        return self._client(client_id) if client_id and len(client_id) <= 200 else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = [str(u) for u in client_info.redirect_uris or [] if str(u) not in self.redirects]
        if bad:
            raise RegistrationError("invalid_redirect_uri", f"Callback não permitido: {bad[0]}")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        req = self._sign("login", LOGIN_TTL, cid=client.client_id, ru=str(params.redirect_uri),
                         rux=params.redirect_uri_provided_explicitly, cc=params.code_challenge,
                         st=params.state, sc=params.scopes or [SCOPE], rs=params.resource)
        return f"{self.public_url}/login?req={req}"

    def _page(self, req: str, ru: str, msg: str = "", status: int = 200) -> HTMLResponse:
        host = html.escape(ru.split("/")[2] if "://" in ru else ru)
        return HTMLResponse(f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>AVA FURG MCP</title>
<body style="font-family:system-ui;max-width:420px;margin:15vh auto;padding:0 16px">
<h2>Liberar acesso ao seu AVA</h2>
<p>Depois do login você volta para <b>{host}</b>, que poderá ler suas disciplinas, notas e avisos.</p>
<p style="color:#b00">{html.escape(msg)}</p>
<form method=post action="/login"><input type=hidden name=req value="{html.escape(req)}">
<input type=password name=password autofocus required placeholder="Senha de dono"
 style="width:100%;padding:10px;font-size:16px"><p><button style="padding:10px 20px">Liberar</button></p>
</form></body>""", status_code=status, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    async def login(self, request: Request) -> Response:
        if request.method == "GET":
            d = self._open("login", request.query_params.get("req", ""))
            if not d:
                return HTMLResponse("Link de login inválido ou expirado. Tente conectar de novo.", 400)
            return self._page(request.query_params["req"], d["ru"])
        form = await request.form()
        req = str(form.get("req", ""))
        d = self._open("login", req)
        if not d:
            return HTMLResponse("Link de login inválido ou expirado. Tente conectar de novo.", 400)
        given = hashlib.sha256(str(form.get("password", "")).encode()).digest()
        if not hmac.compare_digest(given, self._pw):
            return self._page(req, d["ru"], "Senha incorreta.", 401)
        code = self._sign("code", CODE_TTL, cid=d["cid"], ru=d["ru"], rux=d["rux"], cc=d["cc"],
                          sc=d["sc"], rs=d["rs"])
        return RedirectResponse(construct_redirect_uri(d["ru"], code=code, state=d["st"]), 302)

    async def load_authorization_code(self, client, authorization_code: str):
        d = self._open("code", authorization_code)
        if not d or d["cid"] != client.client_id:
            return None
        return AuthorizationCode(code=authorization_code, scopes=d["sc"], expires_at=d["exp"],
                                 client_id=d["cid"], code_challenge=d["cc"], redirect_uri=d["ru"],
                                 redirect_uri_provided_explicitly=d["rux"], resource=d["rs"])

    def _tokens(self, cid: str, scopes: list[str], resource: str | None) -> OAuthToken:
        return OAuthToken(
            access_token=self._sign("access", ACCESS_TTL, cid=cid, sc=scopes, rs=resource),
            token_type="Bearer", expires_in=ACCESS_TTL, scope=" ".join(scopes),
            refresh_token=self._sign("refresh", REFRESH_TTL, cid=cid, sc=scopes, rs=resource))

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        d = self._open("code", authorization_code.code)
        if not d or not self._burn(d):
            raise TokenError("invalid_grant", "Código já usado ou expirado.")
        return self._tokens(d["cid"], d["sc"], d["rs"])

    async def load_refresh_token(self, client, refresh_token: str):
        d = self._open("refresh", refresh_token)
        if not d or d["cid"] != client.client_id or d["jti"] in self._used:
            return None
        return RefreshToken(token=refresh_token, client_id=d["cid"], scopes=d["sc"],
                            expires_at=d["exp"], resource=d["rs"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        d = self._open("refresh", refresh_token.token)
        if not d or not self._burn(d):
            raise TokenError("invalid_grant", "Refresh token já usado ou expirado.")
        return self._tokens(d["cid"], scopes or d["sc"], d["rs"])

    async def load_access_token(self, token: str):
        d = self._open("access", token)
        if not d:
            return None
        return AccessToken(token=token, client_id=d["cid"], scopes=d["sc"], expires_at=d["exp"], resource=d["rs"])

    async def revoke_token(self, token) -> None:
        pass


def from_env() -> tuple[OwnerOnlyProvider, AuthSettings]:
    url = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if not url.startswith("https://") and not url.startswith("http://localhost"):
        raise SystemExit("Defina PUBLIC_URL com a URL https do serviço.")
    prov = OwnerOnlyProvider(url, os.environ.get("AUTH_SECRET", ""), os.environ.get("OWNER_PASSWORD", ""),
                             os.environ.get("ALLOWED_REDIRECTS", "").split())
    settings = AuthSettings(
        issuer_url=url, resource_server_url=f"{url}/mcp", validate_token_resource=False,
        required_scopes=[SCOPE],
        client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                              default_scopes=[SCOPE]))
    return prov, settings
