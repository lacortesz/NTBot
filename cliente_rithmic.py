"""
Cliente de ejecución para el entorno de pruebas de Rithmic (Rithmic Test /
Rithmic Paper Trading), usando la librería open source `async_rithmic`.

Motivación: Apex Trader Funding opera sobre infraestructura Rithmic (entre
otras). Probar aquí valida contra la misma base tecnológica que usará la
cuenta de evaluación/PA, sin requerir una cuenta live financiada — solo
un registro de demo/test gratuito con Rithmic o con un broker que lo
ofrezca (ej. AMP Futures Rithmic Free Demo).

IMPORTANTE — VERIFICACIÓN REQUERIDA ANTES DE PRODUCCIÓN:
- Los nombres exactos de parámetros y estructuras de respuesta (por
  ejemplo, el campo de equity dentro de list_accounts()) deben
  confirmarse contra la documentación vigente de async_rithmic
  (https://async-rithmic.readthedocs.io/) y los .proto de Rithmic, ya
  que la librería es de terceros y puede cambiar entre versiones.
- El sistema "Rithmic Test" y el gateway Gateway.TEST son para
  desarrollo/pruebas. Migrar a producción requiere las credenciales y el
  gateway correspondientes provistos por el broker/FCM una vez fondeada
  la cuenta.
- Este cliente asume tamaño de tick fijo por instrumento
  (tick_size_puntos) para traducir el stop-loss en puntos a "ticks",
  unidad que exige la API de Rithmic. Verificar el tick size real del
  contrato antes de operar (ej. ES/MES: 0.25; NQ/MNQ: 0.25).

Dependencias: async_rithmic (pip install async-rithmic)
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from async_rithmic import (
    ExchangeOrderNotificationType,
    OrderPlacement,
    OrderType,
    RithmicClient,
    TransactionType,
)

from risk_manager_apex import OrdenPropuesta

# NOTA DE VERSIÓN: esta implementación se validó contra async_rithmic 1.6.3.
# Esa versión no expone un enum Gateway; la conexión se hace con el parámetro
# `url` (ej. "rituz00100.rithmic.com:443" para el sistema "Rithmic Test").
# Si su versión instalada difiere, ejecute:
#   python3 -c "import inspect; from async_rithmic import RithmicClient; print(inspect.signature(RithmicClient.__init__))"
# antes de asumir que esta firma sigue siendo válida.


class ErrorConexionRithmic(Exception):
    """Error al conectar o autenticar contra Rithmic."""


class ErrorEnvioOrdenRithmic(Exception):
    """Error al enviar una orden al plant de órdenes de Rithmic."""


@dataclass
class ConfiguracionRithmic:
    """
    Credenciales y parámetros de conexión al entorno de pruebas de
    Rithmic. NUNCA hardcodear usuario/contraseña; cargarlos desde
    variables de entorno o un gestor de secretos.
    """

    usuario: str
    password: str
    system_name: str = "Rithmic Test"     # "Rithmic Test" o "Rithmic Paper Trading", según el registro obtenido
    app_name: str = "bot_apex_backtest"
    app_version: str = "1.0"
    url: str = "rituz00100.rithmic.com:443"  # URL del sistema "Rithmic Test"; confirmar contra su registro/broker
    account_id: Optional[str] = None       # Requerido si la credencial tiene más de una cuenta asociada
    tick_size_puntos: float = 0.25         # Verificar el tick real del instrumento operado
    timeout_segundos: float = 15.0


class ClienteRithmic:
    """
    Adaptador síncrono sobre la librería asíncrona async_rithmic, para
    exponer la misma interfaz que ClienteTradovate
    (enviar_orden_entrada, enviar_orden_stop, consultar_equity_cuenta) y
    que MotorEjecucion pueda usar cualquiera de los dos sin cambios.

    Internamente mantiene un event loop de asyncio corriendo en un hilo
    dedicado, dado que async_rithmic es una librería asyncio-only.
    """

    def __init__(self, config: ConfiguracionRithmic) -> None:
        self.config = config
        self._cliente: Optional[RithmicClient] = None
        self._conectado = False

        self._loop = asyncio.new_event_loop()
        self._hilo = threading.Thread(target=self._ejecutar_loop, daemon=True)
        self._hilo.start()

    def _ejecutar_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _ejecutar_sincrono(self, coro):
        """Ejecuta una corrutina en el loop del hilo dedicado y bloquea por el resultado."""
        futuro = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return futuro.result(timeout=self.config.timeout_segundos)

    # ------------------------------------------------------------------
    # Conexión
    # ------------------------------------------------------------------

    def conectar(self) -> None:
        """Establece la conexión y autenticación contra Rithmic. Llamar una vez antes de operar."""
        if self._conectado:
            return

        async def _conectar_async() -> RithmicClient:
            cliente = RithmicClient(
                user=self.config.usuario,
                password=self.config.password,
                system_name=self.config.system_name,
                app_name=self.config.app_name,
                app_version=self.config.app_version,
                url=self.config.url,
                # AUTO marca las órdenes como generadas por un sistema automatizado,
                # equivalente al isAutomated=True usado en el cliente de Tradovate.
                manual_or_auto=OrderPlacement.AUTO,
            )
            await cliente.connect()
            return cliente

        try:
            self._cliente = self._ejecutar_sincrono(_conectar_async())
            self._conectado = True
        except Exception as error:
            raise ErrorConexionRithmic(f"Fallo al conectar con Rithmic: {error}") from error

    def desconectar(self) -> None:
        if self._cliente is not None and self._conectado:
            self._ejecutar_sincrono(self._cliente.disconnect())
            self._conectado = False

    def _asegurar_conectado(self) -> None:
        if not self._conectado:
            self.conectar()

    # ------------------------------------------------------------------
    # Envío de órdenes
    # ------------------------------------------------------------------

    def enviar_orden_entrada(self, orden: OrdenPropuesta) -> dict:
        """
        Envía la orden de entrada a mercado, adjuntando el stop-loss como
        bracket nativo (stop_ticks) en la misma solicitud, en lugar de
        enviarlo como orden separada. Esto delega la protección de la
        posición al motor de órdenes de Rithmic en vez de depender de una
        segunda llamada de red.
        """
        self._asegurar_conectado()

        distancia_puntos = abs(orden.precio_entrada - (orden.precio_stop_loss or orden.precio_entrada))
        stop_ticks = max(round(distancia_puntos / self.config.tick_size_puntos), 1)

        transaction_type = TransactionType.BUY if orden.lado == "compra" else TransactionType.SELL
        order_id = f"{orden.timestamp.strftime('%Y%m%d_%H%M%S')}_entrada"

        async def _enviar_async() -> dict:
            security_code = await self._cliente.get_front_month_contract(orden.instrumento, "CME")

            resultado_notificacion: dict = {}
            evento_confirmado = asyncio.Event()

            async def _callback(notificacion) -> None:
                if notificacion.notify_type in (
                    ExchangeOrderNotificationType.FILL,
                    ExchangeOrderNotificationType.REJECT,
                ):
                    resultado_notificacion["notificacion"] = notificacion
                    evento_confirmado.set()

            self._cliente.on_exchange_order_notification += _callback
            try:
                kwargs = dict(
                    qty=orden.cantidad_contratos,
                    order_type=OrderType.MARKET,
                    transaction_type=transaction_type,
                    stop_ticks=stop_ticks,
                )
                if self.config.account_id is not None:
                    kwargs["account_id"] = self.config.account_id

                await self._cliente.submit_order(order_id, security_code, "CME", **kwargs)

                try:
                    await asyncio.wait_for(evento_confirmado.wait(), timeout=self.config.timeout_segundos)
                except asyncio.TimeoutError:
                    # La orden fue enviada pero no se recibió confirmación dentro del timeout.
                    # No asumir fill: el motor de ejecución debe tratarlo como estado incierto.
                    return {"order_id": order_id, "estado": "sin_confirmacion", "security_code": security_code}
            finally:
                self._cliente.on_exchange_order_notification -= _callback

            notificacion = resultado_notificacion.get("notificacion")
            if notificacion is not None and notificacion.notify_type == ExchangeOrderNotificationType.REJECT:
                raise ErrorEnvioOrdenRithmic(f"Orden de entrada rechazada por Rithmic: {notificacion}")

            return {"order_id": order_id, "estado": "confirmada", "security_code": security_code, "notificacion": notificacion}

        try:
            return self._ejecutar_sincrono(_enviar_async())
        except ErrorEnvioOrdenRithmic:
            raise
        except Exception as error:
            raise ErrorEnvioOrdenRithmic(f"Fallo al enviar orden de entrada: {error}") from error

    def enviar_orden_stop(self, orden: OrdenPropuesta) -> dict:
        """
        No envía una segunda orden: el stop-loss ya se adjuntó como
        bracket nativo (stop_ticks) dentro de enviar_orden_entrada().
        Este método se mantiene únicamente para conservar la misma
        interfaz que ClienteTradovate, donde MotorEjecucion invoca ambos
        métodos de forma secuencial.
        """
        return {
            "estado": "stop_ya_adjunto_como_bracket",
            "nota": "El stop-loss se envió junto con la orden de entrada mediante stop_ticks.",
        }

    # ------------------------------------------------------------------
    # Consulta de equity
    # ------------------------------------------------------------------

    def consultar_equity_cuenta(self) -> float:
        """
        Consulta el equity de la cuenta vía list_account_summary()
        (snapshot de PNL/balance de la cuenta).

        VERIFICAR el nombre exacto del campo de equity/balance en la
        respuesta real de su versión de async_rithmic — este método
        prueba varios nombres de campo candidatos (los más comunes en
        los mensajes de PNL de Rithmic) y falla explícitamente si
        ninguno está presente, en lugar de asumir un valor.
        """
        self._asegurar_conectado()

        campos_candidatos = (
            "account_balance",
            "cash_balance",
            "closed_account_balance",
            "balance",
        )

        async def _consultar_async() -> float:
            kwargs = {}
            if self.config.account_id is not None:
                kwargs["account_id"] = self.config.account_id

            respuestas = await self._cliente.list_account_summary(**kwargs)

            if not respuestas:
                raise ErrorConexionRithmic(
                    "list_account_summary() no devolvió resultados. "
                    "Verificar account_id y que el PNL_PLANT esté conectado."
                )

            resumen = respuestas[0]
            for campo in campos_candidatos:
                valor = getattr(resumen, campo, None)
                if valor is not None:
                    return float(valor)

            raise ErrorConexionRithmic(
                f"Ninguno de los campos esperados {campos_candidatos} está presente "
                f"en la respuesta de list_account_summary(). Inspeccionar el objeto "
                f"crudo devuelto para identificar el nombre de campo correcto: {resumen!r}"
            )

        try:
            return self._ejecutar_sincrono(_consultar_async())
        except ErrorConexionRithmic:
            raise
        except Exception as error:
            raise ErrorConexionRithmic(f"Fallo al consultar equity de la cuenta: {error}") from error

    def cerrar(self) -> None:
        """Libera el loop de asyncio y el hilo dedicado. Llamar al finalizar la sesión del bot."""
        self.desconectar()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._hilo.join(timeout=5.0)
