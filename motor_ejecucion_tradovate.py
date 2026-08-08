"""
Motor de ejecución para la API REST de Tradovate, integrado con
GestorRiesgoApex y ModuloSizing (ver risk_manager_apex.py).

IMPORTANTE — VERIFICACIÓN REQUERIDA ANTES DE PRODUCCIÓN:
- Los nombres exactos de campos del payload de /order/placeorder y del
  flujo de autenticación deben confirmarse contra la documentación
  oficial vigente (https://api.tradovate.com/ y el repositorio
  tradovate/example-api-js), ya que Tradovate puede modificar el
  esquema. Este módulo refleja la estructura documentada al momento de
  redacción, pero no sustituye esa verificación.
- Las URLs de entorno demo y live deben confirmarse en el portal de
  desarrollador de Tradovate antes de apuntar a una cuenta real.
- Este motor NUNCA debe enviar una orden sin que
  GestorRiesgoApex.validar_orden() la haya aprobado previamente.

Dependencias: requests (pip install requests)
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import requests

from risk_manager_apex import (
    GestorRiesgoApex,
    ModuloSizing,
    OrdenPropuesta,
)


@dataclass
class ConfiguracionTradovate:
    """
    Credenciales y parámetros de conexión a la API de Tradovate.
    NUNCA hardcodear estos valores en el código fuente; cargarlos desde
    variables de entorno o un gestor de secretos.
    """

    usuario: str
    password: str
    app_id: str
    app_version: str
    cid: str            # Client ID de la aplicación registrada
    sec: str             # Client Secret de la aplicación registrada
    device_id: str
    account_id: int
    account_spec: str    # Nombre de la cuenta (ej. "APEX50Kxxxx")
    url_base: str = "https://demo.tradovateapi.com/v1"  # Verificar URL live antes de operar en producción


class ErrorAutenticacionTradovate(Exception):
    """Error al obtener o renovar el token de acceso."""


class ErrorEnvioOrden(Exception):
    """Error al enviar una orden al broker."""


class ClienteTradovate:
    """
    Cliente REST minimalista para autenticación y envío de órdenes.
    No implementa websocket ni streaming de datos de mercado; esta clase
    cubre exclusivamente el circuito de ejecución de órdenes.
    """

    def __init__(self, config: ConfiguracionTradovate) -> None:
        self.config = config
        self._token: Optional[str] = None
        self._token_expira_en: float = 0.0
        self._sesion = requests.Session()

    def _token_valido(self) -> bool:
        # Margen de 30 segundos antes de la expiración reportada para evitar
        # renovar el token justo en el límite.
        return self._token is not None and time.time() < (self._token_expira_en - 30)

    def autenticar(self) -> None:
        """
        Obtiene un access token vía /auth/accesstokenrequest.
        Debe invocarse antes de la primera orden y renovarse cuando expire.
        """
        payload = {
            "name": self.config.usuario,
            "password": self.config.password,
            "appId": self.config.app_id,
            "appVersion": self.config.app_version,
            "cid": self.config.cid,
            "sec": self.config.sec,
            "deviceId": self.config.device_id,
        }

        respuesta = self._sesion.post(
            f"{self.config.url_base}/auth/accesstokenrequest",
            json=payload,
            timeout=10,
        )

        cuerpo = respuesta.json()

        if respuesta.status_code != 200 or "accessToken" not in cuerpo:
            raise ErrorAutenticacionTradovate(
                f"Fallo de autenticación: {cuerpo}"
            )

        self._token = cuerpo["accessToken"]
        # expirationTime suele venir como timestamp ISO; se recomienda
        # parsear el valor real devuelto por la API en lugar de asumir
        # una duración fija. Aquí se usa un margen conservador por defecto.
        self._token_expira_en = time.time() + cuerpo.get("expirationTimeSeconds", 4800)

        self._sesion.headers.update(
            {"Authorization": f"Bearer {self._token}"}
        )

    def _asegurar_autenticado(self) -> None:
        if not self._token_valido():
            self.autenticar()

    def enviar_orden_entrada(self, orden: OrdenPropuesta) -> dict:
        """
        Envía la orden de entrada al mercado vía /order/placeorder.

        isAutomated=True es obligatorio para operativa algorítmica según
        los términos de uso de la API de Tradovate; omitirlo puede
        constituir incumplimiento de las condiciones del broker.
        """
        self._asegurar_autenticado()

        request_id = str(uuid.uuid4())

        payload = {
            "accountSpec": self.config.account_spec,
            "accountId": self.config.account_id,
            "action": "Buy" if orden.lado == "compra" else "Sell",
            "symbol": orden.instrumento,
            "orderQty": orden.cantidad_contratos,
            "orderType": "Market",
            "timeInForce": "Day",
            "isAutomated": True,
            "requestId": request_id,
        }

        respuesta = self._sesion.post(
            f"{self.config.url_base}/order/placeorder",
            json=payload,
            timeout=10,
        )

        cuerpo = respuesta.json()

        if respuesta.status_code != 200 or cuerpo.get("failureReason"):
            raise ErrorEnvioOrden(f"Orden de entrada rechazada: {cuerpo}")

        return cuerpo

    def enviar_orden_stop(self, orden: OrdenPropuesta) -> dict:
        """
        Envía la orden de stop-loss asociada a la posición recién abierta.

        Nota de diseño: se envía como orden independiente (stop simple)
        en lugar de bracket nativo, para mantener el control explícito
        del motor sobre cada pierna. Si se requiere bracket/OCO nativo,
        evaluar /orderstrategy/startorderstrategy según documentación
        oficial vigente.
        """
        if orden.precio_stop_loss is None:
            raise ErrorEnvioOrden(
                "No se puede enviar stop-loss: la orden no trae precio_stop_loss."
            )

        self._asegurar_autenticado()

        request_id = str(uuid.uuid4())
        lado_cierre = "Sell" if orden.lado == "compra" else "Buy"

        payload = {
            "accountSpec": self.config.account_spec,
            "accountId": self.config.account_id,
            "action": lado_cierre,
            "symbol": orden.instrumento,
            "orderQty": orden.cantidad_contratos,
            "orderType": "Stop",
            "stopPrice": orden.precio_stop_loss,
            "timeInForce": "GTC",
            "isAutomated": True,
            "requestId": request_id,
        }

        respuesta = self._sesion.post(
            f"{self.config.url_base}/order/placeorder",
            json=payload,
            timeout=10,
        )

        cuerpo = respuesta.json()

        if respuesta.status_code != 200 or cuerpo.get("failureReason"):
            raise ErrorEnvioOrden(f"Orden de stop-loss rechazada: {cuerpo}")

        return cuerpo

    def consultar_equity_cuenta(self) -> float:
        """
        Consulta el equity actual de la cuenta (vía /cashBalance/list o
        endpoint equivalente). VERIFICAR el endpoint exacto contra la
        documentación oficial: la API expone varios recursos relacionados
        (cashBalance, account/find) según el detalle requerido.
        """
        self._asegurar_autenticado()

        respuesta = self._sesion.get(
            f"{self.config.url_base}/cashBalance/list",
            timeout=10,
        )
        cuerpo = respuesta.json()

        if respuesta.status_code != 200:
            raise ErrorEnvioOrden(f"Fallo al consultar equity: {cuerpo}")

        balances_cuenta = [
            registro for registro in cuerpo
            if registro.get("accountId") == self.config.account_id
        ]

        if not balances_cuenta:
            raise ErrorEnvioOrden("No se encontró balance para la cuenta configurada.")

        # El campo exacto (amount, netLiq, etc.) debe confirmarse contra
        # la respuesta real de la API para el tipo de cuenta usado.
        return float(balances_cuenta[-1].get("amount", 0.0))


class MotorEjecucion:
    """
    Orquesta el ciclo completo: sizing -> validación de riesgo -> envío
    de órdenes al broker. Es el único punto de entrada que el módulo de
    estrategia debe invocar para materializar una señal de trading.
    """

    def __init__(
        self,
        gestor_riesgo: GestorRiesgoApex,
        sizing: ModuloSizing,
        cliente_broker: ClienteTradovate,
    ) -> None:
        self.gestor_riesgo = gestor_riesgo
        self.sizing = sizing
        self.cliente_broker = cliente_broker

    def procesar_senal(
        self,
        instrumento: str,
        lado: str,
        precio_entrada: float,
        stop_loss_puntos: float,
        momento: datetime,
    ) -> Optional[dict]:
        """
        Punto único de entrada para materializar una señal de estrategia.
        Retorna el resultado de la orden de entrada si se ejecutó, o None
        si fue descartada por sizing o por el gestor de riesgo.

        Secuencia obligatoria:
        1. Sincronizar equity real del broker con el gestor de riesgo.
        2. Sizing calcula la orden dimensionada.
        3. Gestor de riesgo valida (drawdown, DLL, stop-loss, horario).
        4. Envío de orden de entrada.
        5. Envío de orden de stop-loss asociada.
        """
        equity_real = self.cliente_broker.consultar_equity_cuenta()
        self.gestor_riesgo.registrar_equity(equity_real, momento)

        orden_propuesta = self.sizing.construir_orden(
            instrumento=instrumento,
            lado=lado,
            precio_entrada=precio_entrada,
            stop_loss_puntos=stop_loss_puntos,
            momento=momento,
        )

        if orden_propuesta is None:
            return None

        valida, motivo = self.gestor_riesgo.validar_orden(orden_propuesta)
        if not valida:
            # Registro explícito del motivo de rechazo; sustituir por
            # logging estructurado en producción (no usar print).
            print(f"Orden descartada por gestor de riesgo: {motivo}")
            return None

        resultado_entrada = self.cliente_broker.enviar_orden_entrada(orden_propuesta)

        try:
            self.cliente_broker.enviar_orden_stop(orden_propuesta)
        except ErrorEnvioOrden as error:
            # Situación crítica: posición abierta sin stop-loss activo.
            # El motor debe intentar cerrar la posición inmediatamente
            # en lugar de dejarla desprotegida.
            print(f"CRÍTICO: fallo al enviar stop-loss tras entrada. {error}")
            raise

        return resultado_entrada
