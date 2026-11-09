#!/usr/bin/env python3
"""
Adaptador de tools MCP a LangChain.

Reemplaza a langchain-mcp-adapters, que pinnea mcp<2 y no convive con el SDK 2.x
que necesitamos para el OAuth de IOL. Los schemas de IOL son planos (strings con
enums), asi que la conversion es directa.

Toda ejecucion pasa por IOLClient.call(), que revalida contra la allowlist.
"""

import json
import logging
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import Field, create_model

log = logging.getLogger("iol.adapter")

TIPOS = {
    "string": str,
    "number": float,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _modelo_args(nombre: str, schema: dict | None):
    """JSON Schema -> modelo pydantic. Solo tipos planos, que es lo que usa IOL."""
    props = (schema or {}).get("properties", {}) or {}
    requeridos = set((schema or {}).get("required", []) or [])

    campos: dict[str, Any] = {}
    for campo, spec in props.items():
        tipo = TIPOS.get(spec.get("type", "string"), str)
        desc = spec.get("description", "")
        if spec.get("enum"):
            # El modelo necesita ver los valores validos o los inventa.
            desc = (desc + " " if desc else "") + f"Valores validos: {spec['enum']}"
        if campo in requeridos:
            campos[campo] = (tipo, Field(..., description=desc))
        else:
            campos[campo] = (tipo | None, Field(None, description=desc))

    if not campos:
        return None
    return create_model(f"Args_{nombre}", **campos)


def _texto_de_contenido(contenido) -> str:
    """Aplana el content de MCP a texto para el modelo.

    Bloques no textuales (imagen, recurso de UI como el de show_portfolio_treemap)
    se resumen en una linea: su repr puede ser un base64 o un HTML enorme que solo
    gasta contexto, y Telegram no lo puede mostrar igual."""
    partes = []
    for bloque in contenido if isinstance(contenido, list) else [contenido]:
        texto = getattr(bloque, "text", None)
        if texto is not None:
            partes.append(texto)
            continue
        recurso = getattr(bloque, "resource", None)
        texto_recurso = getattr(recurso, "text", None) if recurso is not None else None
        mime = getattr(bloque, "mimeType", None) or getattr(recurso, "mimeType", None)
        if texto_recurso is not None and mime in ("application/json", "text/plain"):
            partes.append(texto_recurso[:8000])
        else:
            tipo = getattr(bloque, "type", type(bloque).__name__)
            partes.append(f"(contenido {tipo} {mime or ''} omitido: no se puede mostrar en texto)".replace("  ", " "))
    return "\n".join(partes) if partes else "(sin contenido)"


def cargar_tools(iol) -> list[StructuredTool]:
    """Convierte las tools ya filtradas por la allowlist del IOLClient."""
    salida: list[StructuredTool] = []

    for t in iol.tools_para_llm():
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
        args_model = _modelo_args(t.name, schema)
        nombre = t.name

        def hacer_ejecutor(nombre_tool: str):
            async def ejecutar(**kwargs) -> str:
                # Los None de campos opcionales no se mandan: el servidor valida
                # con additionalProperties:false y rechaza nulos inesperados.
                args = {k: v for k, v in kwargs.items() if v is not None}
                try:
                    contenido = await iol.call(nombre_tool, args)
                except Exception as e:
                    # El error vuelve al modelo como texto para que lo explique,
                    # en vez de tumbar el grafo entero.
                    log.error("Fallo %s: %s", nombre_tool, e)
                    return f"ERROR al ejecutar {nombre_tool}: {type(e).__name__}: {e}"
                return _texto_de_contenido(contenido)
            return ejecutar

        salida.append(
            StructuredTool(
                name=nombre,
                description=(t.description or "")[:1000],
                args_schema=args_model,
                coroutine=hacer_ejecutor(nombre),
            )
        )

    log.info("Tools convertidas: %d", len(salida))
    return salida
