# Desk de trading v1: pares de ETFs en Alpaca

Primera versión funcional del desk descrito en `trading-desk.prompt`: **busca precios descuadrados
(pares rotos), los prueba como un quant y solo opera lo que sobrevive a todas las comprobaciones**.
Primero en paper; el dinero real está bloqueado hasta que tú escribas `go live`.

> Estado actual: el código funciona y tiene tests. **Todavía no se ha probado con datos reales**,
> así que hoy no hay ninguna estrategia `[ACCEPTED]`. Lo esperable es que muchas ideas mueran
> en el verificador. Para eso está.

## Qué hace

| Rol del prompt | Módulo | Única tarea | Línea que nunca cruza |
|---|---|---|---|
| Data engineer | `desk/data.py` | Trae barras diarias ajustadas y marca huecos | No rellena ni inventa precios; si el feed está viejo, no se opera |
| Quant | `desk/strategy.py` | Una idea → una regla (z-score del spread) | En la barra N solo usa datos ≤ N |
| Backtester | `desk/backtest.py` | Prueba la regla con todos los costes | Decide en N, ejecuta en la apertura de N+1 |
| Risk analyst + risk layer | `desk/risk.py` | Script sin IA con la última palabra | No se puede saltar; el backtest y el modo real usan el mismo |
| Verificador | `desk/research.py:verify` | Re-ejecuta, busca *look-ahead*, comprueba costes, split y t-stat | Solo dictamina, nunca toca código |
| Tú / jefe de research | `desk/reports.py` | Mensaje diario y semanal | Nada pasa a real sin tu `go live` |

### La idea v1: pares rotos de ETFs
- Spread = log(A) − β·log(B), con β por regresión en una ventana móvil.
- Si |z| ≥ 2: se vende lo caro y se compra lo barato, neutral en dólares según β.
- Salida cuando |z| ≤ 0,5. Stop en |z| ≥ 4 o a los 20 días.
- Universo (`desk/config.py:PAIRS`): EWA/EWC, GLD/GDX, XLE/XOP, QQQ/XLK. Cada par lleva escrito
  **quién paga al otro lado** y **qué haría desaparecer el edge**.
- Las órdenes se envían antes de la apertura como **OPG** (subasta de apertura). Así se ejecuta
  justo al precio que asume el backtest (apertura de N+1), y luego se mide el slippage real contra él.

### Reglas de investigación (del prompt)
- Neto = bruto − 10 bps por lado y pata − préstamo de cortos (0,5 % anual, **estimación**).
- Los parámetros se ajustan en el primer 70 % de los datos, se prueban **una vez** en el 30 % final y,
  si fallan, mueren: no se retocan.
- Para `[ACCEPTED]` hace falta t-stat > 3 **y** ≥ 100 operaciones **fuera de muestra**.
- `research/ledger.jsonl` acumula cuántas ideas se han probado, y ese número sale arriba en cada informe.
- Tamaño = equity × 0,5 % ÷ distancia al stop (que crece con la volatilidad del spread, así que el
  tamaño baja cuando sube la volatilidad), con tope de ¼ de Kelly calculado en train. Si la
  expectativa no es positiva, el tamaño es cero.

### Límites de riesgo (defaults del prompt, configurables en `.env`)
0,5 % de riesgo por operación · máx. 3 posiciones · dos pares del mismo *cluster* cuentan como una
sola apuesta · sin entradas nuevas tras −2 % en el día · estrategia parada si el drawdown supera
1,5× el peor del backtest · fichero `KILL` = cero entradas · si el feed se cae o hay descuadre con
el broker, no se opera y se avisa.

## Puesta en marcha

```bash
cd alpaca_bot
pip install -r requirements.txt
cp .env.example .env        # pega tus claves PAPER de Alpaca
python -m pytest            # 13 tests: look-ahead, costes, riesgo, bloqueo de real, conciliación
python -m desk demo         # pipeline completo con datos SINTÉTICOS (solo prueba la fontanería)
python -m desk research     # datos reales de Alpaca -> ajuste 70 % -> test 30 % -> verificador
python -m desk run --dry-run  # ciclo diario sin enviar órdenes
python -m desk run          # ciclo diario en paper (solo opera si hay estrategia ACCEPTED)
python -m desk weekly       # domingo: real vs backtest + slippage medio
```

Para probar el circuito de órdenes en paper con una estrategia **no** verificada, pon
`ALLOW_UNVERIFIED_PAPER=true`. Con dinero real esa opción no funciona nunca.

### Ejecución desatendida (VPS con cron)
El bot no puede vivir en esta sesión de Claude, que es efímera: necesita una máquina siempre
encendida (un VPS de ~5 €/mes basta). Crea antes la carpeta `logs/`. Crontab:

```cron
CRON_TZ=America/New_York
45 8 * * 1-5  cd /opt/desk/alpaca_bot && /usr/bin/python3 -m desk run    >> logs/run.log 2>&1
0 18 * * 0    cd /opt/desk/alpaca_bot && /usr/bin/python3 -m desk weekly >> logs/weekly.log 2>&1
```
Si `run` no puede operar (fuera de la ventana de apertura, sin estrategia aceptada, feed caído…),
lo dice en el informe y no hace nada. Ejecutarlo dos veces el mismo día no duplica órdenes,
porque los `client_order_id` son deterministas.

### Seguridad
- Las claves solo se leen de `.env` (que está en `.gitignore`) y nunca se escriben en logs ni informes.
- Usa claves **paper** hasta el `go live`. Para real, comprueba en Alpaca que las claves de la
  Trading API no puedan mover fondos (*a verificar en su documentación*) y no las compartas con
  ningún agente.

## Escalera hacia el dinero real (del prompt)
1. `research` con datos reales → solo seguimos si sale `[ACCEPTED]`.
2. 2 semanas en paper, con informe diario y semanal.
3. Real al 10 % del tamaño, comparando cada fill con el precio que quería la señal.
4. Escalar solo si los resultados reales están dentro del rango del backtest.

## Limitaciones conocidas (por qué esto podría fallar)
- **Sesgo de supervivencia:** elegí ETFs que existen hoy. El prompt pide incluir los deslistados, y
  eso requiere una fuente de datos *survivorship-free* (ver QuantConnect/Norgate más abajo).
- **Pocas operaciones:** con 4 pares en diario, el 30 % de test puede no llegar a 100 operaciones.
  El verificador rechazará aunque la idea sea buena. Solución honesta: más pares con vínculo
  económico, no bajar la barra.
- **Coste del préstamo** y disponibilidad para cortos: se estiman; en real se consulta `easy_to_borrow`.
- **Regla PDT y margen:** con < 25.000 $ conviene no cerrar el mismo día; la estrategia es diaria y
  mantiene días, así que no debería tocar la PDT.

---

## Alternativas a Alpaca

### Para cripto
Alpaca solo ofrece cripto **spot y en largo**. Las ideas del prompt de **funding** y **basis**
necesitan perpetuos o futuros, y Alpaca no los tiene.

| Opción | Qué es | A favor | En contra |
|---|---|---|---|
| **CCXT + este desk** | Librería Python que unifica más de 100 exchanges | Reutilizamos el risk layer y el verificador; datos de funding y basis | Hay que elegir un exchange con derivados disponible para residentes en España (MiCA/MiFID, *verificar estado actual*) |
| **Freqtrade** | Bot open source (Python) sobre CCXT | Backtesting, dry-run, Telegram y futuros listos | Pensado para indicadores y patrones; para funding/basis hay que forzarlo |
| **Hummingbot** | Open source para market making y arbitraje entre exchanges | Bueno para descuadres entre exchanges | Más complejo; edges muy competidos |
| **NautilusTrader** | Motor profesional: el mismo código para backtest y real | Muy robusto; adaptadores para Binance, Bybit, OKX, IB | Curva de aprendizaje alta |
| **Futuros CME vía Interactive Brokers** | Futuros micro de BTC/ETH regulados | La vía más regulada para basis | El basis CME suele ser pequeño tras costes; margen alto |
| *DEX de perpetuos (p. ej. Hyperliquid)* | Perpetuos on-chain | Datos de funding muy ricos | **No lo recomiendo al empezar:** riesgo de contraparte y regulatorio |

### Para ETFs
| Opción | Qué es | A favor | En contra |
|---|---|---|---|
| **Interactive Brokers (IBKR)** | Broker global, entidad UE en Irlanda | Regulado en la UE, API madura (`ib_async`), paper, acciones + futuros + opciones | Como cliente minorista en la UE, PRIIPs/KID impide comprar la mayoría de ETFs domiciliados en EE. UU. → hay que usar **UCITS** (menos líquidos) |
| **QuantConnect (LEAN)** | Plataforma y motor open source de backtest + real | Datos **con deslistados** (cumple el prompt), un solo código para ETFs y cripto, conecta con IBKR, Alpaca, Binance, Kraken, Bybit, Coinbase… | De pago para datos/cloud; o self-host de LEAN con tus datos |
| **Saxo OpenAPI** | Broker europeo con API REST | Disponible en España, buena regulación | API más pesada; costes más altos |
| *Norgate Data* | Datos de acciones y ETFs sin sesgo de supervivencia | Ideal para el backtester | Solo datos, no ejecuta |

**Recomendación (estimación, a validar con el paper trading):**
- **Ahora:** quedarnos con Alpaca para la v1 de pares de ETFs de EE. UU.
- **Si el desk se queda corto:** QuantConnect/LEAN + IBKR para ETFs (y futuros CME), y CCXT con
  un exchange de derivados regulado en la UE si queremos funding/basis en cripto.

Antes de operar en real, consulta la fiscalidad española con un asesor (retenciones en EE. UU.
vía W-8BEN, modelos 720/721 por activos en el extranjero).
