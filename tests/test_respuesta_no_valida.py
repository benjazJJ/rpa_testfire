"""
Examen final: si el responsable contesta algo que no es APROBADO ni RECHAZADO,
el robot le responde pidiendo que conteste estrictamente una de las dos.
"""

import pytest

from scripts import clasificar_respuestas as cr
from src.bitacora import Bitacora
from src.cola_correos import ColaCorreos
from tests.test_correo_real import CFG, CITA_GMAIL, IMAPFalso, correo


class RecordadorFalso:
    def __init__(self, falla=None):
        self.enviados = []
        self.falla = falla

    def enviar(self, mensaje):
        if self.falla:
            raise self.falla
        self.enviados.append(mensaje)


@pytest.fixture
def cola(tmp_path):
    cola = ColaCorreos(tmp_path / "c.db")
    cola.encolar([{"clave_unica": f"L|{i}", "destinatario": "be.palmap@duocuc.cl", "asunto": "x",
                   "cuerpo": "y"} for i in range(1, 4)], "LOTE_X", "E")
    return cola


@pytest.fixture
def bitacora(tmp_path):
    return Bitacora("RPA_T", usar_sheets=False, carpeta_logs=tmp_path / "logs")


def clasificar(imap, cola, bitacora, recordador, **kw):
    return cr.clasificar(cr.BuzonIMAP(CFG, conexion=imap), cola, "robot@curso.cl", bitacora,
                         recordador=recordador, **kw)


def test_respuesta_no_valida_recibe_aviso_que_conserva_el_codigo(cola, bitacora):
    imap = IMAPFalso([correo(b"1", "Benjamin <be.palmap@duocuc.cl>", "RE: [RPA-TF #1] 9 excepciones",
                             "ok, lo reviso mañana" + CITA_GMAIL)])
    recordador = RecordadorFalso()
    r = clasificar(imap, cola, bitacora, recordador)

    assert r["recordatorios"] == 1 and r[cr.REVISAR] == 1
    aviso = recordador.enviados[0]
    assert aviso["To"] == "be.palmap@duocuc.cl"
    assert "[RPA-TF #1]" in aviso["Subject"]  # su próxima respuesta se reconoce igual
    # El asunto no trae las palabras clave: si no, la respuesta al aviso sería siempre ambigua.
    assert cr.decidir(f"RE: {aviso['Subject']}", "APROBADO") == cr.APROBADO
    texto = aviso.get_content()
    assert "APROBADO" in texto and "RECHAZADO" in texto
    assert "ok, lo reviso mañana" in texto  # le muestra lo que escribió
    assert "no se toma en cuenta" in texto
    assert aviso["Auto-Submitted"] == "auto-replied"
    caso = cola.obtener(1)
    assert (caso["respuesta"], caso["recordatorios"]) == ("REVISAR", 1)
    assert imap.carpetas["RPA_REVISAR"] == [b"1"]


def test_despues_del_maximo_no_envia_mas_y_queda_para_revision_manual(cola, bitacora):
    recordador = RecordadorFalso()
    for n in (1, 2, 3):
        imap = IMAPFalso([correo(str(n).encode(), "be.palmap@duocuc.cl", "RE: [RPA-TF #2] x", f"no se {n}")])
        r = clasificar(imap, cola, bitacora, recordador, max_recordatorios=2)
    assert len(recordador.enviados) == 2  # avisos 1 y 2; el tercero no
    assert r["escalados"] == 1 and r["recordatorios"] == 0
    assert "último aviso" in recordador.enviados[1].get_content()
    assert cola.obtener(2)["recordatorios"] == 2


def test_luego_contesta_bien_y_el_caso_queda_aprobado(cola, bitacora):
    recordador = RecordadorFalso()
    clasificar(IMAPFalso([correo(b"1", "be.palmap@duocuc.cl", "RE: [RPA-TF #3] x", "dale")]), cola, bitacora, recordador)
    r = clasificar(IMAPFalso([correo(b"2", "be.palmap@duocuc.cl",
                                     "RE: [RPA-TF #3] Su respuesta no fue válida: lea las instrucciones",
                                     "APROBADO" + CITA_GMAIL)]), cola, bitacora, recordador)
    assert r[cr.APROBADO] == 1
    assert cola.obtener(3)["respuesta"] == "APROBADO"
    assert len(recordador.enviados) == 1


def test_no_contesta_respuestas_automaticas(cola, bitacora):
    imap = IMAPFalso([correo(b"1", "be.palmap@duocuc.cl", "Respuesta automática: [RPA-TF #1] x",
                             "Estoy fuera de la oficina hasta el lunes")])
    recordador = RecordadorFalso()
    r = clasificar(imap, cola, bitacora, recordador)
    assert recordador.enviados == [] and r["ignorados"] == 1


def test_no_pisa_una_decision_valida_anterior(cola, bitacora):
    cola.registrar_respuesta(1, "APROBADO", "be.palmap@duocuc.cl", "2026-12-07T10:00:00")
    imap = IMAPFalso([correo(b"1", "be.palmap@duocuc.cl", "RE: [RPA-TF #1] x", "gracias!")])
    recordador = RecordadorFalso()
    clasificar(imap, cola, bitacora, recordador)
    assert recordador.enviados == []
    assert cola.obtener(1)["respuesta"] == "APROBADO"


def test_si_el_aviso_falla_la_respuesta_queda_en_la_bandeja(cola, bitacora):
    imap = IMAPFalso([correo(b"1", "be.palmap@duocuc.cl", "RE: [RPA-TF #1] x", "mmm")])
    r = clasificar(imap, cola, bitacora, RecordadorFalso(falla=OSError("SMTP caído")))
    assert r["errores"] == 1
    assert b"1" in imap.bandeja  # se reintenta en la próxima ejecución
    assert cola.obtener(1)["respuesta"] is None and cola.obtener(1)["recordatorios"] == 0


def test_solo_leer_no_envia_avisos(cola, bitacora):
    imap = IMAPFalso([correo(b"1", "be.palmap@duocuc.cl", "RE: [RPA-TF #1] x", "no entiendo")])
    recordador = RecordadorFalso()
    r = clasificar(imap, cola, bitacora, recordador, solo_leer=True)
    assert recordador.enviados == [] and r["recordatorios"] == 1  # informa que lo haría
    assert cola.obtener(1)["recordatorios"] == 0


@pytest.mark.parametrize("asunto,encabezados,esperado", [
    ("RE: [RPA-TF #1] x", {}, False),
    ("Automatic reply: [RPA-TF #1] x", {}, True),
    ("RE: Fuera de la oficina", {}, True),
    ("RE: [RPA-TF #1] x", {"Auto-Submitted": "auto-replied"}, True),
    ("RE: [RPA-TF #1] x", {"Auto-Submitted": "no"}, False),
    ("RE: [RPA-TF #1] x", {"Precedence": "bulk"}, True),
])
def test_detecta_respuestas_automaticas(asunto, encabezados, esperado):
    from email.message import EmailMessage
    m = EmailMessage()
    m["Subject"] = asunto
    for k, v in encabezados.items():
        m[k] = v
    assert cr.es_respuesta_automatica(m) is esperado


@pytest.mark.parametrize("cuerpo", [
    "ok adios\r\n\r\nEl lun, 7 dic. 2026 a la(s) 2:10 p.m., <\r\nautomatizacion_procesos@mantistcy.cl> escribió:\r\n\r\n> Hola APROBADO o RECHAZADO",
    "ok adios\n\nEl lun, 7 dic. 2026 a la(s) 2:10 p.m., <automatizacion_procesos@mantistcy.cl>\nescribió:\n",
    "ok adios\n\nOn Mon, Dec 7, 2026 at 2:10 PM <robot@curso.cl>\nwrote:\n",
])
def test_encabezado_de_gmail_partido_en_varias_lineas(cuerpo):
    assert cr.texto_propio(cuerpo) == "ok adios"


def test_una_frase_que_empieza_con_el_no_se_corta():
    assert cr.texto_propio("El 7 de diciembre lo reviso\nAPROBADO") == "El 7 de diciembre lo reviso\nAPROBADO"
