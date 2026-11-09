#!/usr/bin/env python3
"""
Flow OAuth contra el MCP de IOL invertironline + instrumentacion de tokens.

    python iol_oauth.py login     # DCR + PKCE: imprime el link, pegas la URL de vuelta
    python iol_oauth.py tools     # abre sesion MCP y lista las tools autorizadas
    python iol_oauth.py refresh   # fuerza un refresh y reporta si el token rota
    python iol_oauth.py status    # muestra el estado local sin tocar la red

El archivo de credenciales se escribe con permisos 600.

Callback: IOL rechaza el redirect_uri loopback (http://127.0.0.1) con 403 y acepta
uno HTTPS en dominio propio. Ese dominio no le habla al bot: el navegador termina
en REDIRECT_URI?code=...&state=..., el usuario copia esa URL y la pega (en la
terminal con `login`, o en Telegram con /code). El canje lo hace este modulo con el
code_verifier que tiene en memoria, asi que el codigo solo no sirve de nada.
"""

import asyncio
import base64
import fcntl
import hashlib
import json
import os
import secrets
import stat
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

# El SDK 2.x anota el cliente como httpx2.AsyncClient. El provider de OAuth es un
# flow de auth de esa misma libreria, asi que el AsyncClient tiene que salir de ahi.
try:
    import httpx2 as mcp_httpx
except ImportError:
    mcp_httpx = httpx
from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

SERVER_URL = "https://mcp.invertironline.com"
TOKEN_ENDPOINT = f"{SERVER_URL}/token"
AUTHORIZE_ENDPOINT = f"{SERVER_URL}/authorize"
REGISTER_ENDPOINT = f"{SERVER_URL}/register"
# RFC 8707. Es el "resource" que publica /.well-known/oauth-protected-resource y el
# que manda el SDK; el token queda atado a este servidor.
RESOURCE = SERVER_URL
# Tiene que coincidir caracter por caracter en DCR, /authorize y /token.
REDIRECT_URI = os.environ.get("IOL_REDIRECT_URI", "https://pgaseguros.com/iol/callback")
LOGIN_TTL_SEG = 600  # una autorizacion pendiente vence a los 10 min
STORE = Path(os.environ.get("IOL_TOKEN_FILE", "~/.config/iol-mcp/creds.json")).expanduser()


# --------------------------------------------------------------------------
# Persistencia
# --------------------------------------------------------------------------


def _read_store() -> dict:
    if not STORE.exists():
        return {}
    return json.loads(STORE.read_text())


def _write_store_path(path: Path, data: dict) -> None:
    """Escritura atomica generica: temporal + fsync + rename. Reutilizable para
    cualquier estado que no pueda quedar a medias."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 600
    os.replace(tmp, path)


def _write_store(data: dict) -> None:
    """Atomico. Con refresh tokens rotativos, una escritura a medias entre la
    rotacion y el fsync te deja sin el token nuevo y con el viejo ya invalidado:
    re-login manual."""
    _write_store_path(STORE, data)


@contextmanager
def _store_lock():
    """Un solo refresh a la vez. El token rotativo es de un solo uso: si dos
    handlers refrescan en paralelo, uno rota y el otro se queda con uno muerto."""
    STORE.parent.mkdir(parents=True, exist_ok=True)
    lock_path = STORE.with_suffix(".lock")
    with open(lock_path, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


# flock serializa entre procesos, pero dentro de un mismo proceso no sirve con
# asyncio: si una corrutina lo tiene tomado y queda suspendida en un await (el POST
# a /token), otra que llame flock bloquea el event loop entero y la primera nunca
# termina. Deadlock. Pasa desde que el loop de alertas corre adentro del bot.
# Este lock async va primero y garantiza que en el proceso haya un solo dueno del flock.
_store_alock = asyncio.Lock()


@asynccontextmanager
async def _store_lock_async():
    """Usar SIEMPRE este desde codigo async; _store_lock() solo desde codigo sync."""
    async with _store_alock:
        with _store_lock():
            yield


class FileTokenStorage(TokenStorage):
    """El client_id se reusa entre corridas: re-registrar en cada arranque
    deja clientes huerfanos del lado de IOL."""

    async def get_tokens(self) -> OAuthToken | None:
        raw = _read_store().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        async with _store_lock_async():
            data = _read_store()  # relectura dentro del lock: otro proceso pudo rotar
            data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
            data["obtained_at"] = time.time()
            _write_store(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = _read_store().get("client_info")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, info: OAuthClientInformationFull) -> None:
        data = _read_store()
        data["client_info"] = info.model_dump(mode="json", exclude_none=True)
        _write_store(data)


# --------------------------------------------------------------------------
# Login: DCR + authorization code con PKCE, callback pegado a mano
# --------------------------------------------------------------------------


class LoginRequerido(Exception):
    """No hay credenciales utilizables. Hay que re-autorizar con /login."""


class LoginInvalido(Exception):
    """Lo que se pego no completa la autorizacion pendiente."""


@dataclass
class _LoginPendiente:
    state: str
    code_verifier: str
    client_id: str
    vence: float


# Vive solo en memoria del proceso: el code_verifier nunca toca disco ni red
# hasta el canje. Un login pendiente a la vez; uno nuevo pisa al anterior.
_pendiente: _LoginPendiente | None = None


def login_pendiente() -> bool:
    return _pendiente is not None and time.time() < _pendiente.vence


async def iniciar_login() -> str:
    """Registra el cliente (DCR), genera PKCE y state, y devuelve la URL de
    /authorize para abrir en el navegador."""
    global _pendiente
    meta = {
        "client_name": "bot-telegram-iol",
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",  # cliente publico, sin secret
    }
    # httpx2, no urllib: urllib dispara una regla anti-bot de Cloudflare (Error 1010).
    async with mcp_httpx.AsyncClient(timeout=30) as c:
        r = await c.post(REGISTER_ENDPOINT, json=meta)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"El registro del cliente fallo: HTTP {r.status_code} {r.text[:200]}")
    info = r.json()
    client_id = info["client_id"]

    # Se persiste con el redirect_uri nuevo: el provider del SDK lee client_info de aca.
    async with _store_lock_async():
        data = _read_store()
        data["client_info"] = info
        _write_store(data)

    verifier = secrets.token_urlsafe(64)  # 86 chars, dentro de 43..128
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    _pendiente = _LoginPendiente(state, verifier, client_id, time.time() + LOGIN_TTL_SEG)

    return AUTHORIZE_ENDPOINT + "?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
    })


def _parsear_callback(texto: str) -> dict:
    """Acepta la URL completa del callback o solo su query string."""
    texto = texto.strip()
    query = urlparse(texto).query if "://" in texto else texto.lstrip("?")
    return {k: v[0] for k, v in parse_qs(query).items()}


async def completar_login(texto: str) -> dict:
    """Valida el state contra el login pendiente, canjea el codigo en /token y
    persiste. Devuelve los tokens nuevos (sin el access token) para reportar."""
    global _pendiente
    p = _pendiente
    if p is None or time.time() >= p.vence:
        _pendiente = None
        raise LoginInvalido("No hay un login pendiente o ya vencio. Empeza de nuevo con /login.")

    res = _parsear_callback(texto)
    if "error" in res:
        _pendiente = None
        raise LoginInvalido(f"IOL rechazo la autorizacion: {res.get('error')}")
    state, code = res.get("state"), res.get("code")
    # Mismatch: no se consume el pendiente (puede ser un pegado equivocado), pero
    # tampoco se da detalle de que fallo.
    if not state or not code or not secrets.compare_digest(state, p.state):
        raise LoginInvalido("Eso no corresponde al login pendiente. Pega la URL completa a la que te llevo IOL.")
    iss = res.get("iss")
    if iss and iss.rstrip("/") != SERVER_URL:  # RFC 9207
        _pendiente = None
        raise LoginInvalido("El emisor de la autorizacion no es IOL.")

    _pendiente = None  # un solo uso, salga bien o mal el canje
    async with mcp_httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            TOKEN_ENDPOINT,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": p.client_id,
                "code_verifier": p.code_verifier,
                "resource": RESOURCE,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if r.status_code != 200:
        raise LoginInvalido(f"IOL no acepto el codigo: HTTP {r.status_code} {r.text[:200]}")

    tokens = r.json()
    async with _store_lock_async():
        data = _read_store()
        data["tokens"] = tokens
        data["obtained_at"] = time.time()
        data.setdefault("refresh_log", []).append({
            "at": datetime.now(timezone.utc).isoformat(),
            "expires_in": tokens.get("expires_in"),
            "rotado": False,
            "login": True,
        })
        _write_store(data)
    return {k: v for k, v in tokens.items() if k not in ("access_token", "refresh_token")} | {
        "refresh_token": bool(tokens.get("refresh_token"))
    }


def token_utilizable() -> bool:
    """Hay un access token sin vencer en disco. Se chequea despues del pre-flight:
    si ni asi hay token, el provider del SDK intentaria un flow interactivo que no
    puede completarse. Mejor fallar ya, con un mensaje claro."""
    data = _read_store()
    tok = data.get("tokens") or {}
    if not tok.get("access_token"):
        return False
    return data.get("obtained_at", 0) + tok.get("expires_in", 0) > time.time()


# --------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------


def build_provider() -> OAuthClientProvider:
    """El provider solo se usa para adjuntar el access token que dejo el pre-flight.
    Si alguna vez intenta el flow interactivo, falla en el acto: el login se hace
    con iniciar_login/completar_login, no desde adentro de una sesion MCP."""

    async def redirect_handler(auth_url: str) -> None:
        raise LoginRequerido("Las credenciales de IOL no sirven. Re-autoriza con /login.")

    async def callback_handler() -> AuthorizationCodeResult:
        raise LoginRequerido("Las credenciales de IOL no sirven. Re-autoriza con /login.")

    return OAuthClientProvider(
        server_url=SERVER_URL,
        client_metadata=OAuthClientMetadata(
            client_name="bot-telegram-iol",
            redirect_uris=[AnyUrl(REDIRECT_URI)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        ),
        storage=FileTokenStorage(),
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


# --------------------------------------------------------------------------
# Comandos
# --------------------------------------------------------------------------


async def _list_tools():
    """El SDK 2.x no acepta auth= en la funcion: va en el cliente httpx."""
    async with mcp_httpx.AsyncClient(auth=build_provider(), timeout=60) as http_client:
        async with streamable_http_client(SERVER_URL, http_client=http_client) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return result.tools


async def cmd_login() -> None:
    url = await iniciar_login()
    print(f"\nAbri este link y logueate en IOL:\n\n{url}\n")
    print("OJO: en la pantalla de IOL elegis el scope. Elegi SOLO LECTURA.")
    print(f"Al terminar, el navegador va a {REDIRECT_URI}?code=...")
    pegado = await asyncio.to_thread(input, "\nPega aca la URL completa de la barra de direcciones: ")
    try:
        await completar_login(pegado)
    except LoginInvalido as e:
        sys.exit(str(e))
    tools = await _list_tools()
    data = _read_store()
    tok = data.get("tokens", {})
    print(f"\nOK. Credenciales en {STORE}")
    print(f"  client_id     : {data.get('client_info', {}).get('client_id')}")
    print(f"  expires_in    : {tok.get('expires_in')} s")
    print(f"  refresh_token : {'si' if tok.get('refresh_token') else 'NO'}")
    print(f"  scope         : {tok.get('scope')}")
    print(f"\n{len(tools)} tools autorizadas.")
    _flag_write_tools(tools)


async def cmd_tools() -> None:
    tools = await _list_tools()
    for t in sorted(tools, key=lambda x: x.name):
        print(f"  {t.name}")
    print(f"\nTotal: {len(tools)}")
    _flag_write_tools(tools)


def _flag_write_tools(tools) -> None:
    """Chequeo de scope. Criterio: alertar por TODO lo que no este documentado,
    no solo por una lista blanca de nombres operativos conocidos."""
    operativas = {
        "place_order", "cancel_order", "place_caucion", "subscribe_fci",
        "redeem_fci", "accept_ddjj", "create_stop_loss_or_take_profit",
        "delete_stop_loss_or_take_profit",
        "update_access_mode",  # puede ampliar su propio scope
    }
    nombres = {t.name for t in tools}
    presentes = sorted(operativas & nombres)
    desconocidas = sorted(nombres - DOCUMENTADAS)

    if presentes:
        print("\n*** El token tiene alcance OPERATIVO ***")
        print("    " + ", ".join(presentes))
        print("    Si querias solo lectura, revoca desde tu cuenta de IOL y reconecta.")
    if desconocidas:
        print("\n*** TOOLS NO DOCUMENTADAS EXPUESTAS ***")
        for n in desconocidas:
            print(f"    {n}")
        print("    Revisalas con 'inspect' antes de darle estas tools a un LLM.")
    if not presentes and not desconocidas:
        print("\nScope de solo lectura confirmado, sin tools fuera de la documentacion.")


class RefreshFallido(Exception):
    """El refresh token no sirve. Hace falta re-autorizar en el browser."""


async def _refresh_crudo() -> dict:
    """POST directo a /token. Asume el lock ya tomado. Persiste antes de devolver,
    porque apenas IOL responde, el refresh token viejo queda invalidado."""
    data = _read_store()
    old = data.get("tokens", {})
    client_id = data.get("client_info", {}).get("client_id")
    if not old.get("refresh_token") or not client_id:
        raise RefreshFallido("No hay refresh_token o client_id persistido")

    async with httpx.AsyncClient(timeout=30) as c:
        resp = await c.post(
            TOKEN_ENDPOINT,
            data={
                "grant_type": "refresh_token",
                "refresh_token": old["refresh_token"],
                "client_id": client_id,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if resp.status_code != 200:
        raise RefreshFallido(f"HTTP {resp.status_code}: {resp.text[:200]}")

    new = resp.json()
    data["tokens"] = {**old, **new}
    data["obtained_at"] = time.time()
    data.setdefault("refresh_log", []).append({
        "at": datetime.now(timezone.utc).isoformat(),
        "expires_in": new.get("expires_in"),
        "rotado": bool(new.get("refresh_token") and new["refresh_token"] != old["refresh_token"]),
    })
    _write_store(data)
    return new


async def ensure_fresh_token(margen: int = 120) -> bool:
    """Pre-flight antes de abrir la sesion MCP.

    El OAuthClientProvider del SDK 2.2 no renueva a partir del token persistido:
    ante un 401 salta directo al flow interactivo (verificado: ningun POST /token
    en el log, con refresh token valido en disco). Entonces renovamos nosotros y
    le entregamos un access token fresco, para que su logica interna no haga falta.

    Devuelve True si renovo. Si el refresh falla, no explota: deja que el provider
    haga el flow completo, que es el fallback correcto.
    """
    async with _store_lock_async():
        data = _read_store()
        tok = data.get("tokens")
        if not tok:
            return False  # sin credenciales: login interactivo
        restante = data.get("obtained_at", 0) + tok.get("expires_in", 0) - time.time()
        if restante > margen:
            return False  # todavia sirve
        try:
            await _refresh_crudo()
            return True
        except RefreshFallido:
            return False


async def cmd_refresh() -> None:
    """Refresh manual contra /token, forzado, para diagnostico.

    OJO: el token es de un solo uso. Correr esto con el bot levantado le mata
    la sesion al bot."""
    t0 = time.time()
    async with _store_lock_async():
        try:
            new = await _refresh_crudo()
        except RefreshFallido as e:
            sys.exit(f"El refresh fallo. {e}")
    print(f"HTTP 200 en {time.time() - t0:.2f}s")
    rotado = _read_store()["refresh_log"][-1]["rotado"]
    print(f"  access_token nuevo : {new.get('access_token', '')[:12]}...")
    print(f"  expires_in         : {new.get('expires_in')} s")
    print(f"  refresh rotado     : {'SI - persistido' if rotado else 'no'}")
    print(f"  scope              : {new.get('scope')}")


# Inventario conocido (noviembre 2026, 28 tools + update_access_mode). Cualquier
# cosa fuera de aca se marca como no documentada en `login`, `tools` e `inspect`.
DOCUMENTADAS = {
    # lectura
    "get_portfolio", "get_balance", "get_activities", "get_asset_quote", "get_asset_info",
    "get_price_history", "get_intraday_prices", "get_options_chain", "get_next_corporate_events",
    "get_caucion_rates", "get_caucion_rate", "get_caucion_guarantee_assets",
    "get_fixed_income_analytics", "get_fci_funds", "get_order_status",
    "get_stop_loss_and_take_profit", "get_ddjj", "get_aum_evolution", "get_return_evolution",
    "show_portfolio_treemap", "simulate_fixed_income_by_amount",
    "simulate_fixed_income_by_nominals", "get_access_mode",
    # validacion
    "validate_order", "validate_caucion", "validate_fci_subscription", "validate_fci_redemption",
    # cambia el scope desde la IA: documentada, pero NUNCA en la allowlist
    "update_access_mode",
    # operativas
    "accept_ddjj", "place_order", "cancel_order", "place_caucion", "subscribe_fci", "redeem_fci",
    "create_stop_loss_or_take_profit", "delete_stop_loss_or_take_profit",
}


async def cmd_inspect() -> None:
    """Imprime metadatos de las tools NO documentadas. No invoca nada."""
    tools = await _list_tools()
    filtro = sys.argv[2] if len(sys.argv) > 2 else None
    objetivo = [t for t in tools if (t.name == filtro if filtro else t.name not in DOCUMENTADAS)]
    if not objetivo:
        print("Sin coincidencias.")
        return
    for t in objetivo:
        print("=" * 70)
        print(f"NOMBRE : {t.name}")
        print(f"DESC   : {t.description}")
        print("SCHEMA :")
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
        print(json.dumps(schema, indent=2, ensure_ascii=False))
    print("=" * 70)
    print("\nEsto son metadatos declarados por el servidor. NO se invoco ninguna tool.")


def cmd_status() -> None:
    data = _read_store()
    if not data:
        sys.exit(f"No hay nada en {STORE}")
    tok = data.get("tokens", {})
    obtained = data.get("obtained_at", 0)
    edad = time.time() - obtained
    ttl = tok.get("expires_in")
    print(f"archivo      : {STORE} ({oct(STORE.stat().st_mode & 0o777)})")
    print(f"client_id    : {data.get('client_info', {}).get('client_id')}")
    print(f"obtenido hace: {edad/60:.1f} min")
    if ttl:
        print(f"vence en     : {(ttl - edad)/60:.1f} min")
    print(f"refresh_token: {'presente' if tok.get('refresh_token') else 'ausente'}")
    for e in data.get("refresh_log", [])[-5:]:
        print(f"  refresh {e['at']}  ttl={e['expires_in']}  rotado={e['rotado']}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "login":
        asyncio.run(cmd_login())
    elif cmd == "tools":
        asyncio.run(cmd_tools())
    elif cmd == "refresh":
        asyncio.run(cmd_refresh())
    elif cmd == "inspect":
        asyncio.run(cmd_inspect())
    elif cmd == "status":
        cmd_status()
    else:
        sys.exit(__doc__)
