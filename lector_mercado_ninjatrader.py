"""
Lector de datos de mercado en tiempo real, escritos por el indicador de
NinjaScript ExportadorBarras.cs a market_data.jsonl (una línea JSON por
barra cerrada).

Este módulo NO se conecta a NinjaTrader directamente: lee por polling el
archivo que el indicador va escribiendo, y mantiene en memoria un
DataFrame acumulado con el mismo esquema de columnas que usa
MotorBacktest (['timestamp', 'open', 'high', 'low', 'close']), para que
la misma función de estrategia usada en backtesting pueda reutilizarse
sin cambios en producción.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import json
import pandas as pd


class ErrorLecturaMercado(Exception):
    """Error al leer o parsear el archivo de datos de mercado."""


class LectorDatosNinjaTrader:
    """
    Mantiene un buffer acumulado de barras leídas desde market_data.jsonl
    y expone únicamente las barras nuevas desde la última lectura, para
    que el motor de tiempo real no reprocese el historial completo en
    cada ciclo.
    """

    def __init__(self, archivo_market_data: Path, max_barras_en_memoria: int = 5_000) -> None:
        self.archivo_market_data = archivo_market_data
        self.max_barras_en_memoria = max_barras_en_memoria
        self._posicion_bytes_leida = 0
        self.datos_historicos = pd.DataFrame(columns=["timestamp", "open", "high", "low", "close"])

    def leer_nuevas_barras(self) -> pd.DataFrame:
        """
        Lee únicamente las líneas nuevas agregadas al archivo desde la
        última llamada, las agrega al buffer acumulado (recortando al
        máximo configurado) y retorna solo las barras nuevas de este ciclo.
        """
        if not self.archivo_market_data.exists():
            return pd.DataFrame(columns=self.datos_historicos.columns)

        nuevas_filas = []

        try:
            with self.archivo_market_data.open("r", encoding="utf-8") as f:
                f.seek(self._posicion_bytes_leida)
                lineas_nuevas = f.readlines()
                self._posicion_bytes_leida = f.tell()
        except OSError as error:
            raise ErrorLecturaMercado(f"No se pudo leer {self.archivo_market_data}: {error}") from error

        for linea in lineas_nuevas:
            linea = linea.strip()
            if not linea:
                continue
            try:
                barra = json.loads(linea)
            except json.JSONDecodeError:
                continue

            try:
                nuevas_filas.append({
                    "timestamp": pd.Timestamp(barra["timestamp"]),
                    "open": float(barra["open"]),
                    "high": float(barra["high"]),
                    "low": float(barra["low"]),
                    "close": float(barra["close"]),
                })
            except (KeyError, ValueError) as error:
                raise ErrorLecturaMercado(
                    f"Línea de market_data.jsonl con formato inesperado: {barra!r} ({error})"
                ) from error

        if not nuevas_filas:
            return pd.DataFrame(columns=self.datos_historicos.columns)

        df_nuevas = pd.DataFrame(nuevas_filas)
        self.datos_historicos = pd.concat([self.datos_historicos, df_nuevas], ignore_index=True)

        if len(self.datos_historicos) > self.max_barras_en_memoria:
            self.datos_historicos = self.datos_historicos.iloc[-self.max_barras_en_memoria:].reset_index(drop=True)

        return df_nuevas

    def ultima_barra(self) -> Optional[pd.Series]:
        """Retorna la última barra conocida en el buffer, o None si aún no hay datos."""
        if self.datos_historicos.empty:
            return None
        return self.datos_historicos.iloc[-1]
