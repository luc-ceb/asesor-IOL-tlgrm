#!/usr/bin/env python3
"""
Job de alertas de precio sobre el MCP de IOL.

Tres cosas, todas con las cotizaciones de IOL:
  - alertas por umbral (/alerta GGAL < 6000), con histeresis
  - alertas por variacion contra el cierre previo de los tickers seguidos (/seguir)
  - resumen de apertura, mediodia y cierre de los tickers seguidos

Sin LLM y sin agente: reglas deterministas, sesion corta por ciclo. El pre-flight
de token cubre este caso porque cada ciclo abre y cierra; nunca hay sesion viva
cruzando el vencimiento.

Normalmente corre ADENTRO del bot (agente.py lo arranca como tarea de fondo), asi
que no hace falta un contenedor aparte. Suelto sirve para probar:

    export TELEGRAM_BOT_TOKEN=...
    export TELEGRAM_CHAT_ID=...    # o TELEGRAM_ALLOWED_CHAT_IDS: usa el primero
    python alertas.py              # loop
    python alertas.py once         # un ciclo y sale (para cron o para probar)

Las reglas se manejan desde Telegram (/alerta, /alertas, /borrar en agente.py) y
viven en alertas_reglas.json, al lado de creds.json. Este job las relee en cada
ciclo: agregar o borrar una regla no requiere reiniciar nada.

Estado en alertas_state.json, al lado de creds.json (en Docker, el volumen /data),
para no repetir avisos ni perder la histeresis en un redeploy. IOL_ALERTAS_STATE
lo sobreescribe.
"""

import asyncio
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from iol_oauth import STORE, LoginRequerido, _write_store_path  # escritura atomica reutilizada
from iol_client import IOLClient

log = logging.getLogger("alertas")

TZ = ZoneInfo("America/Argentina/Cordoba")
NY = ZoneInfo("America/New_York")
INTERVALO_SEG = 300
STATE = Path(os.environ.get("IOL_ALERTAS_STATE") or STORE.parent / "alertas_state.json").expanduser()
REGLAS_FILE = Path(os.environ.get("IOL_ALERTAS_REGLAS") or STORE.parent / "alertas_reglas.json").expanduser()
SEGUIDOS_FILE = Path(os.environ.get("IOL_SEGUIDOS") or STORE.parent / "seguidos.json").expanduser()
MAX_REGLAS = 30
MAX_SEGUIDOS = 20
MERCADOS = ("BCBA", "NYSE", "NASDAQ", "AMEX")
MERCADOS_EEUU = ("NYSE", "NASDAQ", "AMEX")
PLAZOS = ("t0", "t1")
# Escalon por defecto de la alerta por variacion, en %. Pensado para SPXL (3x
# apalancado: un 1% del S&P es ~3% aca). Cada ticker lo puede cambiar.
VARIACION_PCT = float(os.environ.get("VARIACION_PCT", "3"))
LOGIN_AVISADO = "_login_avisado"  # clave de estado; los ids de reglas nunca empiezan con "_"

# Rueda regular de cada grupo de mercados, en su propia zona horaria: asi el
# cambio de horario de EEUU no hay que tocarlo a mano. No contempla feriados.
HORARIOS = {
    "BCBA": (TZ, dtime(11, 0), dtime(17, 0)),
    "EEUU": (NY, dtime(9, 30), dtime(16, 0)),
}
# Resumenes programados de los tickers seguidos. Si el bot estuvo caido, el
# resumen se manda igual mientras no pase VENTANA_RESUMEN desde la hora fijada.
RESUMENES = {
    "BCBA": (("Apertura", dtime(11, 5)), ("Mediodía", dtime(14, 0)), ("Cierre", dtime(17, 5))),
    "EEUU": (("Apertura", dtime(9, 35)), ("Mediodía", dtime(12, 30)), ("Cierre", dtime(16, 5))),
}
VENTANA_RESUMEN = timedelta(minutes=45)


def grupo(mercado: str) -> str:
    return "EEUU" if mercado in MERCADOS_EEUU else "BCBA"


def plazo_default(mercado: str) -> str:
    """IOL publica los activos de EEUU solo en t1 (SPXL en AMEX/t0 da
    asset_not_found); los de BCBA se siguen por defecto en t0."""
    return "t1" if mercado in MERCADOS_EEUU else "t0"


def fmt_num(x: float) -> str:
    """4915.5 -> '4.915,50'."""
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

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

    @classmethod
    def desde_dict(cls, d: dict) -> "Regla":
        return cls(
            simbolo=str(d["simbolo"]), operador=str(d["operador"]), umbral=float(d["umbral"]),
            mercado=str(d.get("mercado", "BCBA")), plazo=str(d.get("plazo", "t0")),
            nota=str(d.get("nota", "")),
        )

    def describir(self) -> str:
        nota = f" ({self.nota})" if self.nota else ""
        return f"{self.simbolo} {self.operador} {self.umbral:g}  {self.mercado}/{self.plazo}{nota}"

    def rearmada(self, precio: float, banda: float = 0.02) -> bool:
        """Histeresis: para volver a avisar, el precio tiene que alejarse un 2%
        del umbral en sentido contrario. Sin esto, un precio oscilando sobre el
        umbral te manda una alerta por ciclo."""
        margen = self.umbral * banda
        return precio > self.umbral + margen if self.operador == "<" else precio < self.umbral - margen


# --------------------------------------------------------------------------
# Reglas persistidas (las escribe el bot, las lee este job)
# --------------------------------------------------------------------------


def cargar_reglas() -> list[Regla]:
    """Un archivo roto no tumba el job: se loguea y se sigue sin reglas."""
    if not REGLAS_FILE.exists():
        return []
    try:
        return [Regla.desde_dict(d) for d in json.loads(REGLAS_FILE.read_text())]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        log.error("No pude leer %s: %s", REGLAS_FILE, e)
        return []


def guardar_reglas(reglas: list[Regla]) -> None:
    # Atomico: el job puede estar leyendo justo cuando el bot escribe.
    _write_store_path(REGLAS_FILE, [asdict(r) for r in reglas])


def _parse_numero(crudo: str) -> float:
    """Acepta 6000, 6000.5, 6000,5, 6.000 y 6.000,50 (punto como separador de miles)."""
    if "," in crudo:
        crudo = crudo.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", crudo):
        crudo = crudo.replace(".", "")
    return float(crudo)


_PATRON_REGLA = re.compile(r"^\s*([A-Za-z0-9.]{1,12})\s*([<>])\s*([\d.,]+)\s*(.*)$", re.S)


def parsear_regla(texto: str) -> Regla:
    """'GGAL < 6000 [mercado] [plazo] [nota...]'. Mercado y plazo son opcionales,
    en cualquier orden, y por defecto BCBA / t0. Lo que sobra es la nota."""
    m = _PATRON_REGLA.match(texto)
    if not m:
        raise ValueError("Formato: /alerta GGAL < 6000 [BCBA|NYSE|NASDAQ|AMEX] [t0|t1] [nota]")
    simbolo, operador, numero, resto = m.groups()
    try:
        umbral = _parse_numero(numero)
    except ValueError:
        raise ValueError(f"No entiendo el umbral '{numero}'.") from None
    if umbral <= 0:
        raise ValueError("El umbral tiene que ser mayor que cero.")

    mercado, plazo, nota = "BCBA", None, []
    for i, tok in enumerate(resto.split()):
        if tok.upper() in MERCADOS and not nota:
            mercado = tok.upper()
        elif tok.lower() in PLAZOS and not nota:
            plazo = tok.lower()
        else:
            nota = resto.split()[i:]
            break
    return Regla(simbolo.upper(), operador, umbral, mercado, plazo or plazo_default(mercado),
                 " ".join(nota)[:100])


# --------------------------------------------------------------------------
# Tickers seguidos: resumen de apertura/mediodia/cierre + alerta por variacion
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Seguido:
    simbolo: str
    mercado: str = "BCBA"
    plazo: str = "t0"
    paso: float = VARIACION_PCT  # % entre avisos de variacion; 0 = sin alerta de variacion

    @property
    def id(self) -> str:
        return f"{self.simbolo}.{self.mercado}.{self.plazo}"

    @property
    def clave_activo(self) -> tuple[str, str, str]:
        return (self.simbolo, self.mercado, self.plazo)

    @classmethod
    def desde_dict(cls, d: dict) -> "Seguido":
        mercado = str(d.get("mercado", "BCBA"))
        return cls(
            simbolo=str(d["simbolo"]), mercado=mercado,
            plazo=str(d.get("plazo") or plazo_default(mercado)),
            paso=float(d.get("paso", VARIACION_PCT)),
        )

    def describir(self) -> str:
        var = f"aviso cada {self.paso:g}%" if self.paso > 0 else "sin aviso por variacion"
        return f"{self.simbolo}  {self.mercado}/{self.plazo}  ({var})"


def cargar_seguidos() -> list[Seguido]:
    if not SEGUIDOS_FILE.exists():
        return []
    try:
        return [Seguido.desde_dict(d) for d in json.loads(SEGUIDOS_FILE.read_text())]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        log.error("No pude leer %s: %s", SEGUIDOS_FILE, e)
        return []


def guardar_seguidos(seguidos: list[Seguido]) -> None:
    _write_store_path(SEGUIDOS_FILE, [asdict(s) for s in seguidos])


def parsear_seguido(texto: str) -> Seguido:
    """'SPXL [mercado] [plazo] [paso%]', en cualquier orden despues del ticker."""
    toks = texto.split()
    if not toks or not re.fullmatch(r"[A-Za-z0-9.]{1,12}", toks[0]):
        raise ValueError("Formato: /seguir SPXL [BCBA|NYSE|NASDAQ|AMEX] [t0|t1] [3%]")
    mercado, plazo, paso = "BCBA", None, VARIACION_PCT
    for tok in toks[1:]:
        if tok.upper() in MERCADOS:
            mercado = tok.upper()
        elif tok.lower() in PLAZOS:
            plazo = tok.lower()
        else:
            paso = parsear_paso(tok)
    return Seguido(toks[0].upper(), mercado, plazo or plazo_default(mercado), paso)


def parsear_paso(crudo: str) -> float:
    try:
        paso = _parse_numero(crudo.rstrip("%"))
    except ValueError:
        raise ValueError(f"No entiendo '{crudo}'. El escalon de variacion va en %, ej: 3 o 2,5%.") from None
    if not 0 <= paso <= 50:
        raise ValueError("El escalon de variacion tiene que estar entre 0 (apagado) y 50%.")
    return paso


# --------------------------------------------------------------------------


def _leer_estado() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def _guardar_estado(d: dict) -> None:
    _write_store_path(STATE, d)


def en_rueda(mercado: str = "BCBA", ahora: datetime | None = None) -> bool:
    tz, apertura, cierre = HORARIOS[grupo(mercado)]
    local = (ahora or datetime.now(tz)).astimezone(tz)
    return local.weekday() < 5 and apertura <= local.time() <= cierre


def describir_horarios() -> str:
    return "lun a vie, BCBA de 11 a 17 (hora local) y EEUU de 9:30 a 16 (hora de Nueva York)"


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
    cierre_previo: float | None = None
    apertura: float | None = None
    maximo: float | None = None
    minimo: float | None = None

    @property
    def antiguedad_min(self) -> float | None:
        if self.timestamp is None:
            return None
        return (datetime.now(TZ) - self.timestamp).total_seconds() / 60

    @property
    def variacion_pct(self) -> float | None:
        """Contra el cierre previo. Se calcula en vez de usar trade.variation
        para saber exactamente contra que precio se compara."""
        if not self.cierre_previo:
            return None
        return (self.precio - self.cierre_previo) / self.cierre_previo * 100

    def es_de_hoy(self, tz: ZoneInfo) -> bool:
        """Sin timestamp se asume que si. En un feriado el ultimo trade es de
        otro dia: asi se detecta sin calendario de feriados."""
        if self.timestamp is None:
            return True
        return self.timestamp.astimezone(tz).date() == datetime.now(tz).date()

    def linea(self, simbolo: str) -> str:
        """Una linea HTML para resumenes y /precio. simbolo ya validado (A-Z0-9.)."""
        moneda = html.escape(self.moneda or "")
        dp = self.variacion_pct
        icono = "⚪" if dp is None else ("🟢" if dp >= 0 else "🔴")
        var = f" ({dp:+.2f}%)" if dp is not None else ""
        extra = []
        if self.cierre_previo:
            extra.append(f"cierre previo {fmt_num(self.cierre_previo)}")
        if self.minimo and self.maximo:
            extra.append(f"rango {fmt_num(self.minimo)} – {fmt_num(self.maximo)}")
        cola = f"\n    <i>{' · '.join(extra)}</i>" if extra else ""
        return f"{icono} <b>{simbolo}</b>  {fmt_num(self.precio)} {moneda}{var}{cola}"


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
                    cierre_previo=_buscar_ruta(trade, ("previous_close_lot_price",))[0],
                    apertura=_buscar_ruta(trade, ("opening_lot_price",))[0],
                    maximo=_buscar_ruta(trade, ("maximum",))[0],
                    minimo=_buscar_ruta(trade, ("minimum",))[0],
                )
        log.warning("Sin precio en las rutas conocidas. JSON: %s",
                    json.dumps(data, ensure_ascii=False)[:400])
    return None


def chat_destino() -> str | None:
    """TELEGRAM_CHAT_ID si esta; si no, el primer chat de TELEGRAM_ALLOWED_CHAT_IDS.
    Corriendo adentro del bot alcanza con la whitelist que el bot ya exige."""
    explicito = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if explicito:
        return explicito
    permitidos = [x for x in os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x]
    return permitidos[0] if permitidos else None


async def avisar(texto: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), chat_destino()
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


async def cotizar(iol: IOLClient, claves) -> dict[tuple[str, str, str], Cotizacion]:
    """Un activo que falla no tumba al resto: se loguea y queda afuera del dict."""
    cotizaciones: dict[tuple[str, str, str], Cotizacion] = {}
    for clave in sorted(claves):
        simbolo, mercado, plazo = clave
        try:
            cot = extraer_cotizacion(await iol.call("get_asset_quote", QUOTE_ARGS(simbolo, mercado, plazo)))
        except LoginRequerido:
            raise
        except Exception as e:
            log.error("Fallo la consulta de %s: %s", simbolo, e)
            continue
        if cot is None:
            log.error("Sin precio para %s (%s/%s)", simbolo, mercado, plazo)
            continue
        edad = cot.antiguedad_min
        log.info("%s %s/%s = %s %s (hace %s min)", simbolo, mercado, plazo, cot.precio,
                 cot.moneda or "", f"{edad:.0f}" if edad is not None else "?")
        cotizaciones[clave] = cot
    return cotizaciones


def resumenes_pendientes(estado: dict, ahora: datetime) -> list[tuple[str, str, str, str]]:
    """(grupo, nombre, clave de estado, fecha local) de los resumenes cuya hora
    ya paso hoy, dentro de la ventana, y que todavia no se mandaron."""
    pendientes = []
    for g, horarios in RESUMENES.items():
        tz = HORARIOS[g][0]
        local = ahora.astimezone(tz)
        if local.weekday() >= 5:
            continue
        for nombre, hora in horarios:
            inicio = datetime.combine(local.date(), hora, tz)
            clave = f"_resumen:{g}:{nombre}"
            hoy = local.date().isoformat()
            if inicio <= local < inicio + VENTANA_RESUMEN and estado.get(clave) != hoy:
                pendientes.append((g, nombre, clave, hoy))
    return pendientes


def armar_resumen(nombre: str, g: str, seguidos: list[Seguido], cotizaciones: dict) -> str | None:
    """None si ningun ticker opero hoy (feriado): no se manda nada."""
    tz = HORARIOS[g][0]
    lineas, alguno_hoy = [], False
    for s in seguidos:
        cot = cotizaciones.get(s.clave_activo)
        if cot is None:
            lineas.append(f"⚠️ <b>{s.simbolo}</b>  sin cotizacion de IOL")
        elif not cot.es_de_hoy(tz):
            lineas.append(f"⚪ <b>{s.simbolo}</b>  sin operaciones hoy (ultimo {fmt_num(cot.precio)})")
        else:
            alguno_hoy = True
            lineas.append(cot.linea(s.simbolo))
    if not alguno_hoy:
        return None
    hora = datetime.now(TZ).strftime("%H:%M")
    titulo = "BCBA" if g == "BCBA" else "EEUU"
    return f"<b>{nombre} {titulo}</b>\n\n" + "\n".join(lineas) + f"\n\n<i>{hora} hs</i>"


async def ciclo(estricto: bool = True) -> None:
    """Una pasada: reglas por umbral, alertas por variacion y resumenes programados.
    Solo abre sesion con IOL si hay algo que mirar en este momento.

    estricto=True descarta cotizaciones rancias y respeta el horario de cada
    mercado. Se desactiva solo para probar fuera de rueda."""
    reglas, seguidos, estado = cargar_reglas(), cargar_seguidos(), _leer_estado()
    ahora = datetime.now(TZ)

    def abierto(mercado: str) -> bool:
        return not estricto or en_rueda(mercado, ahora)

    pendientes = resumenes_pendientes(estado, ahora) if seguidos else []
    grupos_resumen = {p[0] for p in pendientes}
    a_vigilar = ({r.clave_activo for r in reglas if abierto(r.mercado)}
                 | {s.clave_activo for s in seguidos if s.paso > 0 and abierto(s.mercado)})
    a_resumir = {s.clave_activo for s in seguidos if grupo(s.mercado) in grupos_resumen}
    if not a_vigilar and not a_resumir:
        log.debug("Nada que mirar ahora")
        return

    async with IOLClient() as iol:
        cotizaciones = await cotizar(iol, a_vigilar | a_resumir)

    # Una cotizacion vieja puede disparar una alerta sin que el mercado se haya
    # movido: para alertas solo cuentan las frescas. Los resumenes muestran todo.
    frescas = {}
    for clave in a_vigilar:
        cot = cotizaciones.get(clave)
        if cot is None:
            continue
        edad = cot.antiguedad_min
        if estricto and edad is not None and edad > MAX_ANTIGUEDAD_MIN:
            log.warning("%s: cotizacion de hace %.0f min. No se evalua.", clave[0], edad)
            continue
        frescas[clave] = cot

    # 1) Alertas por umbral
    for r in reglas:
        cot = frescas.get(r.clave_activo)
        if cot is None:
            continue
        precio = cot.precio
        disparada = estado.get(r.id, {}).get("disparada", False)
        if r.se_cumple(precio) and not disparada:
            # parse_mode HTML: el "<" del operador y la nota (texto del usuario)
            # van escapados, o Telegram rechaza el mensaje entero con 400.
            await avisar(
                f"🔔 <b>{html.escape(r.simbolo)}</b> {html.escape(r.operador)} {r.umbral:g}\n"
                f"Precio: <b>{precio:g} {html.escape(cot.moneda or '')}</b> ({r.mercado}/{r.plazo})\n"
                f"{html.escape(r.nota)}"
            )
            estado[r.id] = {"disparada": True, "precio": precio, "at": time.time()}
            log.info("Alerta enviada: %s", r.id)
        elif disparada and r.rearmada(precio):
            estado[r.id] = {"disparada": False, "precio": precio, "at": time.time()}
            log.info("Regla rearmada: %s", r.id)

    # 2) Alertas por variacion contra el cierre previo, por escalones de s.paso:
    #    +3%, +6%, ... avisa una vez por cruce de escalon y se reinicia cada dia.
    for s in seguidos:
        cot = frescas.get(s.clave_activo)
        dp = cot.variacion_pct if cot else None
        if s.paso <= 0 or dp is None:
            continue
        clave = f"_var:{s.id}"
        hoy = datetime.now(HORARIOS[grupo(s.mercado)][0]).date().isoformat()
        previo = estado.get(clave, {})
        anterior = previo.get("escalon", 0) if previo.get("fecha") == hoy else 0
        escalon = int(dp / s.paso)
        estado[clave] = {"fecha": hoy, "escalon": escalon}
        if escalon != anterior and escalon != 0:
            flecha = "📈" if escalon > 0 else "📉"
            await avisar(
                f"{flecha} <b>{s.simbolo} {dp:+.2f}%</b> vs cierre previo\n"
                f"Precio: <b>{fmt_num(cot.precio)} {html.escape(cot.moneda or '')}</b>"
                f" ({s.mercado}/{s.plazo})"
            )
            log.info("Alerta de variacion: %s %+.2f%% (escalon %d)", s.id, dp, escalon)

    # 3) Resumenes programados
    for g, nombre, clave, hoy in pendientes:
        texto = armar_resumen(nombre, g, [s for s in seguidos if grupo(s.mercado) == g], cotizaciones)
        if texto:
            await avisar(texto)
            log.info("Resumen enviado: %s %s", nombre, g)
        else:
            log.info("Resumen %s %s omitido: ningun ticker opero hoy (feriado?)", nombre, g)
        estado[clave] = hoy

    estado.pop(LOGIN_AVISADO, None)  # la sesion abrio: el login esta sano
    # Estado de reglas/seguidos borrados desde Telegram: si se vuelven a crear,
    # arrancan de cero.
    vigentes = {r.id for r in reglas} | {f"_var:{s.id}" for s in seguidos}
    estado = {k: v for k, v in estado.items()
              if k in vigentes or (k.startswith("_") and not k.startswith("_var:"))}
    _guardar_estado(estado)


async def avisar_login_caido() -> None:
    """El bot estuvo semanas roto sin que nadie se enterara. Un aviso por caida,
    no uno por ciclo: se rearma cuando un ciclo vuelve a abrir sesion."""
    estado = _leer_estado()
    if estado.get(LOGIN_AVISADO):
        return
    await avisar("<b>Alertas IOL detenidas</b>\nLas credenciales de IOL vencieron. "
                 "Mandale /login al bot para re-autorizar.")
    estado[LOGIN_AVISADO] = time.time()
    _guardar_estado(estado)


async def loop() -> None:
    log.info("Arranca el loop. Intervalo %ds. Reglas: %d. Tickers seguidos: %d",
             INTERVALO_SEG, len(cargar_reglas()), len(cargar_seguidos()))
    while True:
        try:
            # ciclo() decide segun el horario de cada mercado y no toca la red
            # si no hay nada que mirar.
            await ciclo()
        except LoginRequerido as e:
            log.error("%s", e)
            try:
                await avisar_login_caido()
            except Exception:
                log.exception("No se pudo avisar la caida del login")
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
