"""
Subproceso 4d (Evaluación 3): RECEPCIÓN Y CLASIFICACIÓN de respuestas por IMAP.

    py scripts/clasificar_respuestas.py            (clasifica y mueve)
    py scripts/clasificar_respuestas.py --solo-leer  (muestra qué haría, sin mover)

1. Se conecta por IMAP (SSL, 993) a la cuenta del curso (config.json).
2. Busca en la bandeja de entrada los correos con "[RPA-TF #n]" en el asunto:
   son respuestas a los correos que envió el performer.
3. Lee SOLO lo que escribió quien responde. El texto citado del correo
   original se descarta, porque incluye "APROBADO o RECHAZADO" y
   confundiría la decisión.
4. Decide:
     - APROBADO  -> dice "aprobado" (o "apruebo") y no "rechazado"
     - RECHAZADO -> dice "rechazado" (o "rechazo") y no "aprobado"
     - REVISAR   -> dice las dos, ninguna, o no trae un código de caso
5. Mueve el correo a la carpeta RPA_APROBADO, RPA_RECHAZADO o RPA_REVISAR
   (las crea si no existen) y anota la decisión en el tracker de la cola.
6. (Examen final) Si la respuesta NO es APROBADO ni RECHAZADO, el robot le
   contesta a quien escribió: le recuerda que solo se acepta APROBADO o
   RECHAZADO y que cualquier otro texto no se toma en cuenta. Para no caer
   en bucles ni en spam:
     - máximo ``max_recordatorios`` avisos por caso (config.json, 2 por
       defecto); después el caso queda para revisión manual, sin más correos;
     - no contesta respuestas automáticas (fuera de oficina, auto-reply);
     - no contesta si el caso ya tiene una decisión válida (no la pisa);
     - si el aviso no se pudo enviar, deja la respuesta en la bandeja para
       intentarlo en la próxima ejecución.
7. (Examen final) Solo vale la respuesta del responsable: el remitente debe
   ser el destinatario del caso (o alguien de ``correo.autorizados`` o el
   supervisor). Si escribe otra persona, su decisión no se registra, no se
   le contesta y el correo queda en RPA_REVISAR.
8. (Examen final) Recordatorio por falta de respuesta: los casos enviados que
   siguen sin decisión válida después de ``correo.horas_sin_respuesta`` horas
   reciben un recordatorio (cuenta en el mismo máximo de avisos). Agotados
   los avisos, el caso se escala UNA vez al supervisor para revisión manual.

Los correos ya clasificados salen de la bandeja de entrada, así que
ejecutarlo de nuevo no los procesa dos veces.

stdout: UNA línea JSON con el resumen. Salida 0 si pudo revisar la bandeja,
2 si no pudo conectarse.
"""

from __future__ import annotations

import argparse
import email
import imaplib
import json
import re
import ssl
import sys
import time
import unicodedata
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from src.bitacora import Bitacora, crear_id_ejecucion  # noqa: E402
from src.canales_correo import PATRON_CODIGO, CanalSMTP, codigo_caso  # noqa: E402
from src.cola_correos import abrir_cola  # noqa: E402
from src.config_correo import cargar_config_correo, describir  # noqa: E402

APROBADO, RECHAZADO, REVISAR = "APROBADO", "RECHAZADO", "REVISAR"
CARPETAS = {APROBADO: "RPA_APROBADO", RECHAZADO: "RPA_RECHAZADO", REVISAR: "RPA_REVISAR"}

# Dónde empieza el texto citado en las respuestas de Gmail, Outlook,
# Thunderbird, webmails y celulares.
MARCAS_CITA = [
    re.compile(r"^\s*>"),
    re.compile(r"^\s*(el|on)\b.*(escribi[oó]|wrote)\s*:?\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*(mensaje original|original message|forwarded message|mensaje reenviado)", re.IGNORECASE),
    re.compile(r"^\s*_{5,}\s*$"),
    re.compile(r"^\s*(de|from|enviado|sent)\s*:", re.IGNORECASE),
]
ENCABEZADO_PARTIDO = re.compile(r"^\s*(el|on)\s+\S+.*\d", re.IGNORECASE)  # "El lun, 7 dic. 2026 ..." / "On Mon, Dec 7, 2026 ..."
PALABRAS_APROBADO = re.compile(r"\b(aprobado|aprobada|apruebo)\b")
PALABRAS_RECHAZADO = re.compile(r"\b(rechazado|rechazada|rechazo)\b")


# --------------------------------------------------------------------- lógica pura

def sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn").lower()


def texto_propio(cuerpo: str) -> str:
    """Devuelve solo lo que escribió quien responde (antes del texto citado)."""
    propio = []
    lineas = cuerpo.splitlines()
    for i, linea in enumerate(lineas):
        if any(marca.search(linea) for marca in MARCAS_CITA):
            break
        # Gmail corta su encabezado en 2 o 3 líneas: "El lun, 7 dic. 2026 ... <correo>" / "escribió:"
        if ENCABEZADO_PARTIDO.match(linea):
            siguiente = " ".join([linea, *lineas[i + 1:i + 3]])
            if MARCAS_CITA[1].search(siguiente.replace("\n", " ")) or re.search(
                    r"(escribi[oó]|wrote)\s*:", siguiente, re.IGNORECASE):
                break
        propio.append(linea)
    return "\n".join(propio).strip()


def decidir(asunto: str, cuerpo: str) -> str:
    """APROBADO, RECHAZADO o REVISAR según el asunto y el texto propio."""
    asunto_limpio = PATRON_CODIGO.sub(" ", asunto or "")
    texto = sin_tildes(f"{asunto_limpio}\n{texto_propio(cuerpo or '')}")
    aprueba = bool(PALABRAS_APROBADO.search(texto))
    rechaza = bool(PALABRAS_RECHAZADO.search(texto))
    if aprueba and not rechaza:
        return APROBADO
    if rechaza and not aprueba:
        return RECHAZADO
    return REVISAR


def cuerpo_texto(mensaje) -> str:
    parte = mensaje.get_body(preferencelist=("plain", "html"))
    if parte is None:
        return ""
    contenido = parte.get_content()
    if parte.get_content_type() == "text/html":
        # Respaldo simple si el correo solo trae HTML: saltos de línea por
        # bloques y sin etiquetas, suficiente para encontrar una palabra.
        contenido = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", contenido)
        contenido = re.sub(r"(?is)<blockquote.*", "", contenido)
        contenido = re.sub(r"<[^>]+>", " ", contenido)
    return contenido


ASUNTOS_AUTOMATICOS = re.compile(
    r"^\s*(auto(matic)?[- ]?reply|respuesta autom[aá]tica|out of (the )?office|fuera de (la )?oficina|"
    r"automatic reply|undeliverable|no entregado|delivery status notification|mail delivery)",
    re.IGNORECASE,
)


def es_respuesta_automatica(mensaje) -> bool:
    """True si el correo lo escribió una máquina (fuera de oficina, rebote...): no se le contesta."""
    auto = str(mensaje.get("Auto-Submitted", "")).strip().lower()
    if auto and auto != "no":
        return True
    if mensaje.get("X-Autoreply") or mensaje.get("X-Autorespond") or mensaje.get("X-Auto-Response-Suppress"):
        return True
    if str(mensaje.get("Precedence", "")).strip().lower() in ("bulk", "junk", "auto_reply", "list"):
        return True
    asunto = PATRON_CODIGO.sub(" ", str(mensaje.get("Subject", ""))).strip()
    asunto = re.sub(r"^\s*((re|rv|fw|fwd)\s*:\s*)+", "", asunto, flags=re.IGNORECASE)
    return bool(ASUNTOS_AUTOMATICOS.match(asunto))


def recortar(texto: str, largo: int = 300) -> str:
    texto = " ".join((texto or "").split())
    return texto if len(texto) <= largo else texto[: largo - 1] + "…"


def armar_recordatorio(id_caso: int, lote: str | None, para: str, remitente: str, texto_recibido: str,
                       numero: int, maximo: int, responde_a: str | None = None) -> EmailMessage:
    """Correo que le explica al responsable que solo vale APROBADO o RECHAZADO."""
    mensaje = EmailMessage()
    mensaje["From"] = remitente
    mensaje["To"] = para
    # Conserva el código del caso: así la próxima respuesta se reconoce igual. El asunto
    # NO lleva las palabras APROBADO/RECHAZADO: el clasificador también lee el asunto
    # de la respuesta, y si las trajera las dos, ninguna respuesta podría decidirse.
    mensaje["Subject"] = f"{codigo_caso(id_caso)} Su respuesta no fue válida: lea las instrucciones"
    mensaje["Date"] = formatdate(localtime=True)
    dominio = remitente.rsplit("@", 1)[-1] if "@" in remitente else "rpa-testfire.local"
    mensaje["Message-ID"] = make_msgid(domain=dominio)
    mensaje["X-RPA-Caso"] = str(id_caso)
    mensaje["Auto-Submitted"] = "auto-replied"  # buena práctica: otros robots no le contestan
    if responde_a:
        mensaje["In-Reply-To"] = responde_a
        mensaje["References"] = responde_a
    recibido = recortar(texto_recibido) or "(mensaje vacío)"
    final = ("Este es el último aviso: si la próxima respuesta tampoco es válida, el caso quedará "
             "marcado para revisión manual." if numero >= maximo else
             f"Aviso {numero} de {maximo}.")
    mensaje.set_content(
        "Hola,\n\n"
        f"Recibimos su respuesta al caso #{id_caso}{f' (lote {lote})' if lote else ''}:\n\n"
        f"    «{recibido}»\n\n"
        "El robot RPA TestFire solo acepta UNA de estas dos palabras:\n"
        "    APROBADO  -> las diferencias están revisadas y el caso se puede cerrar.\n"
        "    RECHAZADO -> las diferencias deben corregirse.\n\n"
        "Cualquier otro texto no se toma en cuenta y el caso sigue sin decisión.\n"
        "Por favor responda este mismo correo escribiendo solo APROBADO o RECHAZADO.\n\n"
        f"{final}\n\n"
        "Correo generado automáticamente por el RPA TestFire (proyecto académico ATY1102)."
    )
    return mensaje


def correo_base(direccion: str) -> str:
    """be.palmap+pc1@duocuc.cl -> be.palmap@duocuc.cl (los alias "+" llegan a la misma bandeja)."""
    direccion = (direccion or "").strip().lower()
    if "@" not in direccion:
        return direccion
    usuario, dominio = direccion.rsplit("@", 1)
    return f"{usuario.split('+', 1)[0]}@{dominio}"


def es_autorizado(remitente: str, caso: dict[str, Any], autorizados: set[str]) -> bool:
    """Solo decide el destinatario del caso (o alguien de la lista de autorizados)."""
    quien = correo_base(remitente)
    return quien == correo_base(caso.get("destinatario", "")) or quien in autorizados


def _mensaje_base(id_caso: int | None, para: str, remitente: str, asunto: str) -> EmailMessage:
    mensaje = EmailMessage()
    mensaje["From"] = remitente
    mensaje["To"] = para
    mensaje["Subject"] = asunto
    mensaje["Date"] = formatdate(localtime=True)
    dominio = remitente.rsplit("@", 1)[-1] if "@" in remitente else "rpa-testfire.local"
    mensaje["Message-ID"] = make_msgid(domain=dominio)
    if id_caso is not None:
        mensaje["X-RPA-Caso"] = str(id_caso)
    mensaje["Auto-Submitted"] = "auto-generated"
    return mensaje


def armar_recordatorio_inactividad(caso: dict[str, Any], remitente: str, horas: float,
                                   numero: int, maximo: int) -> EmailMessage:
    """Recordatorio al responsable que no ha contestado. El asunto no lleva APROBADO/RECHAZADO."""
    id_caso = caso["id"]
    mensaje = _mensaje_base(id_caso, caso["destinatario"], remitente,
                            f"{codigo_caso(id_caso)} Recordatorio: el caso sigue esperando su decisión")
    lote = f" (lote {caso['lote']})" if caso.get("lote") else ""
    final = ("Este es el último aviso: si no hay respuesta, el caso pasará al supervisor para revisión manual."
             if numero >= maximo else f"Aviso {numero} de {maximo}.")
    mensaje.set_content(
        "Hola,\n\n"
        f"El caso #{id_caso}{lote} le fue enviado hace más de {horas:g} horas y todavía no tiene una decisión.\n\n"
        "Revise el Excel del correo original y responda este mismo correo escribiendo solo:\n"
        "    APROBADO  -> las diferencias están revisadas y el caso se puede cerrar.\n"
        "    RECHAZADO -> las diferencias deben corregirse.\n\n"
        f"{final}\n\n"
        "Correo generado automáticamente por el RPA TestFire (proyecto académico ATY1102)."
    )
    return mensaje


def armar_escalamiento(caso: dict[str, Any], supervisor: str, remitente: str, motivo: str) -> EmailMessage:
    """Aviso único al supervisor. Sin el código [RPA-TF #id]: su respuesta no es una decisión del caso."""
    mensaje = _mensaje_base(None, supervisor, remitente,
                            f"[RPA TestFire] Caso {caso['id']} sin decisión: requiere revisión manual")
    lote = f" del lote {caso['lote']}" if caso.get("lote") else ""
    mensaje.set_content(
        "Hola,\n\n"
        f"El caso {caso['id']}{lote} no tiene una decisión válida: {motivo}.\n\n"
        f"    Responsable: {caso.get('destinatario')}\n"
        f"    Avisos enviados: {caso.get('recordatorios') or 0}\n"
        f"    Última respuesta: {caso.get('respuesta') or 'ninguna'}\n\n"
        "El robot no enviará más correos por este caso. Queda para revisión manual.\n\n"
        "Correo generado automáticamente por el RPA TestFire (proyecto académico ATY1102)."
    )
    return mensaje


class RecordadorSMTP:
    """Envía los avisos por el mismo servidor SMTP del performer (una conexión por ejecución)."""

    def __init__(self, config: dict[str, Any]):
        self.canal = CanalSMTP(config)
        self.remitente = config["remitente"]

    def enviar(self, mensaje: EmailMessage) -> None:
        if self.canal._smtp is None:  # noqa: SLF001 (misma conexión y manejo de errores del canal)
            self.canal._conectar()  # noqa: SLF001
        self.canal._smtp.send_message(mensaje)  # noqa: SLF001

    def cerrar(self) -> None:
        self.canal.cerrar()


# --------------------------------------------------------------------------- IMAP

def _q(nombre: str) -> str:
    return '"' + nombre.replace("\\", "\\\\").replace('"', '\\"') + '"'


class BuzonIMAP:
    PATRON_LIST = re.compile(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<nombre>.+)')

    def __init__(self, config: dict[str, Any], conexion=None, timeout: int = 30):
        if conexion is None:
            if config.get("ssl", True):
                conexion = imaplib.IMAP4_SSL(config["imap_servidor"], config["imap_puerto"],
                                             ssl_context=ssl.create_default_context(), timeout=timeout)
            else:
                conexion = imaplib.IMAP4(config["imap_servidor"], config["imap_puerto"], timeout=timeout)
            conexion.login(config["usuario"], config["clave"])
        self.imap = conexion
        self._resueltas: dict[str, str] = {}

    def cerrar(self) -> None:
        try:
            self.imap.logout()
        except Exception:
            pass

    def buscar_respuestas(self) -> list[bytes]:
        estado, _ = self.imap.select("INBOX")
        if estado != "OK":
            raise RuntimeError("No se pudo abrir la bandeja de entrada.")
        estado, datos = self.imap.uid("SEARCH", None, "SUBJECT", '"RPA-TF"')
        if estado != "OK":
            raise RuntimeError("La búsqueda IMAP falló.")
        return (datos[0] or b"").split()

    def leer(self, uid: bytes):
        estado, datos = self.imap.uid("FETCH", uid, "(BODY.PEEK[])")
        if estado != "OK" or not datos or not isinstance(datos[0], tuple):
            raise RuntimeError(f"No se pudo leer el correo UID {uid.decode()}.")
        return email.message_from_bytes(datos[0][1], policy=policy.default)

    def _carpetas_existentes(self) -> tuple[list[str], str]:
        estado, datos = self.imap.list()
        nombres, delimitador = [], "/"
        for linea in datos or []:
            if not linea:
                continue
            m = self.PATRON_LIST.match(linea.decode(errors="replace"))
            if not m:
                continue
            if m.group("delim") != "NIL":
                delimitador = m.group("delim").strip('"') or delimitador
            nombres.append(m.group("nombre").strip().strip('"'))
        return nombres, delimitador

    def carpeta(self, nombre: str) -> str:
        """Nombre real de la carpeta en el servidor (la crea si no existe)."""
        if nombre in self._resueltas:
            return self._resueltas[nombre]
        existentes, delimitador = self._carpetas_existentes()
        # Algunos servidores (cPanel, Courier) solo aceptan carpetas bajo INBOX.
        candidatas = [nombre, f"INBOX{delimitador}{nombre}"]
        real = next((c for c in candidatas if c in existentes), None)
        if real is None:
            for candidata in candidatas:
                estado, _ = self.imap.create(_q(candidata))
                if estado == "OK":
                    self.imap.subscribe(_q(candidata))
                    real = candidata
                    break
        if real is None:
            raise RuntimeError(f"No se pudo crear la carpeta {nombre} en el servidor.")
        self._resueltas[nombre] = real
        return real

    def mover(self, uid: bytes, carpeta: str) -> None:
        destino = _q(self.carpeta(carpeta))
        capacidades = getattr(self.imap, "capabilities", ())
        if "MOVE" in capacidades:
            estado, _ = self.imap.uid("MOVE", uid, destino)
            if estado == "OK":
                return
        estado, _ = self.imap.uid("COPY", uid, destino)
        if estado != "OK":
            raise RuntimeError(f"No se pudo copiar a {carpeta}.")
        self.imap.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        self.imap.expunge()


# --------------------------------------------------------------------- proceso

def clasificar(buzon: BuzonIMAP, cola: ColaCorreos, propio: str, bitacora: Bitacora,
               solo_leer: bool = False, maximo: int = 200, recordador=None,
               max_recordatorios: int = 2, autorizados: set[str] | None = None,
               supervisor: str | None = None, horas_sin_respuesta: float | None = None) -> dict[str, Any]:
    """
    autorizados: None desactiva la validación del remitente; un set (aunque
    esté vacío) la activa: vale el destinatario del caso más esas direcciones.
    horas_sin_respuesta: None desactiva el recordatorio por falta de respuesta.
    """
    resumen = {"revisados": 0, APROBADO: 0, RECHAZADO: 0, REVISAR: 0, "sin_caso": 0,
               "omitidos_propios": 0, "errores": 0, "recordatorios": 0, "escalados": 0,
               "ignorados": 0, "no_autorizados": 0, "recordatorios_sin_respuesta": 0,
               "escalados_supervisor": 0, "detalle": []}
    autorizados_base = None if autorizados is None else {correo_base(a) for a in autorizados if a}
    if autorizados_base is not None and supervisor:
        autorizados_base.add(correo_base(supervisor))
    avisados: set[int] = set()  # casos que ya recibieron un correo en esta ejecución
    for uid in buzon.buscar_respuestas()[:maximo]:
        try:
            mensaje = buzon.leer(uid)
            asunto = str(mensaje.get("Subject", ""))
            remitente = parseaddr(str(mensaje.get("From", "")))[1].lower()
            if remitente == propio.lower():
                # Copia de un correo que mandó el propio robot: no es una respuesta.
                resumen["omitidos_propios"] += 1
                continue
            resumen["revisados"] += 1
            codigo = PATRON_CODIGO.search(asunto)
            decision = decidir(asunto, cuerpo_texto(mensaje)) if codigo else REVISAR
            try:
                fecha = parsedate_to_datetime(str(mensaje["Date"])).isoformat(timespec="seconds")
            except (TypeError, ValueError):
                fecha = time.strftime("%Y-%m-%dT%H:%M:%S")

            id_caso = int(codigo.group(1)) if codigo else None
            caso = cola.obtener(id_caso) if id_caso is not None and hasattr(cola, "obtener") else None
            accion = None  # qué se hizo con una respuesta no válida

            if caso is not None and autorizados_base is not None and not es_autorizado(remitente, caso, autorizados_base):
                # Escribió alguien que no es el responsable: no decide y no se le contesta.
                resumen["no_autorizados"] += 1
                if not solo_leer:
                    buzon.mover(uid, CARPETAS[REVISAR])
                resumen["detalle"].append({"caso": id_caso, "de": remitente, "decision": "NO_AUTORIZADO",
                                           "asunto": asunto[:120]})
                bitacora.advertencia("Recepción: caso %s, respuesta de %s, que no es el responsable (%s): "
                                     "no se toma en cuenta%s.", id_caso, remitente, caso.get("destinatario"),
                                     "" if solo_leer else ", movida a RPA_REVISAR")
                continue

            if decision == REVISAR and caso is not None:
                accion = _responder_no_valida(cola, mensaje, caso, remitente, propio, recordador,
                                              max_recordatorios, solo_leer, bitacora, supervisor)
                if accion in ("recordatorio", "escalado"):
                    avisados.add(id_caso)
                if accion == "reintentar":
                    # El aviso no salió: la respuesta se queda en la bandeja para la próxima ejecución.
                    resumen["errores"] += 1
                    continue
                resumen[{"recordatorio": "recordatorios", "escalado": "escalados"}.get(accion, "ignorados")] += 1

            en_cola = False
            if not solo_leer:
                if id_caso is not None:
                    if accion == "ya_decidido":
                        en_cola = True  # no se pisa la decisión válida que ya tenía el caso
                    else:
                        en_cola = cola.registrar_respuesta(id_caso, decision, remitente, fecha)
                buzon.mover(uid, CARPETAS[decision])
            if id_caso is None or (not solo_leer and not en_cola):
                resumen["sin_caso"] += 1
            resumen[decision] += 1
            resumen["detalle"].append({"caso": id_caso, "de": remitente, "decision": decision,
                                       "asunto": asunto[:120], **({"accion": accion} if accion else {})})
            bitacora.info("Recepción: caso %s de %s -> %s%s%s", id_caso, remitente, decision,
                          f" [{accion}]" if accion else "",
                          " (solo lectura)" if solo_leer else f", movido a {CARPETAS[decision]}")
        except Exception as error:  # un correo raro no detiene la clasificación
            resumen["errores"] += 1
            bitacora.advertencia("Recepción: no se pudo procesar el correo UID %s (%s). Sigue con el siguiente.",
                                 uid.decode(errors="replace"), error)

    if horas_sin_respuesta is not None and hasattr(cola, "sin_respuesta"):
        _recordar_sin_respuesta(cola, recordador, propio, bitacora, horas_sin_respuesta, max_recordatorios,
                                supervisor, avisados, solo_leer, resumen)
    return resumen


def _escalar(cola, caso: dict[str, Any], recordador, propio: str, supervisor: str | None, motivo: str,
             solo_leer: bool, bitacora: Bitacora) -> bool:
    """Avisa UNA vez al supervisor y marca el caso como escalado. True si quedó escalado."""
    if caso.get("escalado_en"):
        return False
    if solo_leer:
        bitacora.info("Recepción: caso %s se escalaría al supervisor (solo lectura).", caso["id"])
        return True
    if supervisor and recordador is not None:
        try:
            recordador.enviar(armar_escalamiento(caso, supervisor, propio, motivo))
        except Exception as error:
            bitacora.advertencia("Recepción: no se pudo avisar al supervisor por el caso %s (%s); "
                                 "se reintenta en la próxima ejecución.", caso["id"], error)
            return False
    cola.marcar_escalado(caso["id"])
    bitacora.advertencia("Recepción: caso %s escalado al supervisor %s: %s.", caso["id"],
                         supervisor or "(sin correo configurado)", motivo)
    return True


def _recordar_sin_respuesta(cola, recordador, propio: str, bitacora: Bitacora, horas: float, max_recordatorios: int,
                            supervisor: str | None, avisados: set[int], solo_leer: bool,
                            resumen: dict[str, Any]) -> None:
    """Recordatorio a los responsables que no contestan; agotados los avisos, escala al supervisor."""
    for caso in cola.sin_respuesta(horas):
        if caso["id"] in avisados:
            continue  # ya recibió un correo en esta misma ejecución
        try:
            enviados = int(caso.get("recordatorios") or 0)
            if enviados >= max_recordatorios:
                if _escalar(cola, caso, recordador, propio, supervisor,
                            f"sin respuesta válida después de {enviados} avisos", solo_leer, bitacora):
                    resumen["escalados_supervisor"] += 1
                continue
            if recordador is None:
                continue
            numero = enviados + 1
            if not solo_leer:
                recordador.enviar(armar_recordatorio_inactividad(caso, propio, horas, numero, max_recordatorios))
                cola.registrar_recordatorio(caso["id"])
            resumen["recordatorios_sin_respuesta"] += 1
            bitacora.info("Recepción: caso %s sin respuesta hace más de %g h -> recordatorio %s de %s a %s%s.",
                          caso["id"], horas, numero, max_recordatorios, caso["destinatario"],
                          " (solo lectura)" if solo_leer else "")
        except Exception as error:  # un caso que falla no detiene a los demás
            resumen["errores"] += 1
            bitacora.advertencia("Recepción: no se pudo enviar el recordatorio del caso %s (%s).", caso["id"], error)


def _responder_no_valida(cola, mensaje, caso: dict[str, Any], remitente: str, propio: str, recordador,
                         max_recordatorios: int, solo_leer: bool, bitacora: Bitacora,
                         supervisor: str | None = None) -> str:
    """
    Decide qué hacer con una respuesta que no es APROBADO ni RECHAZADO y, si
    corresponde, envía el aviso. Devuelve: recordatorio, escalado,
    ya_decidido, automatica, sin_recordador o reintentar.
    """
    id_caso = caso["id"]
    if caso.get("respuesta") in (APROBADO, RECHAZADO):
        bitacora.info("Recepción: caso %s ya estaba %s; la respuesta extra de %s no cambia la decisión.",
                      id_caso, caso["respuesta"], remitente)
        return "ya_decidido"
    if es_respuesta_automatica(mensaje):
        bitacora.info("Recepción: caso %s, respuesta automática de %s: no se contesta.", id_caso, remitente)
        return "automatica"
    enviados = int(caso.get("recordatorios") or 0)
    if enviados >= max_recordatorios:
        bitacora.advertencia("Recepción: caso %s sigue sin respuesta válida tras %s avisos: queda para "
                             "revisión manual (no se le envían más correos).", id_caso, enviados)
        _escalar(cola, caso, recordador, propio, supervisor,
                 f"respondió sin APROBADO ni RECHAZADO después de {enviados} avisos", solo_leer, bitacora)
        return "escalado"
    if recordador is None:
        return "sin_recordador"
    numero = enviados + 1
    if solo_leer:
        bitacora.info("Recepción: caso %s, se enviaría el aviso %s de %s a %s (solo lectura).",
                      id_caso, numero, max_recordatorios, remitente)
        return "recordatorio"
    aviso = armar_recordatorio(id_caso, caso.get("lote"), remitente, propio,
                               texto_propio(cuerpo_texto(mensaje)), numero, max_recordatorios,
                               responde_a=str(mensaje.get("Message-ID") or "") or None)
    try:
        recordador.enviar(aviso)
    except Exception as error:
        bitacora.advertencia("Recepción: no se pudo enviar el aviso del caso %s (%s). La respuesta queda "
                             "en la bandeja para reintentar.", id_caso, error)
        return "reintentar"
    cola.registrar_recordatorio(id_caso)
    bitacora.info("Recepción: caso %s, respuesta no válida de %s -> aviso %s de %s enviado.",
                  id_caso, remitente, numero, max_recordatorios)
    return "recordatorio"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clasifica las respuestas APROBADO/RECHAZADO por IMAP.")
    parser.add_argument("--solo-leer", action="store_true", help="No mueve correos ni toca el tracker")
    parser.add_argument("--max", type=int, default=200, help="Máximo de correos por ejecución")
    parser.add_argument("--cola", type=Path, default=None, help="SQLite local para pruebas")
    parser.add_argument("--id-ejecucion", default=None)
    parser.add_argument("--sin-sheets", action="store_true")
    parser.add_argument("--sin-recordatorios", action="store_true",
                        help="No enviar avisos ni recordatorios (solo clasificar)")
    parser.add_argument("--horas-sin-respuesta", type=float, default=None,
                        help="Horas sin respuesta antes de recordar (por defecto config.json o 24; 0 para la demo)")
    parser.add_argument("--sin-validar-remitente", action="store_true",
                        help="Acepta decisiones de cualquier remitente (solo para pruebas)")
    args = parser.parse_args(argv)

    bitacora = Bitacora(args.id_ejecucion or crear_id_ejecucion(), usar_sheets=not args.sin_sheets)
    inicio = time.perf_counter()
    try:
        config = cargar_config_correo()
        bitacora.info("Recepción: servidor %s", describir(config))
        buzon = BuzonIMAP(config)
    except imaplib.IMAP4.error as error:
        mensaje = f"El servidor IMAP rechazó usuario o clave ({error})."
        bitacora.evento("Recepción", "Clasificar respuestas", "Fallido", mensaje, inicio)
        print(json.dumps({"ok": False, "error": mensaje}, ensure_ascii=False))
        return 2
    except Exception as error:
        bitacora.evento("Recepción", "Clasificar respuestas", "Fallido", str(error), inicio)
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2

    recordador = None if args.sin_recordatorios else RecordadorSMTP(config)
    try:
        horas = (args.horas_sin_respuesta if args.horas_sin_respuesta is not None
                 else config.get("horas_sin_respuesta", 24))
        resumen = clasificar(buzon, abrir_cola(args.cola), config["remitente"], bitacora,
                             solo_leer=args.solo_leer, maximo=args.max, recordador=recordador,
                             max_recordatorios=int(config.get("max_recordatorios", 2)),
                             autorizados=None if args.sin_validar_remitente else set(config.get("autorizados") or []),
                             supervisor=config.get("supervisor"),
                             horas_sin_respuesta=None if args.sin_recordatorios else float(horas))
    finally:
        buzon.cerrar()
        if recordador is not None:
            recordador.cerrar()

    estado = "Advertencia" if resumen["errores"] else "Exitoso"
    bitacora.evento(
        "Recepción", "Clasificar respuestas" + (" (solo lectura)" if args.solo_leer else ""), estado,
        f"{resumen['revisados']} respuestas: {resumen[APROBADO]} aprobadas, {resumen[RECHAZADO]} rechazadas, "
        f"{resumen[REVISAR]} no válidas ({resumen['recordatorios']} avisos enviados, "
        f"{resumen['escalados']} a revisión manual), {resumen['no_autorizados']} de remitentes no autorizados, "
        f"{resumen['recordatorios_sin_respuesta']} recordatorios por falta de respuesta, "
        f"{resumen['escalados_supervisor']} escalados al supervisor, {resumen['errores']} con error",
        inicio, registros=resumen["revisados"],
    )
    print(json.dumps({"ok": True, "id_ejecucion": bitacora.id_ejecucion, **resumen}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
