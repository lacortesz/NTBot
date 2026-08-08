"""
Módulo de backtesting para el bot de trading algorítmico de futuros.

Principio de diseño central: este backtester NO reimplementa la lógica
de riesgo. Reutiliza directamente GestorRiesgoApex y ModuloSizing (los
mismos objetos que usará el motor de ejecución en producción) para que
la simulación de trailing drawdown, Daily Loss Limit y sizing sea
idéntica a la que aplicará el bot real. Si la lógica de riesgo se
reimplementara por separado aquí, un backtest "exitoso" podría no
reflejar el comportamiento real del bot frente a las reglas de Apex.

LIMITACIONES DE ESTE MOTOR (leer antes de interpretar resultados):
- Resolución de una barra (OHLC): dentro de una misma barra no se puede
  determinar el orden exacto en que se tocaron high/low. Se asume el
  escenario más desfavorable para el stop-loss (se prioriza el cierre
  de la posición si el stop pudo haberse tocado).
- La entrada se ejecuta al precio de apertura de la barra siguiente a la
  señal, para evitar look-ahead bias. Esto no elimina el look-ahead si
  la función de estrategia recibe datos futuros por error del usuario.
- No modela profundidad de mercado ni slippage variable por liquidez;
  el slippage se aplica como un valor fijo en puntos, configurable.
- Los resultados de este módulo son una ESTIMACIÓN bajo los supuestos
  anteriores. NO representan el rendimiento que el bot tendrá en una
  cuenta real ni garantizan que se supere la evaluación de Apex.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

import pandas as pd

from risk_manager_apex import (
    ConfiguracionCuenta,
    GestorRiesgoApex,
    ModuloSizing,
    ParametrosContrato,
    EstadoCuenta,
)


@dataclass
class SenalEstrategia:
    """Señal producida por la función de estrategia del usuario."""

    lado: str                  # "compra" o "venta"
    stop_loss_puntos: float    # Distancia del stop-loss en puntos, siempre positiva


@dataclass
class OperacionCerrada:
    """Registro de una operación completada durante el backtest."""

    momento_entrada: datetime
    momento_salida: datetime
    lado: str
    contratos: int
    precio_entrada: float
    precio_salida: float
    motivo_salida: str  # "stop_loss" o "señal_estrategia"
    profit_neto: float


@dataclass
class ReporteBacktest:
    """Resumen de resultados del backtest. Ver disclaimers del módulo."""

    operaciones: list[OperacionCerrada] = field(default_factory=list)
    curva_equity: list[tuple[datetime, float]] = field(default_factory=list)
    equity_final: float = 0.0
    profit_total: float = 0.0
    max_drawdown_observado: float = 0.0
    trades_totales: int = 0
    trades_ganadoras: int = 0
    trades_perdedoras: int = 0
    win_rate: float = 0.0
    profit_factor: Optional[float] = None
    cuenta_incumplida: bool = False
    momento_incumplimiento: Optional[datetime] = None
    consistencia_ok: bool = True
    motivo_consistencia: str = ""

    def resumen(self) -> str:
        """Genera un resumen legible del reporte."""
        lineas = [
            "=== REPORTE DE BACKTEST (resultado simulado, no de producción) ===",
            f"Operaciones totales: {self.trades_totales}",
            f"Ganadoras / Perdedoras: {self.trades_ganadoras} / {self.trades_perdedoras}",
            f"Win rate: {self.win_rate:.1%}",
            f"Profit total simulado: {self.profit_total:.2f}",
            f"Profit factor: {self.profit_factor if self.profit_factor is not None else 'N/D'}",
            f"Máximo drawdown observado en la simulación: {self.max_drawdown_observado:.2f}",
            f"Equity final simulado: {self.equity_final:.2f}",
            f"¿Cuenta incumplida durante la simulación?: {self.cuenta_incumplida}",
        ]
        if self.cuenta_incumplida:
            lineas.append(f"Momento de incumplimiento: {self.momento_incumplimiento}")
        lineas.append(f"¿Cumple regla de consistencia (si aplica)?: {self.consistencia_ok} — {self.motivo_consistencia}")
        return "\n".join(lineas)


class MotorBacktest:
    """
    Ejecuta una estrategia sobre datos históricos OHLC, reutilizando el
    gestor de riesgo y el módulo de sizing reales.

    La función de estrategia recibe únicamente los datos disponibles
    HASTA la barra actual (sin acceso a futuro) y debe retornar una
    SenalEstrategia o None.
    """

    def __init__(
        self,
        datos: pd.DataFrame,
        config_cuenta: ConfiguracionCuenta,
        parametros_contrato: ParametrosContrato,
        estrategia: Callable[[pd.DataFrame], Optional[SenalEstrategia]],
        fraccion_riesgo_por_operacion: float = 0.30,
        comision_por_contrato: float = 0.0,
        slippage_puntos: float = 0.0,
    ) -> None:
        """
        datos: DataFrame con columnas ['timestamp', 'open', 'high', 'low', 'close'],
               ordenado ascendentemente por timestamp, sin huecos no controlados.
        """
        columnas_requeridas = {"timestamp", "open", "high", "low", "close"}
        if not columnas_requeridas.issubset(datos.columns):
            faltantes = columnas_requeridas - set(datos.columns)
            raise ValueError(f"Faltan columnas requeridas en 'datos': {faltantes}")

        self.datos = datos.reset_index(drop=True)
        self.gestor_riesgo = GestorRiesgoApex(config_cuenta)
        self.sizing = ModuloSizing(
            gestor_riesgo=self.gestor_riesgo,
            parametros_contrato=parametros_contrato,
            fraccion_riesgo_por_operacion=fraccion_riesgo_por_operacion,
        )
        self.estrategia = estrategia
        self.comision_por_contrato = comision_por_contrato
        self.slippage_puntos = slippage_puntos
        self.valor_punto = parametros_contrato.valor_punto

    def ejecutar(self) -> ReporteBacktest:
        """Ejecuta la simulación completa y devuelve el reporte de resultados."""
        reporte = ReporteBacktest()
        pico_equity_simulacion = self.gestor_riesgo.equity_actual
        max_drawdown_observado = 0.0

        posicion_abierta: Optional[dict] = None
        fecha_dia_anterior = None

        total_filas = len(self.datos)

        for i in range(total_filas):
            fila = self.datos.iloc[i]
            momento_actual = fila["timestamp"]
            fecha_actual = momento_actual.date() if hasattr(momento_actual, "date") else momento_actual

            # --- Cierre de sesión: recalcular umbral EOD si cambia el día ---
            if fecha_dia_anterior is not None and fecha_actual != fecha_dia_anterior:
                self.gestor_riesgo.actualizar_cierre_dia(momento_actual)
            fecha_dia_anterior = fecha_actual

            # --- 1. Gestionar posición abierta: revisar stop-loss ---
            if posicion_abierta is not None:
                stop_tocado = self._verificar_stop(posicion_abierta, fila)
                if stop_tocado:
                    operacion = self._cerrar_posicion(
                        posicion_abierta, momento_actual, posicion_abierta["precio_stop"], "stop_loss"
                    )
                    reporte.operaciones.append(operacion)
                    self.gestor_riesgo.registrar_equity(self.gestor_riesgo.equity_actual, momento_actual)
                    posicion_abierta = None

            # --- 2. Si no hay posición abierta, consultar estrategia ---
            if posicion_abierta is None:
                puede_operar, _motivo = self.gestor_riesgo.puede_operar(momento_actual)
                if puede_operar and i + 1 < total_filas:
                    datos_disponibles = self.datos.iloc[: i + 1]
                    senal = self.estrategia(datos_disponibles)

                    if senal is not None:
                        barra_entrada = self.datos.iloc[i + 1]
                        precio_entrada = self._aplicar_slippage(
                            barra_entrada["open"], senal.lado, es_entrada=True
                        )

                        orden = self.sizing.construir_orden(
                            instrumento="SIMULADO",
                            lado=senal.lado,
                            precio_entrada=precio_entrada,
                            stop_loss_puntos=senal.stop_loss_puntos,
                            momento=barra_entrada["timestamp"],
                        )

                        if orden is not None:
                            valida, _motivo_validacion = self.gestor_riesgo.validar_orden(orden)
                            if valida:
                                posicion_abierta = {
                                    "lado": orden.lado,
                                    "contratos": orden.cantidad_contratos,
                                    "precio_entrada": precio_entrada,
                                    "precio_stop": orden.precio_stop_loss,
                                    "momento_entrada": barra_entrada["timestamp"],
                                }

            # --- 3. Registrar curva de equity y drawdown observado ---
            equity_actual = self.gestor_riesgo.equity_actual
            reporte.curva_equity.append((momento_actual, equity_actual))

            if equity_actual > pico_equity_simulacion:
                pico_equity_simulacion = equity_actual
            drawdown_actual = pico_equity_simulacion - equity_actual
            max_drawdown_observado = max(max_drawdown_observado, drawdown_actual)

            if self.gestor_riesgo.estado == EstadoCuenta.CERRADA_BREACH:
                reporte.cuenta_incumplida = True
                reporte.momento_incumplimiento = momento_actual
                break

        # --- Cierre de posición abierta remanente al final de los datos ---
        if posicion_abierta is not None and not reporte.cuenta_incumplida:
            ultima_fila = self.datos.iloc[len(reporte.curva_equity) - 1]
            operacion = self._cerrar_posicion(
                posicion_abierta,
                ultima_fila["timestamp"],
                ultima_fila["close"],
                "fin_de_datos",
            )
            reporte.operaciones.append(operacion)

        self._calcular_metricas(reporte, max_drawdown_observado)
        return reporte

    # ------------------------------------------------------------------
    # Métodos auxiliares
    # ------------------------------------------------------------------

    def _aplicar_slippage(self, precio: float, lado: str, es_entrada: bool) -> float:
        """
        Aplica slippage en la dirección desfavorable al trader:
        en la entrada, empeora el precio; en la salida por stop,
        también empeora el precio de cierre.
        """
        direccion = 1 if lado == "compra" else -1
        # Entrada compra: precio sube (peor). Entrada venta: precio baja (peor).
        # Salida de compra (venta de cierre): precio baja (peor). Salida de venta: precio sube (peor).
        signo = direccion if es_entrada else -direccion
        return precio + signo * self.slippage_puntos

    def _verificar_stop(self, posicion: dict, fila: pd.Series) -> bool:
        """
        Determina si el stop-loss se tocó dentro de la barra actual.
        Escenario conservador: se asume que el precio pudo alcanzar el
        extremo desfavorable de la barra antes que cualquier otro nivel.
        """
        if posicion["lado"] == "compra":
            return fila["low"] <= posicion["precio_stop"]
        return fila["high"] >= posicion["precio_stop"]

    def _cerrar_posicion(
        self,
        posicion: dict,
        momento_salida: datetime,
        precio_salida_bruto: float,
        motivo: str,
    ) -> OperacionCerrada:
        """Calcula el P&L de la operación y actualiza el equity del gestor de riesgo."""
        precio_salida = self._aplicar_slippage(precio_salida_bruto, posicion["lado"], es_entrada=False)

        if posicion["lado"] == "compra":
            puntos_ganados = precio_salida - posicion["precio_entrada"]
        else:
            puntos_ganados = posicion["precio_entrada"] - precio_salida

        profit_bruto = puntos_ganados * self.valor_punto * posicion["contratos"]
        comision_total = self.comision_por_contrato * posicion["contratos"] * 2  # entrada + salida
        profit_neto = profit_bruto - comision_total

        nuevo_equity = self.gestor_riesgo.equity_actual + profit_neto
        self.gestor_riesgo.registrar_equity(nuevo_equity, momento_salida)

        return OperacionCerrada(
            momento_entrada=posicion["momento_entrada"],
            momento_salida=momento_salida,
            lado=posicion["lado"],
            contratos=posicion["contratos"],
            precio_entrada=posicion["precio_entrada"],
            precio_salida=precio_salida,
            motivo_salida=motivo,
            profit_neto=profit_neto,
        )

    def _calcular_metricas(self, reporte: ReporteBacktest, max_drawdown_observado: float) -> None:
        operaciones = reporte.operaciones
        reporte.trades_totales = len(operaciones)
        reporte.trades_ganadoras = sum(1 for op in operaciones if op.profit_neto > 0)
        reporte.trades_perdedoras = sum(1 for op in operaciones if op.profit_neto <= 0)
        reporte.profit_total = sum(op.profit_neto for op in operaciones)
        reporte.equity_final = self.gestor_riesgo.equity_actual
        reporte.max_drawdown_observado = max_drawdown_observado

        if reporte.trades_totales > 0:
            reporte.win_rate = reporte.trades_ganadoras / reporte.trades_totales

        ganancias_brutas = sum(op.profit_neto for op in operaciones if op.profit_neto > 0)
        perdidas_brutas = abs(sum(op.profit_neto for op in operaciones if op.profit_neto < 0))
        if perdidas_brutas > 0:
            reporte.profit_factor = ganancias_brutas / perdidas_brutas

        consistencia_ok, motivo_consistencia = self.gestor_riesgo.verificar_consistencia_payout()
        reporte.consistencia_ok = consistencia_ok
        reporte.motivo_consistencia = motivo_consistencia


# ----------------------------------------------------------------------
# Ejemplo de uso con datos sintéticos (referencia, no representa
# rendimiento real de ninguna estrategia)
# ----------------------------------------------------------------------

if __name__ == "__main__":
    import numpy as np

    from risk_manager_apex import TipoDrawdown

    # Generación de datos OHLC sintéticos únicamente para probar que el
    # motor ejecuta sin errores. NO usar estos datos para evaluar ninguna
    # estrategia real.
    rng = np.random.default_rng(seed=42)
    n_barras = 500
    fechas = pd.date_range("2026-01-02 09:30", periods=n_barras, freq="5min")
    precios_cierre = 19_500 + np.cumsum(rng.normal(0, 3, n_barras))

    df_sintetico = pd.DataFrame({
        "timestamp": fechas,
        "open": precios_cierre + rng.normal(0, 0.5, n_barras),
        "high": precios_cierre + np.abs(rng.normal(2, 1, n_barras)),
        "low": precios_cierre - np.abs(rng.normal(2, 1, n_barras)),
        "close": precios_cierre,
    })

    def estrategia_ejemplo_cruce_medias(datos_hasta_ahora: pd.DataFrame) -> Optional[SenalEstrategia]:
        """
        Estrategia de referencia (cruce de medias móviles simples), incluida
        únicamente para ilustrar la interfaz esperada. No constituye una
        recomendación de estrategia de trading.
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

    config_50k = ConfiguracionCuenta(
        balance_inicial=50_000.0,
        drawdown_maximo=2_500.0,
        tipo_drawdown=TipoDrawdown.EOD,
        daily_loss_limit=1_100.0,
        buffer_seguridad_pct=0.25,
        exigir_stop_loss=True,
        consistencia_pct_maximo=None,
    )

    parametros_mnq = ParametrosContrato(valor_punto=2.0, contratos_maximo_cuenta=6)

    motor = MotorBacktest(
        datos=df_sintetico,
        config_cuenta=config_50k,
        parametros_contrato=parametros_mnq,
        estrategia=estrategia_ejemplo_cruce_medias,
        fraccion_riesgo_por_operacion=0.30,
        comision_por_contrato=1.5,
        slippage_puntos=0.5,
    )

    reporte_final = motor.ejecutar()
    print(reporte_final.resumen())
