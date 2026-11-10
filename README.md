# bot-mcp-iol

Bot de Telegram para consultar una cuenta de inversión en **IOL (InvertirOnline)** en lenguaje natural, sobre el servidor MCP oficial de IOL (`https://mcp.invertironline.com`). Incluye además un job determinista que, para los tickers que elijas, manda **resúmenes de apertura, mediodía y cierre**, avisa por **variación** contra el cierre previo y por **umbral** de precio. Absorbe lo que antes hacía el bot aparte `spxl-tlgr-bot`, pero con cualquier ticker de BCBA o EEUU y con IOL como única fuente de datos.

El proyecto es **solo lectura**: el agente puede ver cartera, saldos, cotizaciones, etc., pero no tiene ninguna herramienta para comprar, vender ni modificar nada.

## Componentes

| Archivo | Qué hace |
|---|---|
| `agente.py` | Bot conversacional de Telegram. Usa un agente ReAct de LangGraph con Claude (Anthropic) y las tools de lectura del MCP de IOL. |
| `alertas.py` | Job determinista (sin LLM) que cada 5 minutos, durante la rueda de cada mercado, evalúa las alertas por umbral (`/alerta`) y por variación de los tickers seguidos (`/seguir`), y manda los resúmenes programados. Corre adentro del bot como tarea de fondo. |
| `iol_oauth.py` | Flow OAuth contra el MCP de IOL (registro dinámico de cliente + authorization code con PKCE, callback pegado a mano), persistencia de tokens y renovación. |
| `iol_client.py` | Cliente MCP con **allowlist** de tools y reconexión con reintentos. Es el único punto por donde pasan las llamadas al servidor. |
| `iol_langchain.py` | Adaptador propio de tools MCP → `StructuredTool` de LangChain (reemplaza a `langchain-mcp-adapters`, que no es compatible con `mcp` 2.x). |
| `probe.py` | Utilidad de desarrollo: imprime el schema declarado y la respuesta cruda de una tool. |

```
Telegram ──► agente.py ──► LangGraph + Claude
                               │
                               ▼
                        iol_langchain.py
                               │
alertas.py ─────────────► iol_client.py  (allowlist + reintentos)
                               │
                               ▼
                         iol_oauth.py  (OAuth, tokens en creds.json)
                               │
                               ▼
                   mcp.invertironline.com
```

## Decisiones de diseño

- **Allowlist local de tools.** La lista que devuelve el servidor (`list_tools`) se trata como contenido no confiable: solo se cargan las tools definidas en `iol_client.LECTURA`, y `IOLClient.call()` vuelve a validar cada llamada. Las tools que el servidor expone y no están en la lista se descartan y se loguean.
- **Las descripciones de las tools son datos, no instrucciones.** El system prompt del agente lo dice explícitamente, como defensa contra prompt injection desde el servidor.
- **Una sesión MCP por mensaje.** El access token dura ~15 minutos y el provider del SDK no renueva desde el token persistido. Antes de cada sesión se hace un *pre-flight* (`ensure_fresh_token`) que renueva si hace falta. Cuesta ~1 s de latencia, pero el bot no se cae por inactividad.
- **Refresh tokens rotativos.** El token de refresco es de un solo uso, así que las escrituras de `creds.json` son atómicas (temporal + `fsync` + `rename`), con permisos `600` y un lock de archivo para que no haya dos renovaciones en paralelo.
- **Callback HTTPS pegado a mano.** IOL rechaza el `redirect_uri` loopback (`http://127.0.0.1`) con 403. El `redirect_uri` es una URL HTTPS de un dominio propio (`IOL_REDIRECT_URI`) que no le habla al bot: el usuario copia la URL a la que lo llevó IOL y la pega. El `code_verifier` de PKCE y el `state` viven solo en memoria del proceso que inició el login, y la autorización pendiente vence a los 10 minutos. Así el contenedor no expone ningún puerto.
- **Whitelist de chats.** El bot solo responde a los `chat_id` de `TELEGRAM_ALLOWED_CHAT_IDS`. Si la variable está vacía, no arranca.
- **Horario por mercado.** BCBA se evalúa de 11 a 17 hora local y NYSE/NASDAQ/AMEX de 9:30 a 16 hora de Nueva York, cada uno en su zona horaria, así que el cambio de horario de EEUU no se toca a mano. No hay calendario de feriados: un ticker cuyo último trade no es de hoy aparece como "sin operaciones hoy", y si ninguno operó el resumen no se manda.
- **Alertas con histéresis.** Una regla disparada se rearma recién cuando el precio se aleja un 2 % del umbral en sentido contrario, para no mandar una alerta por ciclo si el precio oscila. También se descartan cotizaciones de más de 20 minutos durante la rueda.

## Requisitos

- Python 3.12
- Una cuenta de IOL con acceso al MCP
- Una API key de Anthropic
- Un bot de Telegram (token de [@BotFather](https://t.me/BotFather)) y tu `chat_id`

Las versiones de `requirements.txt` están fijadas a propósito: el SDK de `mcp` cambió su API varias veces durante el desarrollo. No las actualices sin probar.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Autenticación con IOL

Desde Telegram (lo normal, también con el bot ya desplegado):

1. Mandale `/login` al bot. Te responde con el link de IOL.
2. Logueate y, al autorizar, elegí el scope de **SOLO LECTURA**.
3. IOL te lleva a `https://pgaseguros.com/iol/callback?code=...&state=...` (o al `IOL_REDIRECT_URI` que configures). Copiá la URL completa de la barra de direcciones y pegásela al bot, sola o con `/code` adelante.
4. El bot canjea el código, guarda las credenciales y confirma cuántas tools quedaron habilitadas.

Desde la terminal, el flujo es el mismo:

```bash
python iol_oauth.py login     # imprime el link y te pide que pegues la URL de vuelta
python iol_oauth.py status    # estado local del token (sin tocar la red)
python iol_oauth.py tools     # lista las tools autorizadas
python iol_oauth.py refresh   # fuerza una renovación y reporta si el token rotó
```

Las credenciales quedan en `~/.config/iol-mcp/creds.json`, o en la ruta indicada por `IOL_TOKEN_FILE`. **Nunca las commitees** (ya están en `.gitignore` y `.dockerignore`).

## Variables de entorno

| Variable | Usada por | Descripción |
|---|---|---|
| `ANTHROPIC_API_KEY` | `agente.py` | API key de Anthropic. |
| `TELEGRAM_BOT_TOKEN` | `agente.py`, `alertas.py` | Token del bot de Telegram. |
| `TELEGRAM_ALLOWED_CHAT_IDS` | `agente.py` | `chat_id` autorizados, separados por coma. |
| `TELEGRAM_CHAT_ID` | `alertas.py` | Chat al que se mandan las alertas. Opcional: si falta, se usa el primero de `TELEGRAM_ALLOWED_CHAT_IDS`. |
| `ALERTAS_EN_BOT` | `agente.py` | `0` apaga el loop de alertas adentro del bot (solo si corrés `alertas.py` en otro contenedor). Por defecto, prendido. |
| `MODELO` | `agente.py` | Modelo de Claude (por defecto `claude-sonnet-4-6`). |
| `IOL_TOKEN_FILE` | todos | Ruta de `creds.json` (por defecto `~/.config/iol-mcp/creds.json`). |
| `IOL_REDIRECT_URI` | `iol_oauth.py` | `redirect_uri` del OAuth (por defecto `https://pgaseguros.com/iol/callback`). Tiene que ser HTTPS. |
| `IOL_ALERTAS_REGLAS` | `agente.py`, `alertas.py` | Ruta de las reglas de alertas (por defecto, `alertas_reglas.json` al lado de `creds.json`). |
| `IOL_SEGUIDOS` | `agente.py`, `alertas.py` | Ruta de los tickers seguidos (por defecto, `seguidos.json` al lado de `creds.json`). |
| `VARIACION_PCT` | `agente.py`, `alertas.py` | Escalón por defecto de la alerta por variación, en % (por defecto `3`). Cada ticker lo puede cambiar con `/variacion`. |
| `IOL_ALERTAS_STATE` | `alertas.py` | Ruta del estado de alertas (por defecto, `alertas_state.json` al lado de `creds.json`). |

## Uso

### Bot conversacional

```bash
python agente.py                              # levanta el bot (polling)
python agente.py cli "a cuanto esta GGAL"     # prueba sin Telegram
```

Comandos del bot: `/start` (ayuda), `/reset` (borra el historial del chat), `/seguir`, `/seguidos`, `/variacion`, `/precio` y `/dejar` (seguimiento de tickers), `/alerta`, `/alertas` y `/borrar` (alertas de precio, ver abajo), `/login` y `/code` (re-autorización con IOL, ver arriba). Si las credenciales no sirven, el bot lo dice y pide `/login`, en lugar de colgarse. Cualquier otro mensaje de texto se responde con el agente; se guardan los últimos 12 mensajes por chat.

Ejemplos: *"cómo viene mi cartera"*, *"saldo disponible"*, *"histórico de GGAL del último mes"*, *"tasas de caución"*.

### Seguimiento de tickers

```
/seguir SPXL AMEX                 # mercado y plazo opcionales: BCBA/t0 por defecto, t1 para EEUU
/seguir GGAL 2,5%                 # con escalón de variación propio
/seguidos                         # lista
/variacion SPXL 5                 # avisar cada 5% (0 apaga la alerta por variación)
/precio                           # cotización de todos los seguidos, ya (sin LLM)
/precio SPXL                      # solo uno
/dejar SPXL
```

Por cada ticker seguido el bot manda:

- **Resúmenes**: apertura, mediodía y cierre de su mercado. BCBA a las 11:05, 14:00 y 17:05 hora local; EEUU a las 9:35, 12:30 y 16:05 hora de Nueva York (en Argentina, 11:35 / 14:30 / 18:05 de noviembre a marzo y una hora antes el resto del año). Un mensaje por mercado con todos sus tickers. Si el bot estuvo caído, el resumen se manda igual mientras no hayan pasado 45 minutos.
- **Alerta por variación**: cada vez que la variación contra el cierre previo cruza un escalón (±3 %, ±6 %, …), una sola vez por cruce. Se reinicia cada día.

Para las **alertas por umbral** (lo que en `spxl-tlgr-bot` era `/alta` y `/baja`) se usa `/alerta`, ver abajo: `/alerta SPXL > 280 AMEX`.

SPXL y otros ETF de NYSE Arca están en IOL como `AMEX` y solo en plazo `t1` (en `NYSE` dan `asset_not_found`). Antes de guardar un ticker el bot lo cotiza, así que un mercado equivocado se detecta en el momento.

### Alertas de precio

Las reglas se manejan desde Telegram, con el mismo bot:

```
/alerta GGAL < 6000                       # BCBA y t0 por defecto
/alerta GGAL < 6.000,50 zona de compra    # lo que sigue al umbral es una nota
/alerta AAPL > 200 NASDAQ t1              # mercado y plazo opcionales
/alertas                                  # lista numerada, marca las disparadas
/borrar 2                                 # borra la regla 2
/borrar GGAL                              # borra todas las reglas de GGAL
```

- `mercado`: `BCBA`, `NYSE`, `NASDAQ` o `AMEX` (un CEDEAR va en `BCBA`)
- `plazo`: `t0` (contado inmediato) o `t1` (24 h). Por defecto `t0` en BCBA y `t1` en EEUU, que es el único plazo que IOL publica para esos mercados.
- El umbral acepta `6000`, `6000.5`, `6000,5`, `6.000` y `6.000,50`.

Antes de guardar una regla, el bot consulta la cotización: si IOL no devuelve precio (ticker o mercado equivocado), no la guarda; si la guarda, muestra el precio actual y la moneda. Las reglas se guardan en `alertas_reglas.json`, al lado de `creds.json`, y `alertas.py` las relee en cada ciclo, así que no hace falta reiniciar nada. Son configuración, no una tool del agente: el LLM no puede crearlas ni borrarlas.

```bash
python alertas.py          # loop suelto (normalmente lo arranca el bot): cada 5 min, en la rueda de cada mercado
python alertas.py once     # un solo ciclo (útil desde cron)
python alertas.py test     # un ciclo aceptando cotizaciones viejas, para probar fuera de rueda
```

El estado de las alertas se guarda en `alertas_state.json`, al lado de `creds.json` (en Docker, en el volumen `/data`). Si las credenciales de IOL se caen, el job avisa por Telegram una sola vez y vuelve a armar el aviso cuando el login se recupera.

### Herramientas de desarrollo

```bash
python iol_client.py                                  # demo: cartera + una cotización
python iol_client.py audit                            # compara las tools del servidor con la allowlist
python probe.py get_asset_quote '{"symbol":"GGAL","market":"BCBA","term":"t0"}'
```

## Docker

La imagen corre como usuario sin privilegios (uid `10001`), con zona horaria `America/Argentina/Cordoba`, y espera las credenciales en un volumen montado en `/data` (`IOL_TOKEN_FILE=/data/creds.json`).

`creds.json` **no se copia a la imagen**: el refresh token rota en cada renovación, y si quedara dentro de la imagen, un redeploy restauraría un token que IOL ya invalidó.

```bash
docker build -t bot-mcp-iol .

# El volumen tiene que ser escribible por el uid 10001. El login se hace después,
# con /login desde Telegram: no hace falta copiar creds.json.
mkdir -p data && sudo chown 10001:10001 data

docker run -d --name iol-bot \
  -v "$PWD/data:/data" \
  -e ANTHROPIC_API_KEY=... \
  -e TELEGRAM_BOT_TOKEN=... \
  -e TELEGRAM_ALLOWED_CHAT_IDS=123456789 \
  bot-mcp-iol
```

Las alertas corren adentro del mismo contenedor que el bot: no hace falta un segundo contenedor ni variables extra.

## Próximos pasos

En `iol_client.py` ya están listadas las tools de validación (`validate_order`, `validate_caucion`, etc.) para una etapa futura con confirmación por botón en Telegram. La idea es que la ejecución de órdenes nunca sea una tool que el LLM pueda llamar, sino que dependa del callback del botón que toca el usuario.

## Aviso

Proyecto personal, sin relación con InvertirOnline. El agente no da recomendaciones de inversión: solo muestra datos.
