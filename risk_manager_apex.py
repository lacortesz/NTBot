"""
Módulo de gestión de riesgo para bot de trading algorítmico de futuros
orientado a superar y operar una cuenta de evaluación / fondeada tipo
Apex Trader Funding.

IMPORTANTE:
- Los parámetros numéricos por defecto (tamaños de drawdown, % de daily
  loss limit, % de consistencia) deben verificarse contra el ToS vigente
  del plan contratado antes de operar en producción. Este módulo provee
  la estructura de control, no sustituye la verificación de reglas.
- Este módulo NO ejecuta órdenes. Actúa como capa de validación entre el
  módulo de señales (estrategia) y el módulo de ejecución (broker).
- Resultados de backtest y comportamiento en producción son conceptos
  distintos: este módulo debe usarse de forma idéntica en ambos entornos
  para que la validación sea representativa.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, date, time
from enum import Enum
from typing import Optional


class TipoDrawdown(Enum):
    """Tipo de trailing drawdown según el plan de evaluación/PA contratado."""

    EOD = "end_of_day"      # El umbral se recalcula solo al cierre de la sesión
    INTRADIA = "intraday"   # El umbral se recalcula en tiempo real con cada nuevo máximo


class EstadoCuenta(Enum):
    """Estado operativo de la cuenta gestionada por el bot."""

    ACTIVA = "activa"
    BLOQUEADA_DLL = "bloqueada_daily_loss_limit"
    BLOQUEADA_TRAILING = "bloqueada_trailing_drawdown"
    CERRADA_BREACH = "cerrada_por_incumplimiento"


@dataclass
class ConfiguracionCuenta:
    """
    Parámetros de la cuenta. Deben ajustarse al tamaño de cuenta y al plan
    (EOD o Intradía) contratado con la firma de fondeo.

    Todos los valores por defecto son ilustrativos; VERIFICAR contra el
    ToS oficial vigente antes de usar en evaluación o cuenta real.
    """

    balance_inicial: float
    drawdown_maximo: float                 # Distancia máxima permitida entre pico y equity
    tipo_drawdown: TipoDrawdown
    daily_loss_limit: Optional[float] = None   # Solo aplica en planes EOD
    buffer_seguridad_pct: float = 0.20         # Margen adicional de seguridad (no operar hasta el límite exacto)
    hora_limite_flat: time = time(16, 45)      # Hora límite para estar plano (antes del cierre de sesión, ET)
    exigir_stop_loss: bool = True
    consistencia_pct_maximo: Optional[float] = None  # Ej. 0.30 o 0.50, según plan; None si no aplica (evaluación)


@dataclass
class OrdenPropuesta:
    """Representación mínima de una orden que el motor de ejecución desea enviar."""

    instrumento: str
    cantidad_contratos: int
    lado: str  # "compra" o "venta"
    precio_entrada: float
    precio_stop_loss: Optional[float]
    timestamp: datetime


@dataclass
class RegistroDia:
    """Acumulado de resultados de un día de trading, usado para la regla de consistencia."""

    fecha: date
    profit_neto: float = 0.0


class GestorRiesgoApex:
    """
    Motor de guardarraíles de riesgo. Debe consultarse ANTES de cada envío
    de orden y actualizarse con cada cambio relevante de equity.
    """

    def __init__(self, config: ConfiguracionCuenta) -> None:
        self.config = config
        self.equity_actual: float = config.balance_inicial
        self.pico_equity: float = config.balance_inicial
        self.umbral_trailing: float = config.balance_inicial - config.drawdown_maximo
        self.equity_inicio_dia: float = config.balance_inicial
        self.estado: EstadoCuenta = EstadoCuenta.ACTIVA
        self.historial_dias: dict[date, RegistroDia] = {}
        self._trailing_bloqueado: bool = False  # Se activa cuando el umbral deja de trailing (candado de seguridad)

    # ------------------------------------------------------------------
    # Actualización de estado
    # ------------------------------------------------------------------

    def registrar_equity(self, nuevo_equity: float, momento: datetime) -> None:
        """
        Actualiza el equity de la cuenta y recalcula el umbral de trailing
        drawdown según el tipo de plan configurado.

        Para planes INTRADIA: el umbral se mueve en tiempo real con cada
        nuevo máximo de equity.

        Para planes EOD: el umbral solo se recalcula en actualizar_cierre_dia().
        """
        self.equity_actual = nuevo_equity

        if nuevo_equity > self.pico_equity:
            self.pico_equity = nuevo_equity

            if self.config.tipo_drawdown == TipoDrawdown.INTRADIA and not self._trailing_bloqueado:
                nuevo_umbral = self.pico_equity - self.config.drawdown_maximo
                if nuevo_umbral > self.umbral_trailing:
                    self.umbral_trailing = nuevo_umbral

        self._registrar_dia_en_curso(momento)
        self._evaluar_breach()

    def actualizar_cierre_dia(self, momento_cierre: datetime) -> None:
        """
        Debe invocarse una única vez al cierre de cada sesión (4:59:59 PM ET
        u horario equivalente del plan). Recalcula el umbral en planes EOD
        y reinicia el conteo de Daily Loss Limit para la siguiente sesión.
        """
        if self.config.tipo_drawdown == TipoDrawdown.EOD and not self._trailing_bloqueado:
            nuevo_umbral = self.equity_actual - self.config.drawdown_maximo
            if nuevo_umbral > self.umbral_trailing:
                self.umbral_trailing = nuevo_umbral

        self.equity_inicio_dia = self.equity_actual
        if self.estado == EstadoCuenta.BLOQUEADA_DLL:
            self.estado = EstadoCuenta.ACTIVA

    def bloquear_trailing_permanente(self) -> None:
        """
        Algunos planes fijan el umbral de forma permanente al alcanzar
        balance_inicial + margen de seguridad (ej. +$100). Invocar
        manualmente esta función cuando esa condición se cumpla, según
        las reglas específicas del plan contratado.
        """
        self._trailing_bloqueado = True

    def _registrar_dia_en_curso(self, momento: datetime) -> None:
        fecha_actual = momento.date()
        profit_dia = self.equity_actual - self.equity_inicio_dia

        if fecha_actual not in self.historial_dias:
            self.historial_dias[fecha_actual] = RegistroDia(fecha=fecha_actual)

        self.historial_dias[fecha_actual].profit_neto = profit_dia

    def _evaluar_breach(self) -> None:
        """Determina si el equity actual ha tocado el umbral de trailing drawdown."""
        if self.equity_actual <= self.umbral_trailing:
            self.estado = EstadoCuenta.CERRADA_BREACH
            return

        if self.config.daily_loss_limit is not None:
            perdida_dia = self.equity_inicio_dia - self.equity_actual
            if perdida_dia >= self.config.daily_loss_limit:
                self.estado = EstadoCuenta.BLOQUEADA_DLL

    # ------------------------------------------------------------------
    # Consultas de estado (usar antes de operar)
    # ------------------------------------------------------------------

    def puede_operar(self, momento: datetime) -> tuple[bool, str]:
        """
        Punto de control principal. El motor de ejecución debe llamar a
        este método antes de enviar cualquier orden nueva.

        Retorna (True, "ok") si se permite operar, o (False, motivo) en
        caso contrario.
        """
        if self.estado == EstadoCuenta.CERRADA_BREACH:
            return False, "Cuenta cerrada: trailing drawdown alcanzado."

        if self.estado == EstadoCuenta.BLOQUEADA_DLL:
            return False, "Bloqueada: Daily Loss Limit alcanzado en la sesión actual."

        if momento.time() >= self.config.hora_limite_flat:
            return False, "Fuera de ventana operativa: hora límite de flat alcanzada."

        margen_restante = self.equity_actual - self.umbral_trailing
        margen_minimo_seguridad = self.config.drawdown_maximo * self.config.buffer_seguridad_pct
        if margen_restante <= margen_minimo_seguridad:
            return False, "Margen de seguridad agotado respecto al umbral de trailing drawdown."

        return True, "ok"

    def validar_orden(self, orden: OrdenPropuesta) -> tuple[bool, str]:
        """
        Valida una orden propuesta por el módulo de estrategia antes de
        enviarla al broker. No calcula el tamaño óptimo; solo verifica
        cumplimiento de reglas obligatorias.
        """
        puede, motivo = self.puede_operar(orden.timestamp)
        if not puede:
            return False, motivo

        if self.config.exigir_stop_loss and orden.precio_stop_loss is None:
            return False, "Orden rechazada: falta stop-loss obligatorio."

        if orden.cantidad_contratos <= 0:
            return False, "Orden rechazada: cantidad de contratos inválida."

        return True, "ok"

    def margen_disponible_para_riesgo(self) -> float:
        """
        Devuelve el margen disponible (con buffer de seguridad ya aplicado)
        que el módulo de sizing puede usar para calcular contratos.
        """
        margen_bruto = self.equity_actual - self.umbral_trailing
        margen_utilizable = margen_bruto * (1 - self.config.buffer_seguridad_pct)
        return max(margen_utilizable, 0.0)

    # ------------------------------------------------------------------
    # Regla de consistencia (aplica típicamente en Performance Account)
    # ------------------------------------------------------------------

    def verificar_consistencia_payout(self) -> tuple[bool, str]:
        """
        Verifica si el historial de días cumple la regla de consistencia
        exigida al momento de solicitar un payout (no aplica durante la
        fase de evaluación en la mayoría de los planes vigentes).

        Debe llamarse únicamente cuando config.consistencia_pct_maximo
        esté definido para la cuenta (PA), no en evaluación.
        """
        if self.config.consistencia_pct_maximo is None:
            return True, "Regla de consistencia no aplica en esta fase de cuenta."

        profits_positivos = [
            registro.profit_neto
            for registro in self.historial_dias.values()
            if registro.profit_neto > 0
        ]
        profit_total = sum(profits_positivos)

        if profit_total <= 0:
            return True, "Sin profit acumulado positivo aún."

        mejor_dia = max(profits_positivos)
        proporcion_mejor_dia = mejor_dia / profit_total

        if proporcion_mejor_dia > self.config.consistencia_pct_maximo:
            return (
                False,
                f"Incumple consistencia: el mejor día representa "
                f"{proporcion_mejor_dia:.1%} del profit total "
                f"(máximo permitido {self.config.consistencia_pct_maximo:.1%}).",
            )

        return True, "ok"


# ----------------------------------------------------------------------
# Módulo de sizing (integrado con el gestor de riesgo)
# ----------------------------------------------------------------------


@dataclass
class ParametrosContrato:
    """
    Especificación del instrumento operado, necesaria para traducir
    puntos de stop-loss a riesgo monetario por contrato.
    """

    valor_punto: float          # Valor monetario de 1 punto por contrato (ej. 2.0 para MNQ)
    contratos_maximo_cuenta: Optional[int] = None  # Límite de contratos fijado por el plan (evaluación o PA)


class ModuloSizing:
    """
    Calcula el tamaño de posición permitido, apoyándose en el margen de
    riesgo disponible reportado por GestorRiesgoApex — nunca en el
    capital total de la cuenta ni en supuestos independientes del
    trailing drawdown.
    """

    def __init__(
        self,
        gestor_riesgo: GestorRiesgoApex,
        parametros_contrato: ParametrosContrato,
        fraccion_riesgo_por_operacion: float = 0.30,
    ) -> None:
        """
        fraccion_riesgo_por_operacion: proporción del margen de riesgo
        disponible (ya neto del buffer de seguridad del gestor) que se
        arriesga en una única operación. Mantener este valor conservador
        (ej. 0.20-0.35) para no agotar el margen en pocas operaciones
        consecutivas perdedoras.
        """
        self.gestor_riesgo = gestor_riesgo
        self.parametros_contrato = parametros_contrato
        self.fraccion_riesgo_por_operacion = fraccion_riesgo_por_operacion

    def calcular_contratos(self, stop_loss_puntos: float) -> int:
        """
        Determina el número de contratos a operar en la siguiente orden,
        en función del margen de riesgo disponible en el gestor y del
        stop-loss (en puntos) definido por la estrategia.

        Retorna 0 si no hay margen suficiente.
        """
        if stop_loss_puntos <= 0:
            return 0

        margen_disponible = self.gestor_riesgo.margen_disponible_para_riesgo()
        riesgo_permitido_operacion = margen_disponible * self.fraccion_riesgo_por_operacion
        riesgo_por_contrato = stop_loss_puntos * self.parametros_contrato.valor_punto

        if riesgo_por_contrato <= 0:
            return 0

        contratos = int(riesgo_permitido_operacion // riesgo_por_contrato)

        if self.parametros_contrato.contratos_maximo_cuenta is not None:
            contratos = min(contratos, self.parametros_contrato.contratos_maximo_cuenta)

        return max(contratos, 0)

    def construir_orden(
        self,
        instrumento: str,
        lado: str,
        precio_entrada: float,
        stop_loss_puntos: float,
        momento: datetime,
    ) -> Optional[OrdenPropuesta]:
        """
        Construye una OrdenPropuesta lista para pasar por
        GestorRiesgoApex.validar_orden(). Retorna None si el sizing
        resulta en 0 contratos (no hay margen suficiente para operar).

        Nota: este método calcula el tamaño y arma la orden, pero NO
        reemplaza la llamada a validar_orden() antes del envío al broker.
        """
        contratos = self.calcular_contratos(stop_loss_puntos)
        if contratos == 0:
            return None

        precio_stop = (
            precio_entrada - stop_loss_puntos
            if lado == "compra"
            else precio_entrada + stop_loss_puntos
        )

        return OrdenPropuesta(
            instrumento=instrumento,
            cantidad_contratos=contratos,
            lado=lado,
            precio_entrada=precio_entrada,
            precio_stop_loss=precio_stop,
            timestamp=momento,
        )


# ----------------------------------------------------------------------
# Ejemplo de uso (referencia, no ejecutar directamente en producción)
# ----------------------------------------------------------------------

if __name__ == "__main__":
    # Ejemplo ilustrativo con una cuenta EOD de 50K.
    # VERIFICAR estos valores contra el plan real antes de usarlos.
    config_50k = ConfiguracionCuenta(
        balance_inicial=50_000.0,
        drawdown_maximo=2_500.0,
        tipo_drawdown=TipoDrawdown.EOD,
        daily_loss_limit=1_100.0,
        buffer_seguridad_pct=0.25,
        exigir_stop_loss=True,
        consistencia_pct_maximo=None,  # None durante evaluación
    )

    gestor = GestorRiesgoApex(config_50k)

    momento_actual = datetime(2026, 7, 25, 10, 30)
    gestor.registrar_equity(50_600.0, momento_actual)

    # Especificación del instrumento (ejemplo: micro Nasdaq, MNQ).
    # contratos_maximo_cuenta refleja el límite fijado por el plan
    # (la evaluación y la PA suelen tener límites distintos).
    parametros_mnq = ParametrosContrato(
        valor_punto=2.0,
        contratos_maximo_cuenta=6,
    )

    sizing = ModuloSizing(
        gestor_riesgo=gestor,
        parametros_contrato=parametros_mnq,
        fraccion_riesgo_por_operacion=0.30,
    )

    # 1. El módulo de estrategia define una señal con un stop-loss en puntos.
    stop_loss_puntos_senal = 20.0

    # 2. El módulo de sizing traduce esa señal en una orden dimensionada
    #    según el margen de riesgo disponible reportado por el gestor.
    orden_propuesta = sizing.construir_orden(
        instrumento="MNQ",
        lado="compra",
        precio_entrada=19_500.0,
        stop_loss_puntos=stop_loss_puntos_senal,
        momento=momento_actual,
    )

    if orden_propuesta is None:
        print("Sin margen suficiente para operar: orden descartada por el sizing.")
    else:
        # 3. La orden dimensionada pasa obligatoriamente por la validación
        #    del gestor de riesgo antes de enviarse al módulo de ejecución.
        valida, motivo_orden = gestor.validar_orden(orden_propuesta)
        print(f"Contratos calculados: {orden_propuesta.cantidad_contratos}")
        print(f"¿Orden válida para envío al broker?: {valida} — {motivo_orden}")
