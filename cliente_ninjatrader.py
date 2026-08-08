"""
Cliente de ejecución para NinjaTrader 8 vía su Automated Trading
Interface (ATI), usando la interfaz de archivos (Order Instruction
Files - OIF) para enviar órdenes, y archivos JSON-lines escritos por un
AddOn de NinjaScript (ver ExportadorTiempoReal.cs) para leer
confirmaciones de ejecución y equity de la cuenta.

Por qué este enfoque: ATI es una funcionalidad nativa de NinjaTrader 8,
no requiere lidiar con el protocolo binario de Rithmic directamente, y
NinjaTrader ya se conecta a Rithmic de forma soportada oficialmente por
Apex. El costo es que el envío de órdenes es asíncrono por archivo
(no hay respuesta HTTP inmediata), por lo que este cliente confirma
ejecución consultando (polling) el archivo de estado que escribe el
AddOn.

REQUISITOS PREVIOS EN NINJATRADER (deben configurarse manualmente):
1. Habilitar ATI: Control Center > Tools > Options > General Settings >
   "Enable ATI" (o "Automated Trading Interface" según versión).
2. Compilar e instalar el AddOn ExportadorTiempoReal.cs (ver archivo
   adjunto) desde el NinjaScript Editor, y asegurarse de que quede
   activo/corriendo mientras el bot opera.
3. Confirmar la ruta exacta de las carpetas "incoming" y de los
   archivos de estado — pueden variar según el usuario de Windows.

IMPORTANTE — VERIFICACIÓN REQUERIDA ANTES DE PRODUCCIÓN:
- El formato exacto de OIF (orden de campos, separadores) debe
  confirmarse contra la ayuda oficial vigente de su versión de
  NinjaTrader 8 (Operations > Automated Trading Interface > File
  Interface > Order Instruction Files) antes de operar con dinero real.
- La correlación entre el "ORDER ID" enviado en el OIF y el evento de
  ejecución recibido del AddOn debe validarse en la práctica: NinjaTrader
  puede no preservar ese identificador exactamente como texto libre en
  todas las versiones.
- ATI no es exclusivo para cuentas demo; funciona igual con cuentas
  reales conectadas (incluida la cuenta de evaluación/PA de Apex vía
  Rithmic), pero pruebe exhaustivamente en Sim101 antes de apuntar a
  la cuenta real.
"""

from __future__ import annotations

import json
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from risk_manager_apex import OrdenPropuesta


class ErrorEnvioOrdenNinjaTrader(Exception):
    """Error al escribir o confirmar una orden vía ATI."""


class ErrorLecturaEstadoNinjaTrader(Exception):
    """Error al leer los archivos de estado escritos por el AddOn."""


@dataclass
class ConfiguracionNinjaTrader:
    """
    Rutas y parámetros de la integración con NinjaTrader vía ATI.
    Ajustar las rutas según la instalación real de NinjaTrader 8.
    """

    account: str  # Ej. "Sim101" en demo, o el nombre real de cuenta en Apex/Rithmic
    carpeta_incoming: Path       # Ej. Path.home() / "Documents" / "NinjaTrader 8" / "incoming"
    archivo_ejecuciones: Path    # Escrito por el AddOn: eventos de fill/rechazo por orden
    archivo_cuenta: Path         # Escrito por el AddOn: snapshots periódicos de equity/cash
    timeout_confirmacion_segundos: float = 20.0
    intervalo_polling_segundos: float = 0.5


class ClienteNinjaTrader:
    """
    Adaptador que expone la misma interfaz que ClienteTradovate /
    ClienteRithmic (enviar_orden_entrada, enviar_orden_stop,
    consultar_equity_cuenta), para que MotorEjecucion funcione sin
    cambios sin importar el broker/plataforma configurado.
    """

    def __init__(self, config: ConfiguracionNinjaTrader) -> None:
        self.config = config

        # Fail-fast deliberado: NO crear carpeta_incoming automáticamente
        # si no existe. NinjaTrader/ATI es quien crea esa carpeta al
        # habilitarse; si no existe, casi siempre significa que la ruta
        # configurada está mal (ej. "Documents" en vez de "Documentos" en
        # instalaciones en español). Crearla silenciosamente hace que las
        # órdenes se escriban en una carpeta nueva que NinjaTrader nunca
        # vigila, sin ningún error visible.
        if not self.config.carpeta_incoming.exists():
            raise ErrorEnvioOrdenNinjaTrader(
                f"carpeta_incoming no existe: {self.config.carpeta_incoming}\n"
                f"Verificar la ruta exacta (¿'Documentos' vs 'Documents'?, "
                f"¿ATI habilitado en NinjaTrader?) antes de continuar."
            )

        # Carpeta de staging FUERA de incoming: el archivo se escribe aquí
        # primero y luego se mueve ya completo a incoming. Escribir el
        # .tmp directamente dentro de incoming hace que el vigilante de
        # archivos de NinjaTrader lo detecte a medio escribir y lo
        # rechace con "Unknown OIF file type" antes de que termine el
        # renombrado.
        self._carpeta_staging = self.config.carpeta_incoming.parent / ".oif_staging"
        self._carpeta_staging.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Envío de órdenes vía OIF
    # ------------------------------------------------------------------

    def _escribir_oif(self, prefijo_archivo: str, contenido: str) -> None:
        """
        Escribe el archivo OIF completo en una carpeta de staging fuera
        de incoming, y luego lo COPIA a incoming ya con su nombre final
        (y borra el original de staging).

        Se usa copiar + borrar en lugar de mover/renombrar deliberadamente:
        un rename() entre carpetas genera un evento de sistema de archivos
        de tipo "mover" (MoveFile en Windows), que en pruebas reales el
        vigilante de archivos de NinjaTrader no procesó, mientras que una
        copia manual (CreateFile/WriteFile, el mismo tipo de operación que
        hace el Explorador de Windows al pegar un archivo) sí funcionó de
        forma consistente. Ver conversación de depuración para el detalle.

        NinjaTrader exige que el nombre siga el patrón 'oif*.txt'
        (documentación oficial); un nombre que no empiece con 'oif' se
        descarta con el error 'Unknown OIF file type' sin siquiera leer
        el contenido.
        """
        nombre_archivo = f"oif_{prefijo_archivo}.txt"
        ruta_staging = self._carpeta_staging / nombre_archivo
        ruta_final = self.config.carpeta_incoming / nombre_archivo

        ruta_staging.write_text(contenido, encoding="utf-8")
        shutil.copy2(ruta_staging, ruta_final)
        ruta_staging.unlink()

    def _construir_comando_place(
        self,
        instrumento: str,
        accion: str,
        cantidad: int,
        tipo_orden: str,
        order_id: str,
        precio_limite: float = 0.0,
        precio_stop: float = 0.0,
    ) -> str:
        """
        Construye la línea de comando PLACE en el formato documentado:
        PLACE;<ACCOUNT>;<INSTRUMENT>;<ACTION>;<QTY>;<ORDER TYPE>;
              [LIMIT PRICE];[STOP PRICE];<TIF>;[OCO ID];[ORDER ID];[STRATEGY];[STRATEGY ID]
        """
        campos = [
            "PLACE",
            self.config.account,
            instrumento,
            accion,
            str(cantidad),
            tipo_orden,
            str(precio_limite),
            str(precio_stop),
            "DAY",
            "",       # OCO ID
            order_id,  # ORDER ID (usado para correlacionar con el AddOn)
            "",       # STRATEGY
            "",       # STRATEGY ID
        ]
        return ";".join(campos)

    def enviar_orden_entrada(self, orden: OrdenPropuesta) -> dict:
        """Envía la orden de entrada a mercado vía OIF y espera confirmación de fill."""
        accion = "BUY" if orden.lado == "compra" else "SELL"
        order_id = f"entrada_{uuid.uuid4().hex[:12]}"

        comando = self._construir_comando_place(
            instrumento=orden.instrumento,
            accion=accion,
            cantidad=orden.cantidad_contratos,
            tipo_orden="MARKET",
            order_id=order_id,
        )

        self._escribir_oif(order_id, comando)

        estado = self._esperar_confirmacion(order_id)
        if estado.get("estado") == "rechazada":
            raise ErrorEnvioOrdenNinjaTrader(f"Orden de entrada rechazada: {estado}")

        return {"order_id": order_id, **estado}

    def enviar_orden_stop(self, orden: OrdenPropuesta) -> dict:
        """
        Envía la orden de stop-loss como orden STOP independiente, del
        lado contrario a la entrada, vía OIF. No se usa OCO nativo aquí
        para mantener el control explícito de cada pierna desde el bot,
        en línea con el resto del sistema.
        """
        if orden.precio_stop_loss is None:
            raise ErrorEnvioOrdenNinjaTrader(
                "No se puede enviar stop-loss: la orden no trae precio_stop_loss."
            )

        accion_cierre = "SELL" if orden.lado == "compra" else "BUY"
        order_id = f"stop_{uuid.uuid4().hex[:12]}"

        comando = self._construir_comando_place(
            instrumento=orden.instrumento,
            accion=accion_cierre,
            cantidad=orden.cantidad_contratos,
            tipo_orden="STOP",
            order_id=order_id,
            precio_stop=orden.precio_stop_loss,
        )

        self._escribir_oif(order_id, comando)

        # La confirmación de una orden STOP es su aceptación (working),
        # no un fill inmediato — se ajusta el criterio de espera.
        estado = self._esperar_confirmacion(order_id, aceptar_working=True)
        if estado.get("estado") == "rechazada":
            raise ErrorEnvioOrdenNinjaTrader(f"Orden de stop-loss rechazada: {estado}")

        return {"order_id": order_id, **estado}

    # ------------------------------------------------------------------
    # Lectura de estado (escrito por el AddOn de NinjaScript)
    # ------------------------------------------------------------------

    def _esperar_confirmacion(self, order_id: str, aceptar_working: bool = False) -> dict:
        """
        Sondea archivo_ejecuciones (JSON-lines) buscando el evento
        correspondiente al order_id enviado. Ver ExportadorTiempoReal.cs
        para el formato de escritura esperado.
        """
        limite_tiempo = time.time() + self.config.timeout_confirmacion_segundos

        while time.time() < limite_tiempo:
            evento = self._buscar_evento_orden(order_id)
            if evento is not None:
                estados_terminales = {"filled", "rejected"}
                estados_aceptables = estados_terminales | {"working"} if aceptar_working else estados_terminales

                if evento.get("estado_ninjatrader") in estados_aceptables:
                    estado_normalizado = (
                        "confirmada" if evento.get("estado_ninjatrader") in ("filled", "working")
                        else "rechazada"
                    )
                    return {"estado": estado_normalizado, "detalle": evento}

            time.sleep(self.config.intervalo_polling_segundos)

        return {"estado": "sin_confirmacion", "detalle": f"Timeout esperando order_id={order_id}"}

    def _buscar_evento_orden(self, order_id: str) -> Optional[dict]:
        """Lee archivo_ejecuciones línea por línea buscando el order_id. Ineficiente para archivos
        muy grandes; para producción considerar rotar el archivo periódicamente o usar un índice."""
        if not self.config.archivo_ejecuciones.exists():
            return None

        try:
            with self.config.archivo_ejecuciones.open("r", encoding="utf-8") as f:
                lineas = f.readlines()
        except OSError as error:
            raise ErrorLecturaEstadoNinjaTrader(f"No se pudo leer archivo de ejecuciones: {error}") from error

        for linea in reversed(lineas):
            linea = linea.strip()
            if not linea:
                continue
            try:
                evento = json.loads(linea)
            except json.JSONDecodeError:
                continue
            if evento.get("order_id") == order_id:
                return evento

        return None

    def consultar_equity_cuenta(self) -> float:
        """
        Lee el último snapshot de equity escrito por el AddOn en
        archivo_cuenta (JSON-lines, un snapshot por línea).
        """
        if not self.config.archivo_cuenta.exists():
            raise ErrorLecturaEstadoNinjaTrader(
                f"No existe {self.config.archivo_cuenta}. Verificar que el AddOn "
                f"ExportadorTiempoReal esté activo en NinjaTrader."
            )

        try:
            with self.config.archivo_cuenta.open("r", encoding="utf-8") as f:
                lineas = [l.strip() for l in f if l.strip()]
        except OSError as error:
            raise ErrorLecturaEstadoNinjaTrader(f"No se pudo leer archivo de cuenta: {error}") from error

        if not lineas:
            raise ErrorLecturaEstadoNinjaTrader("archivo_cuenta existe pero está vacío.")

        ultimo_snapshot = json.loads(lineas[-1])

        if "equity" not in ultimo_snapshot:
            raise ErrorLecturaEstadoNinjaTrader(
                f"El snapshot no contiene el campo 'equity': {ultimo_snapshot}. "
                f"Verificar el nombre de campo escrito por el AddOn."
            )

        return float(ultimo_snapshot["equity"])