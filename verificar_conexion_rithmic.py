"""
Script de verificación de conexión al demo de Rithmic ("Rithmic Paper Trading").

USO (ejecutar en su propia máquina, NO en un chat de IA):

    export RITHMIC_USUARIO="su_correo@ejemplo.com"
    export RITHMIC_PASSWORD="su_password_nueva"
    python3 verificar_conexion_rithmic.py

Las credenciales NUNCA deben escribirse dentro de este archivo ni pegarse
en ninguna conversación de chat. Si una contraseña quedó expuesta en texto
plano en algún lugar (chat, log, captura de pantalla), trátela como
comprometida y cámbiela de inmediato, incluso si el sistema es solo demo.

Este script no coloca ninguna orden: únicamente conecta, autentica, y
muestra el objeto crudo de list_account_summary() para identificar el
nombre exacto del campo de balance/equity en su cuenta, algo que no puede
confirmarse sin credenciales reales.
"""

import asyncio
import os
import sys

from async_rithmic import RithmicClient, OrderPlacement


async def verificar() -> None:
    usuario = os.environ.get("RITHMIC_USUARIO")
    password = os.environ.get("RITHMIC_PASSWORD")

    if not usuario or not password:
        print(
            "Faltan variables de entorno RITHMIC_USUARIO y/o RITHMIC_PASSWORD. "
            "Defínalas antes de ejecutar este script."
        )
        sys.exit(1)

    cliente = RithmicClient(
        user=usuario,
        password=password,
        system_name="Rithmic Paper Trading",  # Sistema correcto para el demo estándar de registro
        app_name="verificacion_conexion",
        app_version="1.0",
        url="rituz00100.rithmic.com:443",
        manual_or_auto=OrderPlacement.AUTO,
    )

    print("Conectando...")
    await cliente.connect()
    print("Conexión y autenticación exitosas.")

    print("\nConsultando cuentas disponibles (list_accounts)...")
    cuentas = await cliente.list_accounts()
    for cuenta in cuentas:
        print(cuenta)

    print("\nConsultando resumen de cuenta (list_account_summary)...")
    resumen = await cliente.list_account_summary()
    for item in resumen:
        print(item)
        print("Campos disponibles:", [a for a in dir(item) if not a.startswith("_")])

    await cliente.disconnect()
    print("\nDesconectado correctamente.")


if __name__ == "__main__":
    asyncio.run(verificar())
