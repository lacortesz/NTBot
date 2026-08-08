"""
Punto de entrada del bot. Ejecutar este script (no motor_tiempo_real.py
directamente) en la misma máquina donde corre NinjaTrader 8.

    python3 ejecutar_bot.py

Todas las rutas y parámetros reales se configuran en la sección
CONFIGURACIÓN más abajo — es el único lugar del proyecto donde deben
editarse rutas de archivos, cuenta e instrumento.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import pandas as pd

from backtest_engine import SenalEstrategia
from cliente_ninjatrader import ClienteNinjaTrader, ConfiguracionNinjaTrader
from motor_ejecucion_tradovate import MotorEjecucion
from motor_tiempo_real import MotorTiempoReal
from risk_manager_apex import (
    ConfiguracionCuenta,
    GestorRiesgoApex,
    ModuloSizing,
    ParametrosContrato,
    TipoDrawdown,
)

# ======================================================================
# CONFIGURACIÓN — editar esta sección con los valores reales
# ======================================================================

# Carpeta "bot_bridge" que crean ExportadorBarras.cs y ExportadorTiempoReal.cs.
#
# IMPORTANTE: NO usar Path.home() / "Documents" — en Windows en español la
# carpeta real se llama "Documentos", no "Documents". Usar Path.home() /
# "Documents" crea/apunta a una carpeta distinta (inexistente para
# NinjaTrader) sin generar ningún error, por lo que el bot parece
# funcionar (escribe el archivo) pero NinjaTrader nunca lo ve.
#
# Ruta confirmada manualmente por el usuario (ver capturas de las pruebas
# de Nivel 1): la carpeta real está dentro de OneDrive\Documentos, y un
# junction (mklink /J) redirige los bytes físicos a C:\NinjaTrader8Data,
# pero la ruta LÓGICA que hay que usar aquí sigue siendo esta:
CARPETA_BRIDGE = Path.home() / "OneDrive" / "Documentos" / "NinjaTrader 8" / "bot_bridge"
#CARPETA_BRIDGE = Path.home() / "OneDrive" / "Documentos" / "NinjaTrader 8" / "bot_bridge"

# Carpeta "incoming" de NinjaTrader, donde ATI busca los archivos OIF.
# Misma corrección que arriba: usar "Documentos" (español), no "Documents".
#CARPETA_INCOMING_NINJATRADER = Path.home() / "OneDrive" / "Documentos" / "NinjaTrader 8" / "incoming"
CARPETA_INCOMING_NINJATRADER = Path("C:/NinjaTrader8Data/NinjaTrader 8/incoming")

# Nombre de cuenta EXACTO tal como aparece en NinjaTrader (Sim101 en demo;
# el nombre real de cuenta de Apex/Rithmic una vez validado en demo).
NOMBRE_CUENTA = "DEMO8519019"

# Instrumento tal como lo reconoce NinjaTrader (verificar el formato exacto
# en el Instrument Search de NinjaTrader, ej. "MNQ 12-26").
INSTRUMENTO = "MNQ 12-26"

# Parámetros de la cuenta de evaluación/PA — VERIFICAR contra el ToS
# vigente del plan contratado antes de operar con dinero real.
CONFIG_CUENTA_APEX = ConfiguracionCuenta(
    balance_inicial=50_000.0,
    drawdown_maximo=2_500.0,
    tipo_drawdown=TipoDrawdown.EOD,
    daily_loss_limit=1_100.0,
    buffer_seguridad_pct=0.25,
    exigir_stop_loss=True,
    consistencia_pct_maximo=None,  # None durante evaluación; definir al pasar a PA
)

# Parámetros del contrato operado — verificar tick_size y valor por punto
# reales del instrumento antes de operar.
PARAMETROS_CONTRATO = ParametrosContrato(
    valor_punto=2.0,
    contratos_maximo_cuenta=6,
)

# Si el bot arranca REANUDANDO una evaluación/PA ya en curso (no el primer
# día), definir aquí el pico de equity histórico más alto alcanzado hasta
# ahora, visible en el dashboard de RTrader/el broker (columna "Trailing
# Max" o equivalente). Dejar en None si es el primer arranque, sin
# operaciones previas — en ese caso el balance inicial se toma de
# CONFIG_CUENTA_APEX.balance_inicial como hasta ahora.
PICO_EQUITY_HISTORICO: Optional[float] = None

# ======================================================================
# Fin de la sección de configuración — no debería ser necesario editar
# nada por debajo de este punto para ajustar rutas o cuenta.
# ======================================================================


def estrategia_cruce_medias(datos_hasta_ahora: pd.DataFrame) -> Optional[SenalEstrategia]:
    """
    Estrategia de referencia (cruce de medias móviles). Reemplazar por la
    estrategia real ya validada en backtest_engine.py — debe ser
    exactamente la misma función usada en el backtest, para que el
    comportamiento en vivo sea consistente con lo simulado.
    """
    if len(datos_hasta_ahora) < 21:
        return None

    media_rapida = datos_hasta_ahora["close"].rolling(5).mean()
    media_lenta = datos_hasta_ahora["close"].rolling(20).mean()

    cruce_alcista = media_rapida.iloc[-2] <= media_lenta.iloc[-2] and media_rapida.iloc[-1] > media_lenta.iloc[-1]
    cruce_bajista = media_rapida.iloc[-2] >= media_lenta.iloc[-2] and media_rapida.iloc[-1] < media_lenta.iloc[-1]

    if cruce_alcista:
        return SenalEstrategia(lado="compra", stop_loss_puntos=15.0)
    if cruce_bajista:
        return SenalEstrategia(lado="venta", stop_loss_puntos=15.0)
    return None


def main() -> None:
    # Verificación fail-fast: si CARPETA_INCOMING_NINJATRADER no existe ya
    # (creada previamente por NinjaTrader/ATI), NO continuar. Dejar que
    # ConfiguracionNinjaTrader/ClienteNinjaTrader la creen automáticamente
    # con mkdir(parents=True) es justamente lo que causó que las órdenes se
    # escribieran en una carpeta nueva y equivocada sin ningún error visible.
    if not CARPETA_INCOMING_NINJATRADER.exists():
        print(
            f"ERROR: la carpeta configurada no existe:\n  {CARPETA_INCOMING_NINJATRADER}\n"
            f"Esto normalmente significa que la ruta está mal escrita (revisar "
            f"'Documentos' vs 'Documents', mayúsculas, o si NinjaTrader realmente "
            f"crea la carpeta 'incoming' ahí). Corrija CARPETA_INCOMING_NINJATRADER "
            f"en este archivo antes de continuar. No se enviará ninguna orden."
        )
        return

    config_nt = ConfiguracionNinjaTrader(
        account=NOMBRE_CUENTA,
        carpeta_incoming=CARPETA_INCOMING_NINJATRADER,
        archivo_ejecuciones=CARPETA_BRIDGE / "order_events.jsonl",
        archivo_cuenta=CARPETA_BRIDGE / "account_status.jsonl",
    )
    cliente = ClienteNinjaTrader(config_nt)

    try:
        equity_real_actual = cliente.consultar_equity_cuenta()
        print(f"Equity real consultado desde NinjaTrader: {equity_real_actual:.2f}")
    except Exception as error:
        print(f"No se pudo consultar el equity real ({error}). "
              f"Usando balance_inicial de configuración: {CONFIG_CUENTA_APEX.balance_inicial:.2f}")
        equity_real_actual = None

    if equity_real_actual is not None and PICO_EQUITY_HISTORICO is None:
        diferencia = abs(equity_real_actual - CONFIG_CUENTA_APEX.balance_inicial)
        if diferencia > 1.0:
            print(
                f"ADVERTENCIA: el equity real ({equity_real_actual:.2f}) difiere del "
                f"balance_inicial configurado ({CONFIG_CUENTA_APEX.balance_inicial:.2f}). "
                f"Si esto NO es el primer arranque del bot (es decir, ya hubo operaciones "
                f"previas en esta evaluación/PA), defina PICO_EQUITY_HISTORICO con el valor "
                f"exacto visible en el dashboard del broker antes de continuar, o el bot "
                f"subestimará el drawdown ya consumido."
            )

    gestor_riesgo = GestorRiesgoApex(
        CONFIG_CUENTA_APEX,
        equity_inicial_real=equity_real_actual,
        pico_equity_real=PICO_EQUITY_HISTORICO,
    )
    sizing = ModuloSizing(gestor_riesgo=gestor_riesgo, parametros_contrato=PARAMETROS_CONTRATO)
    motor_ejecucion = MotorEjecucion(gestor_riesgo=gestor_riesgo, sizing=sizing, cliente_broker=cliente)

    motor_tiempo_real = MotorTiempoReal(
        motor_ejecucion=motor_ejecucion,
        archivo_market_data=CARPETA_BRIDGE / "market_data.jsonl",
        instrumento=INSTRUMENTO,
        estrategia=estrategia_cruce_medias,
        intervalo_polling_segundos=2.0,
    )

    print(f"Iniciando MotorTiempoReal para {INSTRUMENTO} en cuenta {NOMBRE_CUENTA}...")
    print(f"Leyendo datos de mercado desde: {motor_tiempo_real.lector_mercado.archivo_market_data}")
    print(f"Escribiendo órdenes OIF en: {config_nt.carpeta_incoming}")
    print("Presione Ctrl+C para detener.\n")

    try:
        motor_tiempo_real.ejecutar()
    except KeyboardInterrupt:
        motor_tiempo_real.detener()
        print("\nBot detenido por el usuario.")


if __name__ == "__main__":
    main()