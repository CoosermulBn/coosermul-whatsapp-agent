# agent/main.py — Servidor FastAPI + Webhook de WhatsApp
# Generado por AgentKit

"""
Servidor principal del agente de WhatsApp.
Funciona con cualquier proveedor (Meta, Twilio) gracias a la capa de providers.
"""

import sys
import os
import re
import logging
import unicodedata

# Algunos contenedores Linux minimalistas arrancan con una configuración
# regional que no es UTF-8 (por ejemplo, si el locale "C.UTF-8" no está
# generado en la imagen). Esto hace que cualquier logging o manejo de texto
# con tildes/emojis falle con "'ascii' codec can't encode characters...".
# Forzamos UTF-8 aquí en tiempo de ejecución para no depender de la
# configuración del contenedor/host.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse
from dotenv import load_dotenv

from agent.brain import generar_respuesta
from agent.bloqueados import esta_bloqueado
from agent.identidad import con_identidad
from agent.memory import (
    inicializar_db,
    guardar_mensaje,
    obtener_historial,
    esta_en_modo_humano,
    guardar_adjunto,
)
from agent.providers import obtener_proveedor
from agent.admin import router as admin_router
from agent.intencion_pago import expresa_intencion_de_pago
from agent.tools import (
    resolver_info_institucional,
    resolver_cuentas_abono,
    resolver_paquete_navidad,
    resolver_actas_sorteos_2026,
    ruta_completa,
    links_asesores,
    botones_asesores,
    texto_para_asesor,
)

load_dotenv()

# Configuración de logging según entorno
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
log_level = logging.DEBUG if ENVIRONMENT == "development" else logging.INFO
logging.basicConfig(level=log_level)
logger = logging.getLogger("agentkit")

# Proveedor de WhatsApp (se configura en .env con WHATSAPP_PROVIDER)
proveedor = obtener_proveedor()
PORT = int(os.getenv("PORT", 8000))

# Respuesta fija cuando el socio envía un documento/imagen (ej. comprobante
# de pago). No pasa por Claude para garantizar el mensaje exacto siempre.
MENSAJE_COMPROBANTE_RECIBIDO = (
    "¡Gracias, lo recibimos! 📄 Tu documento pasará a Contabilidad y/o "
    "Créditos. Le estaremos informando sobre su trámite. Si necesitas algo "
    'más escribe "Menú" para regresar al menú inicial.'
)

# Respuesta fija cuando el socio toca la opción "Finalizar conversación"
# de cualquier menú (Menú A, Menú B, o el menú de opciones que se envía
# tras la plantilla de autorización). No pasa por Claude: es un botón, no
# texto libre, así que no hay ambigüedad que interpretar — no tiene
# sentido arriesgar una falla de la API justo en la despedida.
MENSAJE_DESPEDIDA = (
    "¡Gracias por escribirnos! 🙌 Fue un gusto ayudarte. Si necesitas algo "
    "más, aquí estaré — solo escríbeme cuando quieras. ¡Que tengas un buen día!"
)

# Respuesta fija cuando el socio presiona el botón "Sí" para hablar con el
# Asesor personal. No pasa por Claude: garantiza que SIEMPRE reciba los
# links de los asesores, sin depender de que el modelo interprete el botón.
def _mensaje_asesor_confirmado() -> str:
    return (
        "¡Listo! 🙌 Para hablar directo con nuestro Asesor personal, toca el "
        "botón (tu consulta ya va escrita, solo envía el mensaje)."
    )


async def _enviar_texto(telefono: str, texto: str) -> None:
    """Envía una respuesta del bot empezando con "Soy un asistente virtual" y
    cerrando con los contactos (ver agent/identidad.py). El historial guarda
    el texto original, sin estos añadidos."""
    await proveedor.enviar_mensaje(telefono, con_identidad(texto))


async def _enviar_derivacion(telefono: str, texto: str, asesores: list[dict]) -> None:
    """
    Envía el texto + un botón de WhatsApp por asesor (el link queda oculto
    tras el botón). Si WhatsApp rechaza un botón, ese asesor se envía como
    link en texto para que el socio nunca se quede sin salida.
    """
    for i, a in enumerate(asesores):
        # Los botones de los asesores hacen de cierre de contacto: solo se
        # antepone la presentación como asistente virtual.
        cuerpo = (
            con_identidad(texto, con_cierre=False)
            if i == 0 else "O, si prefieres, con nuestro otro Asesor personal:"
        )
        if not await proveedor.enviar_boton_url(telefono, cuerpo, a["titulo"], a["url"]):
            await proveedor.enviar_mensaje(telefono, f"{cuerpo} {a['url']}")


def _ultimo_texto_del_socio(historial: list[dict]) -> str:
    """Lo último que el socio escribió él mismo (sin botones ni adjuntos)."""
    for m in reversed(historial):
        if m["role"] == "user" and not m["content"].startswith("["):
            return m["content"]
    return ""

# La primera respuesta a la plantilla "Autorización de info (no socios
# BN)" se maneja 100% en código (sin pasar por Claude): varias pruebas
# reales mostraron que depender del modelo para esto (enviar el paquete +
# mostrar el menú + el link, todo junto) no era confiable — a veces no
# enviaba el archivo, a veces escalaba a un humano sin motivo, etc.
MARCADOR_PLANTILLA_AUTORIZACION = "[plantilla enviada: Autorización de info (no socios BN)]"

MENSAJE_NEGATIVA_AUTORIZACION = (
    "Disculpa la molestia 🙏 Quedamos atentos — no dudes en escribirnos "
    "si más adelante deseas recibir esta información."
)

MENSAJE_INFO_AUTORIZACION_ENVIADA = (
    "¡Listo! Te acabo de enviar la información sobre Coosermul BN 📎. "
    "También puedes escribirnos directo aquí: https://wa.me/51996899924"
)

MENU_B_TEXTO = "¿En qué te ayudo? Elige una opción:"
MENU_B_BOTON = "Ver opciones"
MENU_B_FILAS = [
    {"id": "1", "titulo": "Necesito información", "descripcion": ""},
    {"id": "2", "titulo": "Quiero inscribirme", "descripcion": "Como socio nuevo"},
    {"id": "3", "titulo": "Asesor personal", "descripcion": ""},
    {"id": "4", "titulo": "Finalizar conversación", "descripcion": ""},
]


def _es_primera_respuesta_a_autorizacion(historial: list[dict]) -> bool:
    """
    True si lo último que recibió el socio, antes de este mensaje, fue
    justo esta plantilla — sin importar qué haya pasado antes en la
    conversación (ej. socios con historial previo de otros temas).
    Antes exigía `len(historial) == 1`, y luego que *todo* el historial
    fueran marcadores de esta plantilla; ambas fallaban con cualquier
    socio que ya hubiera escrito antes por otro motivo, mandando la
    respuesta a Claude en vez de a este flujo determinístico (causa del
    bug donde el bot no enviaba el paquete y derivaba a un asesor).
    """
    return bool(historial) and historial[-1]["content"].startswith(
        MARCADOR_PLANTILLA_AUTORIZACION
    )


def _es_negativa_clara(texto: str) -> bool:
    """
    Detecta una negativa de forma flexible: basta con que la palabra "no"
    aparezca en cualquier parte del mensaje (ej. "ahora no, gracias", "no
    por el momento", "no, no me interesa"). Es intencionalmente amplia:
    ante la duda, es preferible NO mandar información no solicitada a un
    trabajador que no dio su autorización clara.
    """
    t = (texto or "").strip().lower()
    return bool(re.search(r"\bno\b", t))


# Mensaje genérico para cuando la respuesta a una plantilla no encaja
# claramente en ningún caso reconocido (ni negativa, ni un "sí" claro,
# ni un agradecimiento) — solo se le deriva a un número de contacto, sin
# escalar al Asesor personal ni asumir qué es lo que quiere.
PALABRAS_POSITIVAS_AUTORIZACION = {
    "si", "sí", "ok", "okay", "okey", "dale", "claro", "bueno", "acepto",
    "quiero", "interesa", "envia", "envía", "manda", "mandame", "mándame",
    "porfavor", "porfa",
}


def _es_positiva_clara_autorizacion(texto: str) -> bool:
    t = (texto or "").strip().lower()
    if re.search(r"\bpor favor\b", t):
        return True
    palabras = set(re.findall(r"[a-záéíóúñ]+", t))
    return bool(palabras & PALABRAS_POSITIVAS_AUTORIZACION)


# La primera respuesta a la plantilla "Recordatorio de pago" también se
# maneja 100% en código, por la misma razón que la de autorización: no
# es confiable depender de que Claude use la herramienta correcta y
# escriba el texto exacto en el mismo turno, todas las veces.
MARCADOR_PLANTILLA_RECORDATORIO = "[plantilla enviada: Recordatorio de pago]"

# "Descuento no cubierto" es otro recordatorio de pago (saldo pendiente
# de la cuota enviada a descuento por planilla): mismas respuestas
# posibles del socio (ya pagó, agradece, pide las cuentas de abono), así
# que comparte todo el flujo determinístico de arriba en vez de
# duplicarlo.
MARCADOR_PLANTILLA_DESCUENTO_NO_CUBIERTO = (
    "[plantilla enviada: Descuento no cubierto (saldo pendiente)]"
)

PALABRAS_YA_PAGO = (
    "ya pagu", "ya pague", "ya pagué", "ya cancel", "ya deposit",
    "ya transfer", "esta pagado", "está pagado", "esta cancelado",
    "está cancelado", "es un error", "eso es un error", "esta mal",
    "está mal", "no me corresponde", "no corresponde", "no es correcto",
)

MENSAJE_YA_PAGO_RECORDATORIO = (
    "Las disculpas del caso 🙏 Por favor ignora el recordatorio de pago "
    "— vamos a informar a Sistemas para que no vuelva a pasar."
)

MENSAJE_CUENTAS_ABONO_RECORDATORIO = (
    "Sabemos que es descuento por planilla, solo para que tenga en "
    "cuenta y sepa cuánto es lo que le tienen que descontar. En caso no "
    "cubra su descuento, puede abonar a nuestras cuentas, que le envío "
    "adjuntas 📎. Una vez realizado el depósito, puede enviarnos la foto "
    "del voucher por este medio. Mayor información al N° 996899924 ó "
    "N° 996899927."
)

MENSAJE_AGRADECIMIENTO_RECORDATORIO = "Muy agradecido por su atención."

# Palabras de un simple acuse de recibo (ej. "ok", "gracias", "ok
# gracias") — en ese caso el bot solo agradece y NO manda las cuentas de
# abono (evita spamear a alguien que solo estaba confirmando que leyó).
PALABRAS_AGRADECIMIENTO = {
    "ok", "okay", "okey", "vale", "gracias", "entendido", "listo",
    "perfecto", "bien", "genial",
}
PALABRAS_RELLENO_AGRADECIMIENTO = {"muchas", "mil", "de", "acuerdo", "todo", "esta", "está", "super", "súper"}


def _es_primera_respuesta_a_recordatorio(historial: list[dict]) -> bool:
    """
    True si lo último que recibió el socio, antes de este mensaje, fue
    justo esta plantilla — sin importar qué haya pasado antes en la
    conversación (ej. socios con historial previo de otros temas).
    Antes exigía `len(historial) == 1`, y luego que *todo* el historial
    fueran marcadores de esta plantilla; ambas fallaban con cualquier
    socio que ya hubiera escrito antes por otro motivo, mandando la
    respuesta a Claude en vez de a este flujo determinístico.
    """
    if not historial:
        return False
    ultimo = historial[-1]["content"]
    return ultimo.startswith(MARCADOR_PLANTILLA_RECORDATORIO) or ultimo.startswith(
        MARCADOR_PLANTILLA_DESCUENTO_NO_CUBIERTO
    )


def _es_reclamo_ya_pago(texto: str) -> bool:
    t = (texto or "").strip().lower()
    return any(p in t for p in PALABRAS_YA_PAGO)


def _es_agradecimiento_simple(texto: str) -> bool:
    """True para un acuse de recibo corto sin preguntas (ej. "ok", "ok gracias")."""
    t = (texto or "").strip().lower()
    if "?" in t or "¿" in t:
        return False
    palabras = re.findall(r"[a-záéíóúñ]+", t)
    if not palabras or len(palabras) > 5:
        return False
    tiene_agradecimiento = any(p in PALABRAS_AGRADECIMIENTO for p in palabras)
    todas_validas = all(
        p in PALABRAS_AGRADECIMIENTO or p in PALABRAS_RELLENO_AGRADECIMIENTO for p in palabras
    )
    return tiene_agradecimiento and todas_validas


# Mensaje para cuando la respuesta a una plantilla no encaja claramente
# en ningún caso reconocido — se deriva a un Asesor personal con el link
# de WhatsApp de AMBOS números de contacto (996899924 y 996899927), en
# vez de asumir qué necesita o de escalar internamente.
MENSAJE_DERIVACION_ASESOR = (
    "Para una amplia información, comunícate directo con nuestro Asesor "
    "personal: https://wa.me/51996899924 o https://wa.me/51996899927"
)
MENSAJE_NO_RECONOCIDO_PLANTILLA = MENSAJE_DERIVACION_ASESOR


# La primera respuesta a los envíos masivos de "Campaña Navidad 2026" y
# "Números Rifa Navideña 2026" también se maneja 100% en código, por la
# misma razón que las anteriores. A diferencia de las demás plantillas,
# aquí NO importa qué haya respondido el socio (Sí, No, una pregunta,
# "gracias", lo que sea): cualquier respuesta dispara el mismo paquete de
# promociones navideñas + los contactos del Asesor, porque el objetivo es
# simplemente reenganchar a quien respondió a cualquiera de los dos
# envíos masivos de la campaña de fin de año.
MARCADOR_PLANTILLA_NAVIDAD = "[plantilla enviada: Campaña Navidad 2026]"
MARCADOR_PLANTILLA_RIFA_NUMEROS = "[plantilla enviada: Números Rifa Navideña 2026]"

MENSAJE_NAVIDAD_SI = (
    "¡Listo! 🎄 Te comparto las 3 promociones de esta Navidad: la Bolsa "
    "Navideña, la Gran Rifa Anual y el Sorteo \"El Buen Pagador\". Cualquier "
    "consulta, escríbenos directo aquí: https://wa.me/51996899924 o "
    "https://wa.me/51996899927"
)


# Aviso de morosidad (cuota no cubierta): cualquier respuesta del socio se
# deriva a los asesores, en código y sin pasar por Claude -- es un tema
# delicado (montos, intereses, pagos ya hechos) que solo ellos resuelven.
MARCADOR_PLANTILLA_MOROSIDAD = "[plantilla enviada: Aviso de morosidad (cuota no cubierta)]"
MENSAJE_MOROSIDAD_DERIVACION = (
    "Para atender su caso, comuníquese directamente con nuestros asesores: "
    "https://wa.me/51996899924 o https://wa.me/51996899927"
)


# Cuando un socio pide el número de cuenta, pregunta dónde o cómo pagar, o
# dice que quiere pagar (ver agent/intencion_pago.py), el bot le envía
# automáticamente el PDF de las cuentas de abono, en cualquier conversación.
MENSAJE_CUENTAS_ABONO_AUTOMATICO = (
    "Le envío las cuentas de abono de Coosermul BN 📎. Una vez realizado el "
    "depósito, puede enviarnos la foto del voucher por este medio. Cualquier "
    "consulta, comuníquese con nuestros asesores: "
    "https://wa.me/51996899924 o https://wa.me/51996899927"
)
# Versión sin links, para cuando las cuentas acompañan otro envío que ya
# trae los contactos de los asesores.
MENSAJE_CUENTAS_ABONO_VOUCHER = (
    "Adjunto también las cuentas de abono 📎. Una vez realizado el depósito, "
    "puede enviarnos la foto del voucher por este medio."
)


async def _enviar_documentos(telefono: str, archivos: list[str], contexto: str, etiqueta: str) -> None:
    """
    Envía archivos de /knowledge de forma automática. Deja alerta "sistema"
    por cada fallo y, si salió alguno, un registro visible en el chat
    ("[etiqueta enviadas automáticamente] archivo.pdf"): antes los envíos
    automáticos no dejaban ninguna huella en el panel, y no había forma de
    saber si el bot había mandado el archivo o no.
    """
    enviados = []
    for nombre_archivo in archivos:
        ok = await proveedor.enviar_documento(telefono, ruta_completa(nombre_archivo), nombre_archivo)
        if ok:
            enviados.append(nombre_archivo)
        else:
            logger.error(f"No se pudo enviar {nombre_archivo} a {telefono} ({contexto})")
            await guardar_mensaje(
                telefono, "sistema",
                f"⚠️ No se pudo enviar el documento \"{nombre_archivo}\" ({etiqueta}).",
            )
    if enviados:
        await guardar_mensaje(telefono, "assistant", f"[{etiqueta} enviadas automáticamente] " + ", ".join(enviados))


async def _enviar_cuentas_de_abono(telefono: str, contexto: str) -> None:
    await _enviar_documentos(telefono, resolver_cuentas_abono(), contexto, "cuentas de abono")


def _cuentas_ya_enviadas(historial: list[dict]) -> bool:
    """True si lo último que el socio recibió fue justo las cuentas de abono
    (evita reenviar el PDF si insiste con otro mensaje de pago enseguida)."""
    return bool(historial) and historial[-1]["content"] in (
        MENSAJE_CUENTAS_ABONO_AUTOMATICO,
        MENSAJE_CUENTAS_ABONO_VOUCHER,
        MENSAJE_CUENTAS_ABONO_RECORDATORIO,
    )


# Saludo por el 49 aniversario (plantilla con la tarjeta): la mayoría de
# respuestas serán felicitaciones o agradecimientos; esas se contestan en
# código con un agradecimiento. Las preguntas o cualquier otro tema siguen
# su camino normal (Claude), y si piden pagar, las cuentas de abono.
MARCADOR_PLANTILLA_ANIVERSARIO = "[plantilla enviada: Saludo 49 aniversario (tarjeta)]"
# El saludo de Navidad y Año Nuevo 2027 (tarjeta) se trata igual: las felicitaciones
# se contestan con un agradecimiento fijo.
MARCADOR_PLANTILLA_NAVIDAD_TARJETA = "[plantilla enviada: Saludo Navidad y Año Nuevo 2027 (tarjeta)]"
MENSAJE_AGRADECIMIENTO_NAVIDAD = (
    "¡Muchas gracias por sus palabras! 🎄 Que pasen unas felices fiestas junto a "
    "su familia. Le adjuntamos las actas de la Gran Rifa Anual 2026 y del Sorteo "
    "del Buen Pagador 2026 (19 de diciembre), con los nombres de los ganadores 📎. "
    "Cualquier consulta, escríbanos por este medio."
)
# En CUALQUIER chat, quien pregunta por los resultados / ganadores / actas de los
# sorteos (Gran Rifa Anual y Buen Pagador 2026) recibe automáticamente las 2 actas.
MENSAJE_ACTAS_SORTEOS = (
    "Con gusto. Le adjuntamos las actas de la Gran Rifa Anual 2026 y del Sorteo "
    "del Buen Pagador 2026 (19 de diciembre), con los nombres de los ganadores 📎. "
    "Cualquier consulta, escríbanos por este medio."
)
# Prefijos: sorteo/sorteos/sorteado/sortearon..., rifa/rifas/rifado..., ganador/ganadora/ganado...
_PREFIJOS_SORTEO = ("sorte", "rifa", "rifo", "ganad")
# Palabras exactas: ¿gané?, ¿ganó?, ganaron, ganamos, acta(s).
_PALABRAS_SORTEO_EXACTAS = {"gane", "gano", "ganaron", "ganamos", "acta", "actas"}
# "buen pagador" solo cuenta con palabras del sorteo (también es un tema de créditos).
_PALABRAS_PREMIO_PAGADOR = {"bono", "bonos", "vale", "vales", "premio", "premios", "pavo", "pavos"}
# "resultado(s)" solo cuenta si el mensaje no habla de otro trámite.
_PALABRAS_OTRO_TRAMITE = {
    "credito", "creditos", "prestamo", "prestamos", "solicitud", "solicitudes", "tramite",
    "tramites", "evaluacion", "aprobado", "aprobacion", "descuento", "descuentos", "pago", "pagos",
    "deposito", "saldo", "cuenta", "cuenta", "inscripcion", "ingreso", "analisis", "examen",
    "medico", "laboratorio", "odontologico", "reclamo", "planilla",
}


def pide_resultados_de_sorteos(texto: str) -> bool:
    """True si el mensaje se relaciona con los sorteos (rifa anual / buen pagador):
    resultados, quién ganó, ¿gané?, los ganadores, rifa, sorteo, actas, etc."""
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    palabras = set(re.findall(r"[a-z]+", "".join(c for c in t if not unicodedata.combining(c))))
    if any(p.startswith(_PREFIJOS_SORTEO) for p in palabras):
        return True
    if palabras & _PALABRAS_SORTEO_EXACTAS:
        return True
    if "pagador" in palabras and palabras & _PALABRAS_PREMIO_PAGADOR:
        return True
    if palabras & {"resultado", "resultados"} and not palabras & _PALABRAS_OTRO_TRAMITE:
        return True
    return False
MENSAJE_AGRADECIMIENTO_ANIVERSARIO = (
    "¡Muchas gracias por sus palabras! 🎉 Seguimos trabajando por el bienestar "
    "de usted y su familia. Cualquier consulta, escríbanos por este medio."
)
_PALABRAS_FELICITACION = {
    "felicidades", "felicitaciones", "felicito", "felicitamos", "feliz", "gracias",
    "bendiciones", "bendiga", "bendecida", "bendecido", "saludos", "aniversario",
    "enhorabuena", "exitos", "exito", "adelante", "igualmente", "orgullo", "cumpleanos",
    "navidad", "navidenas", "fiestas", "prospero", "bendecido", "familia", "amen",
}


def _es_primera_respuesta_a_aniversario(historial: list[dict]) -> bool:
    return bool(historial) and historial[-1]["content"].startswith(MARCADOR_PLANTILLA_ANIVERSARIO)


def _es_primera_respuesta_a_navidad_tarjeta(historial: list[dict]) -> bool:
    return bool(historial) and historial[-1]["content"].startswith(MARCADOR_PLANTILLA_NAVIDAD_TARJETA)


def _es_felicitacion(texto: str) -> bool:
    """Mensaje corto, sin preguntas, con alguna palabra de felicitación/agradecimiento."""
    if "?" in (texto or ""):
        return False
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    palabras = re.findall(r"[a-z]+", "".join(c for c in t if not unicodedata.combining(c)))
    return 0 < len(palabras) <= 25 and any(p in _PALABRAS_FELICITACION for p in palabras)


def _es_primera_respuesta_a_morosidad(historial: list[dict]) -> bool:
    return bool(historial) and historial[-1]["content"].startswith(
        MARCADOR_PLANTILLA_MOROSIDAD
    )


def _es_primera_respuesta_a_navidad_o_rifa(historial: list[dict]) -> bool:
    """
    True si lo último que recibió el socio, antes de este mensaje, fue
    justo el envío masivo de Campaña Navidad o de Números Rifa Navideña
    — sin importar qué haya pasado antes en la conversación. Exigir que
    *todo* el historial fueran marcadores de esta plantilla fallaba con
    cualquier socio que ya hubiera escrito antes por otro motivo (el
    caso normal, no la excepción), mandando la respuesta a Claude en vez
    de a este flujo determinístico — causa del bug donde el bot no
    enviaba el paquete y derivaba a un asesor.
    """
    if not historial:
        return False
    ultimo = historial[-1]["content"]
    return ultimo.startswith(MARCADOR_PLANTILLA_NAVIDAD) or ultimo.startswith(
        MARCADOR_PLANTILLA_RIFA_NUMEROS
    )


PALABRAS_SOLICITUD_INFO_RECORDATORIO = (
    "cuenta", "cuentas", "pagar", "pago", "monto", "informacion",
    "información", "deuda", "abono", "banco", "numero", "número",
    "cuanto", "cuánto", "descuento", "planilla", "cuota",
)


def _es_solicitud_info_clara_recordatorio(texto: str) -> bool:
    t = (texto or "").strip().lower()
    return any(p in t for p in PALABRAS_SOLICITUD_INFO_RECORDATORIO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Inicializa la base de datos al arrancar el servidor."""
    await inicializar_db()
    logger.info("Base de datos inicializada")
    logger.info(f"Servidor AgentKit corriendo en puerto {PORT}")
    logger.info(f"Proveedor de WhatsApp: {proveedor.__class__.__name__}")
    yield


app = FastAPI(
    title="AgentKit — WhatsApp AI Agent",
    version="1.0.0",
    lifespan=lifespan
)
app.include_router(admin_router)


@app.get("/")
async def health_check():
    """Endpoint de salud para Railway/monitoreo."""
    return {"status": "ok", "service": "agentkit", "version": os.getenv("RAILWAY_GIT_COMMIT_SHA", "")[:7]}


@app.get("/webhook")
async def webhook_verificacion(request: Request):
    """Verificación GET del webhook (requerido por Meta Cloud API, no-op para otros)."""
    resultado = await proveedor.validar_webhook(request)
    if resultado is not None:
        return PlainTextResponse(str(resultado))
    return {"status": "ok"}


@app.post("/webhook")
async def webhook_handler(request: Request):
    """
    Recibe mensajes de WhatsApp via el proveedor configurado.
    Procesa el mensaje, genera respuesta con Claude y la envía de vuelta.
    """
    try:
        # Parsear webhook — el proveedor normaliza el formato
        mensajes = await proveedor.parsear_webhook(request)

        for msg in mensajes:
            # Ignorar mensajes propios (los que envió el propio agente)
            if msg.es_propio:
                continue

            # Números bloqueados (config/numeros_bloqueados.txt): se ignoran
            # por completo, sin responder ni guardar el mensaje.
            if esta_bloqueado(msg.telefono):
                logger.info(f"Mensaje ignorado: {msg.telefono} esta bloqueado")
                continue

            # Meta reportó que un envío nuestro (plantilla, documento, texto)
            # NO se pudo entregar de verdad, aunque la API lo haya aceptado
            # en su momento (ej. fuera de la ventana de 24h, plantilla
            # rechazada). Lo dejamos como mensaje visible en el chat para
            # que el equipo se entere sin tener que revisar logs.
            if msg.tipo == "estado_fallido":
                logger.warning(f"Registrando entrega fallida a {msg.telefono}: {msg.texto}")
                await guardar_mensaje(
                    msg.telefono, "sistema", f"⚠️ No se pudo entregar un mensaje anterior: {msg.texto}"
                )
                continue

            # Documentos/imágenes (ej. comprobantes de pago): respuesta fija,
            # sin pasar por Claude, para garantizar el mensaje exacto.
            if msg.tipo in ("document", "image"):
                logger.info(f"Adjunto ({msg.tipo}) de {msg.telefono}")
                respuesta = MENSAJE_COMPROBANTE_RECIBIDO
                registro = msg.texto or f"[{msg.tipo} adjunto sin descripción]"

                # Descargar y guardar el archivo real para que el equipo
                # pueda verlo/descargarlo desde el panel /admin.
                if msg.media_id:
                    descarga = await proveedor.descargar_media(msg.media_id)
                    if descarga:
                        contenido_bytes, mime_type = descarga
                        nombre_archivo = msg.nombre_archivo or f"adjunto_{msg.mensaje_id}"
                        adjunto_id = await guardar_adjunto(
                            msg.telefono, nombre_archivo, mime_type, contenido_bytes
                        )
                        etiqueta = f"[[adjunto:{adjunto_id}]]"
                        registro = f"{etiqueta} {registro}".strip()
                    else:
                        logger.error(f"No se pudo descargar el adjunto {msg.media_id} de {msg.telefono}")

                await guardar_mensaje(msg.telefono, "user", registro)
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                logger.info(f"Respuesta a {msg.telefono}: {respuesta}")
                continue

            # Botón "Sí, hablar con un asesor": escalamos DIRECTO, sin pasar
            # por Claude, para garantizar que siempre funcione igual.
            if msg.tipo == "boton" and msg.boton_id.split("|", 1)[0] == "asesor_si":
                logger.info(f"Boton 'asesor_si' presionado por {msg.telefono}")
                # El id del botón puede traer, tras "|", la consulta ya redactada
                # para dejarla escrita en el link del asesor; si no (botones
                # viejos), se usa lo último que escribió el socio.
                frase = msg.boton_id.partition("|")[2]
                ultimo = "" if frase else _ultimo_texto_del_socio(await obtener_historial(msg.telefono))
                respuesta = _mensaje_asesor_confirmado()
                await guardar_mensaje(msg.telefono, "user", f"[botón] {msg.texto or 'Sí'}")
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_derivacion(
                    msg.telefono, respuesta, botones_asesores(texto_para_asesor(frase, ultimo))
                )
                logger.info(f"Respuesta a {msg.telefono}: {respuesta}")
                continue

            # Botón "No": lo tratamos como un pedido de volver al menú, y
            # sigue el flujo normal de abajo (pasa por Claude como texto).
            if msg.tipo == "boton" and msg.boton_id == "asesor_no":
                msg.texto = "No, gracias. Muéstrame el menú."

            # Opción "Finalizar conversación" (Menú A, Menú B, o el menú
            # que se envía tras la plantilla de autorización): despedida
            # fija, sin pasar por Claude.
            if msg.tipo == "boton" and (msg.texto or "").strip() == "Finalizar conversación":
                logger.info(f"'Finalizar conversación' elegido por {msg.telefono}")
                respuesta = MENSAJE_DESPEDIDA
                await guardar_mensaje(msg.telefono, "user", f"[opción de menú] {msg.texto}")
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                logger.info(f"Respuesta a {msg.telefono}: {respuesta}")
                continue

            # Mensajes de texto vacíos: no hay nada que procesar
            if not msg.texto:
                continue

            logger.info(f"Mensaje de {msg.telefono}: {msg.texto}")

            # Si la conversación ya está en manos de un humano, el bot NO
            # responde — solo guarda el mensaje para que el equipo lo vea
            # y conteste desde el panel /admin, en el mismo chat.
            if await esta_en_modo_humano(msg.telefono):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                logger.info(f"{msg.telefono} esta en modo humano, el bot no responde")
                continue

            # Obtener historial ANTES de guardar el mensaje actual
            # (brain.py agrega el mensaje actual, evitando duplicados)
            historial = await obtener_historial(msg.telefono)

            # Pregunta por los resultados / ganadores / actas de los sorteos 2026:
            # se envían automáticamente las 2 actas en PDF, en cualquier chat.
            if pide_resultados_de_sorteos(msg.texto) and not expresa_intencion_de_pago(msg.texto):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                respuesta = MENSAJE_ACTAS_SORTEOS
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                await _enviar_documentos(
                    msg.telefono, resolver_actas_sorteos_2026(),
                    "pregunta por resultados de sorteos", "actas de los sorteos 2026",
                )
                logger.info(f"Respuesta a {msg.telefono} (resultados de sorteos): actas enviadas")
                continue

            # Primera respuesta a la plantilla de autorización de info:
            # manejo 100% determinístico, sin pasar por Claude (ver nota
            # arriba en MARCADOR_PLANTILLA_AUTORIZACION).
            if _es_primera_respuesta_a_autorizacion(historial):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                if _es_negativa_clara(msg.texto):
                    respuesta = MENSAJE_NEGATIVA_AUTORIZACION
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                elif not _es_positiva_clara_autorizacion(msg.texto):
                    respuesta = MENSAJE_NO_RECONOCIDO_PLANTILLA
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                else:
                    await _enviar_documentos(
                        msg.telefono, resolver_info_institucional(),
                        "respuesta a autorización", "paquete de información",
                    )
                    respuesta = MENSAJE_INFO_AUTORIZACION_ENVIADA
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                    await proveedor.enviar_lista(msg.telefono, MENU_B_TEXTO, MENU_B_BOTON, MENU_B_FILAS)
                logger.info(f"Respuesta a {msg.telefono} (autorizacion info): {respuesta}")
                continue

            # Primera respuesta a la plantilla de recordatorio de pago:
            # manejo 100% determinístico, sin pasar por Claude (ver nota
            # arriba en MARCADOR_PLANTILLA_RECORDATORIO).
            if _es_primera_respuesta_a_recordatorio(historial):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                if _es_reclamo_ya_pago(msg.texto):
                    respuesta = MENSAJE_YA_PAGO_RECORDATORIO
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                elif _es_agradecimiento_simple(msg.texto):
                    respuesta = MENSAJE_AGRADECIMIENTO_RECORDATORIO
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                elif not (_es_solicitud_info_clara_recordatorio(msg.texto) or expresa_intencion_de_pago(msg.texto)):
                    respuesta = MENSAJE_NO_RECONOCIDO_PLANTILLA
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                else:
                    await _enviar_cuentas_de_abono(msg.telefono, "respuesta a recordatorio de pago")
                    respuesta = MENSAJE_CUENTAS_ABONO_RECORDATORIO
                    await guardar_mensaje(msg.telefono, "assistant", respuesta)
                    await _enviar_texto(msg.telefono, respuesta)
                logger.info(f"Respuesta a {msg.telefono} (recordatorio pago): {respuesta}")
                continue

            # Primera respuesta a los envíos masivos de Campaña Navidad o
            # de Números Rifa Navideña: cualquier respuesta del socio
            # dispara el mismo paquete + contactos, manejo 100%
            # determinístico, sin pasar por Claude (ver nota arriba en
            # MARCADOR_PLANTILLA_NAVIDAD).
            if _es_primera_respuesta_a_navidad_o_rifa(historial):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await _enviar_documentos(
                    msg.telefono, resolver_paquete_navidad(),
                    "respuesta a campaña navidad / rifa", "láminas de la Campaña Navideña",
                )
                pide_pagar = expresa_intencion_de_pago(msg.texto)
                if pide_pagar:
                    await _enviar_cuentas_de_abono(msg.telefono, "respuesta a campaña navidad / rifa")
                respuesta = MENSAJE_NAVIDAD_SI
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                if pide_pagar:
                    await guardar_mensaje(msg.telefono, "assistant", MENSAJE_CUENTAS_ABONO_VOUCHER)
                    await proveedor.enviar_mensaje(msg.telefono, MENSAJE_CUENTAS_ABONO_VOUCHER)
                logger.info(f"Respuesta a {msg.telefono} (campaña navidad / rifa): {respuesta}")
                continue

            # Respuesta a un aviso de morosidad: siempre a los asesores; si
            # además dice que quiere pagar o pide la cuenta, se le envían
            # también las cuentas de abono (ese mensaje ya trae los links).
            if _es_primera_respuesta_a_morosidad(historial):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                if expresa_intencion_de_pago(msg.texto):
                    await _enviar_cuentas_de_abono(msg.telefono, "respuesta a aviso de morosidad")
                    respuesta = MENSAJE_CUENTAS_ABONO_AUTOMATICO
                else:
                    respuesta = MENSAJE_MOROSIDAD_DERIVACION
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                logger.info(f"Respuesta a {msg.telefono} (aviso de morosidad): {respuesta}")
                continue

            # Respuesta al saludo de Navidad y Año Nuevo (tarjeta): felicitación
            # o agradecimiento -> agradecimiento fijo.
            # Junto con el agradecimiento van las actas de los sorteos del 19-12-2026.
            if (_es_primera_respuesta_a_navidad_tarjeta(historial) and _es_felicitacion(msg.texto)
                    and not expresa_intencion_de_pago(msg.texto)):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                respuesta = MENSAJE_AGRADECIMIENTO_NAVIDAD
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                await _enviar_documentos(
                    msg.telefono, resolver_actas_sorteos_2026(),
                    "saludo navidad tarjeta", "actas de los sorteos 2026",
                )
                logger.info(f"Respuesta a {msg.telefono} (saludo navidad tarjeta): {respuesta}")
                continue

            # Respuesta al saludo de aniversario: una felicitación o
            # agradecimiento se contesta con un agradecimiento fijo.
            if (_es_primera_respuesta_a_aniversario(historial) and _es_felicitacion(msg.texto)
                    and not expresa_intencion_de_pago(msg.texto)):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                respuesta = MENSAJE_AGRADECIMIENTO_ANIVERSARIO
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                logger.info(f"Respuesta a {msg.telefono} (saludo aniversario): {respuesta}")
                continue

            # Intención de pago en cualquier otra conversación (pide número
            # de cuenta, dónde/cómo pagar, dice que quiere pagar...): se
            # envían las cuentas de abono automáticamente, sin pasar por Claude.
            if expresa_intencion_de_pago(msg.texto) and not _cuentas_ya_enviadas(historial):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await _enviar_cuentas_de_abono(msg.telefono, "intención de pago")
                respuesta = MENSAJE_CUENTAS_ABONO_AUTOMATICO
                await guardar_mensaje(msg.telefono, "assistant", respuesta)
                await _enviar_texto(msg.telefono, respuesta)
                logger.info(f"Respuesta a {msg.telefono} (intención de pago): cuentas de abono enviadas")
                continue

            # Generar respuesta con Claude (puede incluir documentos a enviar
            # o pedir escalar la conversación a un humano)
            resultado = await generar_respuesta(msg.texto, historial)
            respuesta = resultado["texto"]
            documentos = resultado.get("documentos", [])

            # Guardar mensaje del usuario Y respuesta del agente en memoria
            await guardar_mensaje(msg.telefono, "user", msg.texto)
            await guardar_mensaje(msg.telefono, "assistant", respuesta)

            # Enviar los documentos primero (si los hay), luego el texto
            enviados_ok = []
            for doc in documentos:
                enviado = await proveedor.enviar_documento(
                    msg.telefono, doc["ruta"], doc["nombre_archivo"]
                )
                if enviado:
                    enviados_ok.append(doc["nombre_archivo"])
                else:
                    logger.error(f"No se pudo enviar el documento {doc['nombre_archivo']} a {msg.telefono}")
                    await guardar_mensaje(
                        msg.telefono, "sistema",
                        f"⚠️ No se pudo enviar el documento \"{doc['nombre_archivo']}\".",
                    )
            if enviados_ok:
                await guardar_mensaje(
                    msg.telefono, "assistant",
                    "[documentos enviados automáticamente] " + ", ".join(enviados_ok),
                )

            # Enviar respuesta por WhatsApp via el proveedor
            if resultado.get("asesores"):
                await _enviar_derivacion(msg.telefono, respuesta, resultado["asesores"])
            else:
                await _enviar_texto(msg.telefono, respuesta)

            # Si Claude pidió mostrar los botones Sí/No (ej. para ofrecer
            # hablar con un asesor), los enviamos como mensaje aparte.
            botones = resultado.get("botones")
            if botones:
                await proveedor.enviar_botones(
                    msg.telefono, botones["mensaje"], botones["opciones"]
                )

            # Si Claude pidió mostrar un menú de opciones táctil (ej. el
            # menú principal, tipos de crédito, productos del bazar), lo
            # enviamos como mensaje aparte.
            lista = resultado.get("lista")
            if lista:
                await proveedor.enviar_lista(
                    msg.telefono, lista["texto"], lista["texto_boton"], lista["filas"]
                )

            logger.info(f"Respuesta a {msg.telefono}: {respuesta}")

            # Si Claude pidió escalar, el socio ya recibió los links de los
            # asesores (texto fijo de brain.py). NO se activa el modo humano:
            # antes el bot quedaba mudo y el socio se quedaba escribiendo sin
            # respuesta si nadie contestaba desde el panel.
            if resultado.get("escalar"):
                logger.info(f"Conversacion con {msg.telefono} derivada a los asesores por WhatsApp: {resultado.get('motivo_escalamiento', '')}")

        return {"status": "ok"}

    except Exception as e:
        logger.error(f"Error en webhook: {e}")
        raise HTTPException(status_code=500, detail=str(e))
