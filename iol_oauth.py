#!/usr/bin/env python3
"""
Flow OAuth contra el MCP de IOL invertironline + instrumentacion de tokens.

    python iol_oauth.py login     # DCR + authorization_code con PKCE, persiste tokens
    python iol_oauth.py tools     # abre sesion MCP y lista las tools autorizadas
    python iol_oauth.py refresh   # fuerza un refresh y reporta si el token rota
    python iol_oauth.py status    # muestra el estado local sin tocar la red

Requiere: pip install "mcp>=1.9" httpx
El archivo de credenciales se escribe con permisos 600.
"""

import asyncio
import fcntl
import json
import os
import stat
import sys
import threading
import time
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
CALLBACK_PORT = 8765
REDIRECT_URI = f"http://127.0.0.1:{CALLBACK_PORT}/callback"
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


class FileTokenStorage(TokenStorage):
    """El client_id se reusa entre corridas: re-registrar en cada arranque
    deja clientes huerfanos del lado de IOL."""

    async def get_tokens(self) -> OAuthToken | None:
        raw = _read_store().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        with _store_lock():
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
# Callback loopback
# --------------------------------------------------------------------------


class _CallbackHandler(BaseHTTPRequestHandler):
    result: dict = {}
    done = threading.Event()

    def do_GET(self):  # noqa: N802
        qs = parse_qs(urlparse(self.path).query)
        _CallbackHandler.result = {k: v[0] for k, v in qs.items()}
        body = b"Listo. Podes cerrar esta pestania y volver a la terminal."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        _CallbackHandler.done.set()

    def log_message(self, *args):
        pass


def _wait_for_callback(timeout: int = 300) -> dict:
    server = HTTPServer(("127.0.0.1", CALLBACK_PORT), _CallbackHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ok = _CallbackHandler.done.wait(timeout)
    server.shutdown()
    if not ok:
        raise TimeoutError("No llego el callback de autorizacion")
    res = _CallbackHandler.result
    if "error" in res:
        raise RuntimeError(f"IOL rechazo la autorizacion: {res}")
    return res


# --------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------


def build_provider() -> OAuthClientProvider:
    async def redirect_handler(auth_url: str) -> None:
        print(f"\nAbriendo el login de IOL:\n{auth_url}\n")
        print("OJO: aca elegis el scope. Para la primera etapa, SOLO LECTURA.\n")
        webbrowser.open(auth_url)

    async def callback_handler() -> AuthorizationCodeResult:
        res = await asyncio.to_thread(_wait_for_callback)
        return AuthorizationCodeResult(
            code=res["code"],
            state=res.get("state"),
            iss=res.get("iss"),
        )

    return OAuthClientProvider(
        server_url=SERVER_URL,
        client_metadata=OAuthClientMetadata(
            client_name="bot-telegram-iol",
            redirect_uris=[AnyUrl(REDIRECT_URI)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",  # cliente publico, sin secret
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
    with _store_lock():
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
    with _store_lock():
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


DOCUMENTADAS = {
    "get_portfolio", "get_balance", "get_activities", "get_asset_quote", "get_asset_info",
    "get_price_history", "get_options_chain", "get_next_corporate_events", "get_caucion_rates",
    "get_caucion_rate", "get_fixed_income_analytics", "get_fci_funds", "get_order_status",
    "get_stop_loss_and_take_profit", "get_ddjj", "validate_order", "validate_caucion",
    "validate_fci_subscription", "validate_fci_redemption", "accept_ddjj", "place_order",
    "cancel_order", "place_caucion", "subscribe_fci", "redeem_fci",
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
