#!/usr/bin/env python3
"""
Vuelca la respuesta cruda de una tool de lectura, para ver la forma real.

    python probe.py get_asset_quote '{"symbol": "GGAL"}'
    python probe.py get_portfolio
"""

import asyncio
import json
import logging
import sys

from iol_client import IOLClient

logging.basicConfig(level=logging.WARNING)


async def main() -> None:
    nombre = sys.argv[1] if len(sys.argv) > 1 else "get_asset_quote"
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}

    async with IOLClient() as iol:
        # Schema declarado: dice que parametros espera de verdad
        for t in iol.tools_para_llm():
            if t.name == nombre:
                esquema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
                print("SCHEMA DECLARADO:")
                print(json.dumps(esquema, indent=2, ensure_ascii=False))
                break

        print(f"\nLLAMANDO {nombre}({args})\n")
        contenido = await iol.call(nombre, args)

        print(f"TIPO   : {type(contenido)}")
        print(f"ES LISTA: {isinstance(contenido, list)}")
        if isinstance(contenido, list):
            print(f"BLOQUES: {len(contenido)}")
            for i, b in enumerate(contenido):
                print(f"\n--- bloque {i} ---")
                print(f"tipo python : {type(b)}")
                print(f"atributos   : {[a for a in dir(b) if not a.startswith('_')][:20]}")
                texto = getattr(b, "text", None)
                if texto is not None:
                    print(f"len(text)   : {len(texto)}")
                    print("text (500 primeros chars):")
                    print(texto[:500])
                else:
                    print("sin atributo .text -- repr:")
                    print(repr(b)[:500])
        else:
            print(repr(contenido)[:1000])


if __name__ == "__main__":
    asyncio.run(main())
