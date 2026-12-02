# -*- coding: utf-8 -*-
"""Crea en Meta WhatsApp Business la plantilla de utilidad "Recordatorio de
pago" para préstamos que se cancelan con la gratificación de diciembre 2026
(plazo: 10-12-2026)."""
import os
import sys
import httpx
from dotenv import load_dotenv

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()

token = os.getenv("META_ACCESS_TOKEN")
waba_id = os.getenv("META_WABA_ID")

if not token or not waba_id:
    print("Faltan META_ACCESS_TOKEN o META_WABA_ID en .env")
    sys.exit(1)

PLANTILLA = {
    "name": "recordatorio_pago_gratificacion_dic2026",
    "language": "es",
    "category": "UTILITY",
    "components": [
        {
            "type": "BODY",
            "text": (
                "Señor(a) {{1}}, se le hace recordar que se le otorgó un préstamo "
                "de S/ {{2}} para pagar con la gratificación de diciembre del 2026. "
                "El plazo vence indefectiblemente el 10-12-2026. — Coosermul BN"
            ),
            "example": {
                "body_text": [["Juan Pérez", "1,500.00"]]
            },
        }
    ],
}

url = f"https://graph.facebook.com/v21.0/{waba_id}/message_templates"
headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

r = httpx.post(url, headers=headers, json=PLANTILLA, timeout=30)
print("status:", r.status_code)
print(r.text)
