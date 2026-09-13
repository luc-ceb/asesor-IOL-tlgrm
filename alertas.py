#!/usr/bin/env python3
"""
Job de alertas de precio sobre el MCP de IOL.

Sin LLM y sin agente: reglas deterministas, sesion corta por ciclo. El pre-flight
de token cubre este caso porque cada ciclo abre y cierra; nunca hay sesion viva
cruzando el vencimiento.

    export TELEGRAM_BOT_TOKEN=...
    export TELEGRAM_CHAT_ID=...
    python alertas.py              # loop
    python alertas.py once         # un ciclo y sale (para cron o para probar)

Estado en ~/.config/iol-mcp/alertas_state.json para no repetir avisos.
"""

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from iol_oauth import _write_store_path  # escritura atomica reutilizada
from iol_client import IOLClient

log = logging.getLogger("alertas")

TZ = ZoneInfo("America/Argentina/Cordoba")
APERTURA, CIERRE = dtime(11, 0), dtime(17, 0)  # rueda BYMA, aprox
INTERVALO_SEG = 300
STATE = Path.home() / ".config/iol-mcp/alertas_state.json"

# Schema real de get_asset_quote (verificado): symbol, market, term -- los tres
# obligatorios. market: BCBA|NYSE|NASDAQ|AMEX. term: t0 (contado inmediato) | t1 (24hs).
def QUOTE_ARGS(simbolo: str, mercado: str, plazo: str) -> dict:
    return {"symbol": simbolo, "market": mercado, "term": plazo}


@dataclass(frozen=True)
class Regla:
    simbolo: str
    operador: str   # "<" o ">"
    umbral: float
    mercado: str = "BCBA"      # BCBA | NYSE | NASDAQ | AMEX
    plazo: str = "t0"          # t0 = contado inmediato, t1 = 24hs
    nota: str = ""

    @property
    def id(self) -> str:
        return f"{self.simbolo}.{self.mercado}.{self.plazo}{self.operador}{self.umbral}"

    @property
    def clave_activo(self) -> tuple[str, str, str]:
        return (self.simbolo, self.mercado, self.plazo)

    def se_cumple(self, precio: float) -> bool:
        return precio < self.umbral if self.operador == "<" else precio > self.umbral

    def rearmada(self, precio: float, banda: float = 0.02) -> bool:
        """Histeresis: para volver a avisar, el precio tiene que alejarse un 2%
        del umbral en sentido contrario. Sin esto, un precio oscilando sobre el
        umbral te manda una alerta por ciclo."""
        margen = self.umbral * banda
        return precio > self.umbral + margen if self.operador == "<" else precio < self.umbral - margen


REGLAS = [
    Regla("GGAL", "<", 6000, mercado="BCBA", plazo="t0", nota="zona de compra"),
    # SPXL opera en NYSE Arca: probar NYSE y si rebota, AMEX. Si lo seguis por
    # CEDEAR, va BCBA y el umbral cambia de escala.
    Regla("SPXL", ">", 180, mercado="NYSE", plazo="t0", nota="tomar ganancia"),
]


# --------------------------------------------------------------------------


def _leer_estado() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def _guardar_estado(d: dict) -> None:
    _write_store_path(STATE, d)


def en_rueda() -> bool:
    ahora = datetime.now(TZ)
    if ahora.weekday() >= 5:
        return False
    return APERTURA <= ahora.time() <= CIERRE


# Estructura real de get_asset_quote (verificada):
# {trade: {lot_price: {currency, value}, opening_lot_price, previous_close_lot_price,
#          maximum, minimum, variation, total_nominal_volume, cash_volume,
#          timestamp, units_per_lot},
#  bids: [], asks: [], units_per_lot, unit_price}
# Los precios son objetos {currency, value}, no numeros sueltos.
PRECIO_RUTAS = (
    ("trade", "lot_price"),
    ("unit_price",),
)
MAX_ANTIGUEDAD_MIN = 20  # en rueda, una cotizacion mas vieja que esto es sospechosa


@dataclass(frozen=True)
class Cotizacion:
    precio: float
    moneda: str | None
    timestamp: datetime | None
    units_per_lot: float | None

    @property
    def antiguedad_min(self) -> float | None:
        if self.timestamp is None:
            return None
        return (datetime.now(TZ) - self.timestamp).total_seconds() / 60


def _buscar_ruta(data: dict, ruta: tuple[str, ...]):
    """Devuelve (valor, moneda). Los precios vienen como {currency, value}."""
    nodo = data
    for paso in ruta:
        if not isinstance(nodo, dict) or paso not in nodo:
            return None, None
        nodo = nodo[paso]
    if isinstance(nodo, dict) and isinstance(nodo.get("value"), (int, float)):
        return float(nodo["value"]), nodo.get("currency")
    if isinstance(nodo, (int, float)):
        return float(nodo), None
    return None, None


def _parse_ts(crudo) -> datetime | None:
    if not isinstance(crudo, str):
        return None
    try:
        ts = datetime.fromisoformat(crudo)
    except ValueError:
        return None
    # El servidor manda naive: lo interpretamos en hora local de mercado.
    return ts.replace(tzinfo=TZ) if ts.tzinfo is None else ts


def extraer_cotizacion(contenido) -> Cotizacion | None:
    """OJO: los errores del servidor llegan como TextContent normal, SIN isError.
    Pueden venir como texto que no parsea, o como JSON con clave 'error'."""
    for bloque in contenido if isinstance(contenido, list) else [contenido]:
        texto = getattr(bloque, "text", None)
        if not texto:
            continue
        try:
            data = json.loads(texto)
        except (json.JSONDecodeError, TypeError):
            log.error("Respuesta no-JSON del servidor: %s", texto[:300].replace("\n", " | "))
            continue
        if not isinstance(data, dict):
            continue
        if "error" in data:
            log.error("El servidor devolvio error: %s", data["error"])
            continue

        trade = data.get("trade") if isinstance(data.get("trade"), dict) else {}
        for ruta in PRECIO_RUTAS:
            valor, moneda = _buscar_ruta(data, ruta)
            if valor is not None:
                return Cotizacion(
                    precio=valor,
                    moneda=moneda,
                    timestamp=_parse_ts(trade.get("timestamp")),
                    units_per_lot=data.get("units_per_lot"),
                )
        log.warning("Sin precio en las rutas conocidas. JSON: %s",
                    json.dumps(data, ensure_ascii=False)[:400])
    return None


async def avisar(texto: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        log.warning("Sin credenciales de Telegram. Alerta: %s", texto)
        return
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": texto, "parse_mode": "HTML"},
        )
        if r.status_code != 200:
            log.error("Telegram devolvio %s: %s", r.status_code, r.text[:200])


async def ciclo(estricto: bool = True) -> None:
    """estricto=True descarta cotizaciones rancias. Se desactiva solo para probar
    fuera de rueda, donde el ultimo dato es del cierre anterior por definicion."""
    estado = _leer_estado()
    activos = sorted({r.clave_activo for r in REGLAS})
    cotizaciones: dict[tuple[str, str, str], Cotizacion] = {}

    async with IOLClient() as iol:
        for clave in activos:
            simbolo, mercado, plazo = clave
            try:
                cot = extraer_cotizacion(
                    await iol.call("get_asset_quote", QUOTE_ARGS(simbolo, mercado, plazo))
                )
                if cot is None:
                    log.error("Sin precio para %s (%s/%s)", simbolo, mercado, plazo)
                    continue
                edad = cot.antiguedad_min
                if estricto and edad is not None and edad > MAX_ANTIGUEDAD_MIN:
                    # Una cotizacion vieja puede disparar una regla sin que el
                    # mercado se haya movido. No se evalua.
                    log.warning("%s: cotizacion de hace %.0f min. Descartada.", simbolo, edad)
                    continue
                cotizaciones[clave] = cot
                log.info("%s %s/%s = %s %s (hace %s min)", simbolo, mercado, plazo,
                         cot.precio, cot.moneda or "",
                         f"{edad:.0f}" if edad is not None else "?")
            except Exception as e:
                # Un activo que falla no debe tumbar el ciclo entero.
                log.error("Fallo la consulta de %s: %s", simbolo, e)

    for r in REGLAS:
        cot = cotizaciones.get(r.clave_activo)
        if cot is None:
            continue
        precio = cot.precio
        if precio is None:
            continue
        disparada = estado.get(r.id, {}).get("disparada", False)
        if r.se_cumple(precio) and not disparada:
            await avisar(
                f"<b>{r.simbolo}</b> {r.operador} {r.umbral}\n"
                f"Precio: <b>{precio} {cot.moneda or ''}</b> ({r.mercado}/{r.plazo})\n"
                f"{r.nota}"
            )
            estado[r.id] = {"disparada": True, "precio": precio, "at": time.time()}
            log.info("Alerta enviada: %s", r.id)
        elif disparada and r.rearmada(precio):
            estado[r.id] = {"disparada": False, "precio": precio, "at": time.time()}
            log.info("Regla rearmada: %s", r.id)

    _guardar_estado(estado)


async def loop() -> None:
    log.info("Arranca el loop. Intervalo %ds. Reglas: %d", INTERVALO_SEG, len(REGLAS))
    while True:
        try:
            if en_rueda():
                await ciclo()
            else:
                log.debug("Fuera de rueda")
        except Exception as e:
            # El loop nunca muere por un ciclo fallido.
            log.exception("Ciclo fallido: %s", e)
        await asyncio.sleep(INTERVALO_SEG)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    modo = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if modo == "once":
        asyncio.run(ciclo())
    elif modo == "test":
        # Fuera de rueda: acepta el cierre anterior. Solo para probar el pipeline.
        asyncio.run(ciclo(estricto=False))
    else:
        asyncio.run(loop())
