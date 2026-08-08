"""
Prueba aislada de envío de UNA orden de mercado vía ATI, sin correr todo
el bot (motor_tiempo_real.py). Útil para confirmar que el circuito
completo (OIF -> NinjaTrader ATI -> fill -> AddOn -> order_events.jsonl)
funciona antes de conectar la estrategia real.

REQUISITOS antes de ejecutar:
- NinjaTrader 8 abierto, conectado a Sim101 (o la cuenta configurada),
  con datos de mercado activos para el instrumento de prueba.
- ATI habilitado (Control Center > Options > General Settings).
- ExportadorTiempoReal.cs compilado y activo como AddOn.
- Rutas verificadas con verificar_rutas.py.

Uso:
    python3 test_envio_orden.py
"""

from __future__ import annotations

from datetime import datetime

import ejecutar_bot as config
from cliente_ninjatrader import ClienteNinjaTrader, ConfiguracionNinjaTrader, ErrorEnvioOrdenNinjaTrader
from risk_manager_apex import OrdenPropuesta

# Cantidad mínima para la prueba — 1 contrato. NO modificar a un valor
# mayor para esta prueba de conectividad.
CANTIDAD_PRUEBA = 1

# Distancia del stop-loss en puntos para la orden de prueba. Ajustar según
# el instrumento configurado (ej. 20 puntos es razonable para MNQ; verificar
# que no quede el stop tan cerca que se dispare por el spread/spike normal
# del instrumento).
STOP_LOSS_PUNTOS_PRUEBA = 20.0


def main() -> None:
    print(f"Cuenta: {config.NOMBRE_CUENTA}")
    print(f"Instrumento: {config.INSTRUMENTO}")
    print(f"Carpeta incoming: {config.CARPETA_INCOMING_NINJATRADER}")
    print(f"Carpeta bridge: {config.CARPETA_BRIDGE}\n")

    respuesta = input(
        f"Esto enviará una orden de COMPRA de mercado de {CANTIDAD_PRUEBA} contrato(s) "
        f"de {config.INSTRUMENTO} en la cuenta {config.NOMBRE_CUENTA}, seguida de su "
        f"stop-loss. Confirmar que es la cuenta demo/Sim101 correcta. ¿Continuar? (si/no): "
    )
    if respuesta.strip().lower() not in ("si", "sí", "s"):
        print("Cancelado por el usuario.")
        return

    config_nt = ConfiguracionNinjaTrader(
        account=config.NOMBRE_CUENTA,
        carpeta_incoming=config.CARPETA_INCOMING_NINJATRADER,
        archivo_ejecuciones=config.CARPETA_BRIDGE / "order_events.jsonl",
        archivo_cuenta=config.CARPETA_BRIDGE / "account_status.jsonl",
        timeout_confirmacion_segundos=30.0,
    )
    cliente = ClienteNinjaTrader(config_nt)

    orden = OrdenPropuesta(
        instrumento=config.INSTRUMENTO,
        cantidad_contratos=CANTIDAD_PRUEBA,
        lado="compra",
        precio_entrada=0.0,  # No se usa para orden MARKET; el fill real lo determina NinjaTrader
        precio_stop_loss=None,  # Se calcula abajo tras conocer el precio real de fill
        timestamp=datetime.now(),
    )

    print("\nEnviando orden de entrada (MARKET)...")
    try:
        resultado_entrada = cliente.enviar_orden_entrada(orden)
        print(f"Resultado entrada: {resultado_entrada}")
    except ErrorEnvioOrdenNinjaTrader as error:
        print(f"[FALLA] La orden de entrada fue rechazada o no se confirmó: {error}")
        print("Revisar en NinjaTrader: Control Center > Orders, y el Log/Output Window.")
        return

    if resultado_entrada.get("estado") != "confirmada":
        print(f"[ALERTA] Estado no confirmado tras el timeout: {resultado_entrada}")
        print("Verificar manualmente en NinjaTrader si la orden se ejecutó, y revisar")
        print("si order_events.jsonl se está actualizando (posible problema del AddOn,")
        print("no de ATI en sí).")
        return

    precio_fill = resultado_entrada.get("detalle", {}).get("precio_promedio_fill")
    if precio_fill:
        precio_stop = float(precio_fill) - STOP_LOSS_PUNTOS_PRUEBA
    else:
        print("[ALERTA] No se recibió precio de fill; no se puede calcular el stop-loss "
              "de forma precisa. Revisar manualmente en NinjaTrader y cerrar la posición "
              "si es necesario, ya que quedará SIN stop-loss.")
        return

    orden.precio_stop_loss = precio_stop

    print(f"\nEnviando orden de stop-loss en {precio_stop}...")
    try:
        resultado_stop = cliente.enviar_orden_stop(orden)
        print(f"Resultado stop: {resultado_stop}")
    except ErrorEnvioOrdenNinjaTrader as error:
        print(f"[FALLA CRÍTICA] Stop-loss no confirmado: {error}")
        print("La posición puede haber quedado SIN protección. Revisar y cerrar")
        print("manualmente en NinjaTrader de inmediato si corresponde.")
        return

    print("\n[OK] Prueba completa: entrada y stop-loss confirmados vía ATI.")
    print("Verificar en NinjaTrader (Control Center > Positions/Orders) que coincide")
    print("con lo reportado aquí antes de dar por validado el circuito.")


if __name__ == "__main__":
    main()