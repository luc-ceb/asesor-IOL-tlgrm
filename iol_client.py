#!/usr/bin/env python3
"""
Cliente MCP de IOL con allowlist explicita y reconexion.

Premisa de diseno: la lista de tools que devuelve el servidor es contenido remoto.
Puede cambiar sin aviso. Nunca se le pasa al LLM lo que venga de list_tools tal cual;
se filtra contra un set decidido localmente.

Con TTL de ~899 s, el access token vence seguido. El OAuthClientProvider renueva solo
via el flow de httpx, pero un 401 en medio de una sesion streamable puede cortar el
stream: por eso la reconexion es a nivel sesion, no solo a nivel request.

    python iol_client.py          # demo: portafolio + una cotizacion
    python iol_client.py audit    # compara el inventario del server contra la allowlist
"""

import asyncio
import logging
import sys
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from iol_oauth import (
    SERVER_URL,
    LoginRequerido,
    build_provider,
    ensure_fresh_token,
    mcp_httpx,
    token_utilizable,
)

log = logging.getLogger("iol")

# --------------------------------------------------------------------------
# Allowlist: la fuente de verdad es esta, no el servidor.
# Agregar una tool aca es una decision consciente, no un efecto de que el
# servidor la haya empezado a exponer.
# --------------------------------------------------------------------------

LECTURA = {
    "get_portfolio",
    "get_balance",
    "get_activities",
    "get_asset_quote",
    "get_asset_info",
    "get_price_history",
    "get_intraday_prices",
    "get_options_chain",
    "get_next_corporate_events",
    "get_caucion_rates",
    "get_caucion_rate",
    "get_caucion_guarantee_assets",
    "get_fixed_income_analytics",
    "get_fci_funds",
    "get_order_status",
    "get_stop_loss_and_take_profit",
    "get_ddjj",
    # Sumadas 2026-11-09 (inventario de noviembre). Todas leen o calculan; ninguna
    # ejecuta. update_access_mode queda AFUERA: puede ampliar su propio scope.
    "get_aum_evolution",
    "get_return_evolution",
    "show_portfolio_treemap",
    "simulate_fixed_income_by_amount",
    "simulate_fixed_income_by_nominals",
    "get_access_mode",
}

VALIDACION = {
    "validate_order",
    "validate_caucion",
    "validate_fci_subscription",
    "validate_fci_redemption",
}

# Etapa 1: solo lectura. Cuando quieras el flujo de confirmacion por boton,
# sumas VALIDACION aca -- y place_order sigue SIN estar, porque la ejecucion
# cuelga del callback de Telegram, no de una tool del LLM.
ALLOWLIST = LECTURA


class ToolNoPermitida(Exception):
    pass


class IOLClient:
    """Sesion MCP con reconexion. Uso:

        async with IOLClient() as iol:
            cartera = await iol.call("get_portfolio", {})
    """

    def __init__(self, allowlist: set[str] = ALLOWLIST, max_reintentos: int = 2):
        self.allowlist = allowlist
        self.max_reintentos = max_reintentos
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self.tools_disponibles: list = []
        self.tools_ignoradas: list[str] = []

    async def __aenter__(self) -> "IOLClient":
        await self._conectar_con_retry()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._desconectar()

    async def _conectar_con_retry(self) -> None:
        """El handshake tambien puede fallar por token vencido o stream cortado.
        Antes solo reintentaba call(), y el __aenter__ explotaba sin segunda chance."""
        for intento in range(self.max_reintentos + 1):
            try:
                await self._conectar()
                return
            except LoginRequerido:
                # No es transitorio: reintentar no lo arregla.
                await self._desconectar()
                raise
            except Exception as e:
                await self._desconectar()
                if intento == self.max_reintentos:
                    raise
                espera = 2**intento
                log.warning("Fallo la conexion (intento %d): %s. Reintento en %ds",
                            intento + 1, e, espera)
                await asyncio.sleep(espera)

    async def _conectar(self) -> None:
        # Pre-flight: el provider del SDK 2.2 no renueva desde el token persistido,
        # asi que renovamos nosotros y le damos un access token fresco.
        if await ensure_fresh_token():
            log.info("Token renovado antes de abrir la sesion")
        if not token_utilizable():
            raise LoginRequerido("No hay token de IOL valido y el refresh fallo. Re-autoriza con /login.")

        self._stack = AsyncExitStack()
        http_client = await self._stack.enter_async_context(
            mcp_httpx.AsyncClient(auth=build_provider(), timeout=60)
        )
        streams = await self._stack.enter_async_context(
            streamable_http_client(SERVER_URL, http_client=http_client)
        )
        self._session = await self._stack.enter_async_context(
            ClientSession(streams[0], streams[1])
        )
        await self._session.initialize()

        remotas = (await self._session.list_tools()).tools
        self.tools_disponibles = [t for t in remotas if t.name in self.allowlist]
        self.tools_ignoradas = sorted({t.name for t in remotas} - self.allowlist)

        if self.tools_ignoradas:
            log.warning(
                "Tools expuestas por el servidor y descartadas: %s",
                ", ".join(self.tools_ignoradas),
            )
        faltantes = sorted(self.allowlist - {t.name for t in remotas})
        if faltantes:
            # Esto si es anomalo: esperabas algo y el servidor dejo de ofrecerlo.
            log.error("Tools esperadas que el servidor NO expone: %s", ", ".join(faltantes))

    async def _desconectar(self) -> None:
        if self._stack:
            await self._stack.aclose()
        self._stack, self._session = None, None

    async def call(self, nombre: str, args: dict[str, Any] | None = None) -> Any:
        if nombre not in self.allowlist:
            # Cortafuegos duro. Aplica aunque el LLM la haya "visto" en algun lado.
            raise ToolNoPermitida(f"{nombre} no esta en la allowlist")

        ultimo_error: Exception | None = None
        for intento in range(self.max_reintentos + 1):
            try:
                assert self._session is not None
                res = await self._session.call_tool(nombre, args or {})
                if getattr(res, "isError", False):
                    # Error de negocio del server: no se reintenta, no es transitorio.
                    raise RuntimeError(f"{nombre} devolvio error: {res.content}")
                return res.content
            except (ToolNoPermitida, LoginRequerido):
                raise
            except Exception as e:  # transporte caido, token vencido, stream cortado
                ultimo_error = e
                if intento == self.max_reintentos:
                    break
                espera = 2**intento
                log.warning(
                    "Fallo %s (intento %d/%d): %s. Reconectando en %ds",
                    nombre, intento + 1, self.max_reintentos, e, espera,
                )
                await asyncio.sleep(espera)
                await self._desconectar()
                await self._conectar_con_retry()
        raise RuntimeError(f"{nombre} fallo tras {self.max_reintentos + 1} intentos") from ultimo_error

    @property
    def session(self) -> ClientSession:
        """Para langchain-mcp-adapters, que carga las tools desde la sesion."""
        if self._session is None:
            raise RuntimeError("Sesion no abierta")
        return self._session

    def tools_para_llm(self) -> list:
        """Lo unico que se bindea al modelo. Nada de aca salio sin pasar la allowlist."""
        return self.tools_disponibles


# --------------------------------------------------------------------------


async def demo() -> None:
    async with IOLClient() as iol:
        print(f"{len(iol.tools_para_llm())} tools habilitadas para el agente\n")
        cartera = await iol.call("get_portfolio", {})
        print("PORTAFOLIO:", cartera)
        quote = await iol.call("get_asset_quote", {"symbol": "GGAL", "market": "BCBA", "term": "t0"})
        print("\nGGAL:", quote)


async def audit() -> None:
    """Chequeo periodico del inventario. Corrrelo semanalmente."""
    async with IOLClient() as iol:
        print(f"Habilitadas : {len(iol.tools_para_llm())}")
        print(f"Descartadas : {len(iol.tools_ignoradas)}")
        for n in iol.tools_ignoradas:
            print(f"   {n}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(audit() if len(sys.argv) > 1 and sys.argv[1] == "audit" else demo())
