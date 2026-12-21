# -*- coding: utf-8 -*-
"""Genera los paquetes de envio masivo de la plantilla 'saludo_navidad_anio_nuevo_2027'
(tarjeta de Navidad y Año Nuevo, sin variables) para todos los socios del padron
con celular valido.

Formato de cada linea (pegar en Admin > Envio masivo): solo el telefono.
Maximo 100 lineas por paquete (el panel admite 200 por tanda)."""
import csv
import sys
import zipfile
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent.bloqueados import esta_bloqueado  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PADRON = Path(r"D:\whatsapp-agentkit\data\padron.csv")
SALIDA = Path(r"D:\whatsapp-agentkit\scripts\envio_saludo_navidad_2027")
ZIP = SALIDA.parent / "Envio_Saludo_Navidad_2027.zip"
POR_PAQUETE = 100

con, sin, repetidos, bloqueados = [], [], [], []
vistos = {}
with open(PADRON, encoding="utf-8", newline="") as f:
    for r in csv.DictReader(f):
        cel = (r.get("celular") or "").strip()
        nombre = " ".join(filter(None, [(r.get("apellido_paterno") or "").strip().title(),
                                        (r.get("apellido_materno") or "").strip().title(),
                                        (r.get("nombres") or "").strip().title()]))
        d = {"codigo": r["codigo"].strip(), "nombre": nombre, "tipo": (r.get("tipo_socio") or "").strip()}
        if not (len(cel) == 9 and cel.startswith("9") and cel.isdigit()):
            sin.append({**d, "motivo": "sin celular válido en el padrón" if not cel else f"celular no válido ({cel})"})
            continue
        tel = "51" + cel
        if esta_bloqueado(tel):
            bloqueados.append({**d, "tel": tel})
            continue
        if tel in vistos:
            repetidos.append({**d, "tel": tel, "igual_a": vistos[tel]})
            continue
        vistos[tel] = d["nombre"]
        con.append({**d, "tel": tel})

print("padron:", len(con) + len(sin) + len(repetidos) + len(bloqueados),
      "| a enviar:", len(con), "| sin celular valido:", len(sin),
      "| telefono repetido (se envia 1 vez):", len(repetidos), "| bloqueados:", len(bloqueados))

SALIDA.mkdir(exist_ok=True)
for viejo in SALIDA.glob("*"):
    viejo.unlink()
n = -(-len(con) // POR_PAQUETE)
archivos = []
for k in range(n):
    trozo = con[k * POR_PAQUETE:(k + 1) * POR_PAQUETE]
    ruta = SALIDA / f"Paquete_{k + 1:02d}_de_{n}.txt"
    ruta.write_text("\n".join(x["tel"] for x in trozo) + "\n", encoding="utf-8")
    archivos.append(ruta)

wb = Workbook()
w1 = wb.active
w1.title = "A enviar"
w1.append(["Código", "Nombre", "Tipo", "Teléfono", "Paquete"])
for i, x in enumerate(con):
    w1.append([x["codigo"], x["nombre"], x["tipo"], x["tel"], i // POR_PAQUETE + 1])
w2 = wb.create_sheet("Sin celular")
w2.append(["Código", "Nombre", "Tipo", "Motivo"])
for x in sin:
    w2.append([x["codigo"], x["nombre"], x["tipo"], x["motivo"]])
w3 = wb.create_sheet("Teléfono repetido")
w3.append(["Código", "Nombre", "Teléfono", "Ya incluido como"])
for x in repetidos:
    w3.append([x["codigo"], x["nombre"], x["tel"], x["igual_a"]])
for hoja in (w1, w2, w3):
    for c in hoja[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="1E3A8A")
    hoja.freeze_panes = "A2"
    for col, w in zip("ABCDE", (12, 44, 14, 36, 10)):
        hoja.column_dimensions[col].width = w
wb.save(SALIDA / "Control_Saludo_Navidad_2027.xlsx")

with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
    for a in archivos:
        z.write(a, a.name)
print("paquetes:", n, "->", ZIP)
