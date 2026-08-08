"""
Motor de tiempo real: cierra el ciclo completo entre los datos que exporta
NinjaTrader (vía ExportadorBarras.cs) y el MotorEjecucion ya existente
(gestor de riesgo + sizing + cliente de broker).

Este módulo NO reimplementa lógica de riesgo, sizing ni ejecución: solo
orquesta el bucle de "leer barra nueva -> consultar estrategia -> enviar
señal a MotorEjecucion.procesar_senal()", reutilizando exactamente la
misma función de estrategia (interfaz SenalEstrategia) que se usa en
backtest_engine.py. Esto asegura que la estrategia validada en backtest
sea la misma que corre en producción.
"""

from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from backtest_engine import SenalEstrategia
from lector_mercado_ninjatrader import LectorDatosNinjaTrader
from motor_ejecucion_tradovate import MotorEjecucion


class MotorTiempoReal:
    """
    Bucle principal de operación en vivo. Debe ejecutarse en un proceso
    de larga duración (ej. un servicio o script corriendo en la misma
    máquina donde está NinjaTrader).
    """

    def __init__(
        self,
        motor_ejecucion: MotorEjecucion,
        archivo_market_data: Path,
        instrumento: str,
        estrategia: Callable[[pd.DataFrame], Optional[SenalEstrategia]],
        intervalo_polling_segundos: float = 2.0,
        minimo_barras_para_estrategia: int = 21,
    ) -> None:
        self.motor_ejecucion = motor_ejecucion
        self.lector_mercado = LectorDatosNinjaTrader(archivo_market_data)
        self.instrumento = instrumento
        self.estrategia = estrategia
        self.intervalo_polling_segundos = intervalo_polling_segundos
        self.minimo_barras_para_estrategia = minimo_barras_para_estrategia

        self._posicion_abierta = False
        self._fecha_dia_anterior: Optional[date] = None
        self._detener = False

    def detener(self) -> None:
        """Señal para finalizar el bucle de forma ordenada en la siguiente iteración."""
        self._detener = True

    def ejecutar(self, iteraciones_maximas: Optional[int] = None) -> None:
        """
        Bucle principal. Con iteraciones_maximas=None corre indefinidamente
        hasta detener() o Ctrl+C; se recomienda usar un valor finito en
        pruebas y dejarlo en None solo tras validar exhaustivamente.
        """
        iteracion = 0

        while not self._detener:
            if iteraciones_maximas is not None and iteracion >= iteraciones_maximas:
                break
            iteracion += 1

            try:
                self._ejecutar_ciclo()
            except Exception as error:
                # No detener el bot por un error transitorio de lectura/red;
                # registrar y continuar en el siguiente ciclo. Sustituir
                # print por logging estructurado en producción.
                print(f"MotorTiempoReal: error en ciclo (continua): {error}")

            time.sleep(self.intervalo_polling_segundos)

    def _ejecutar_ciclo(self) -> None:
        nuevas_barras = self.lector_mercado.leer_nuevas_barras()

        if nuevas_barras.empty:
            return

        for _, barra in nuevas_barras.iterrows():
            self._verificar_cierre_dia(barra["timestamp"])

        if len(self.lector_mercado.datos_historicos) < self.minimo_barras_para_estrategia:
            return

        # Regla simple de una posición a la vez: no evaluar nuevas señales
        # mientras haya una posición gestionada por este ciclo. El estado
        # real de la posición vive en el broker/gestor de riesgo, no aquí;
        # esta bandera es solo para evitar señales duplicadas dentro del
        # mismo proceso.
        if self._posicion_abierta:
            return

        senal = self.estrategia(self.lector_mercado.datos_historicos)
        if senal is None:
            return

        ultima_barra = self.lector_mercado.ultima_barra()
        resultado = self.motor_ejecucion.procesar_senal(
            instrumento=self.instrumento,
            lado=senal.lado,
            precio_entrada=float(ultima_barra["close"]),
            stop_loss_puntos=senal.stop_loss_puntos,
            momento=ultima_barra["timestamp"],
        )

        if resultado is not None:
            self._posicion_abierta = True
            print(f"MotorTiempoReal: señal ejecutada -> {resultado}")
        else:
            print("MotorTiempoReal: señal descartada por sizing o gestor de riesgo.")

    def _verificar_cierre_dia(self, momento) -> None:
        fecha_actual = momento.date() if hasattr(momento, "date") else momento

        if self._fecha_dia_anterior is not None and fecha_actual != self._fecha_dia_anterior:
            self.motor_ejecucion.gestor_riesgo.actualizar_cierre_dia(momento)
            self._posicion_abierta = False  # Reiniciar bandera local al cambiar de sesión

        self._fecha_dia_anterior = fecha_actual

    def notificar_posicion_cerrada(self) -> None:
        """
        Debe invocarse externamente (ej. desde un monitor que lea
        order_events.jsonl) cuando el stop-loss o un cierre manual liquide
        la posición, para permitir que el motor vuelva a evaluar señales.
        Este motor no infiere el cierre automáticamente por diseño: el
        estado real de la posición vive en NinjaTrader/el broker, no en
        este proceso.
        """
        self._posicion_abierta = False
