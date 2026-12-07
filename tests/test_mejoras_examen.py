"""
Examen final: las tres mejoras que se suman al aviso de respuesta no válida.

1. Recordatorio por falta de respuesta, y escalamiento al supervisor.
2. Solo vale la respuesta del responsable del caso.
4. Lote según el contenido extraído (varios encoladores no duplican casos).
"""

import json
from datetime import datetime

import pytest
from openpyxl import Workbook

from scripts import clasificar_respuestas as cr
from scripts import dispatcher_correos
from src.bitacora import Bitacora
from src.cola_correos import ColaCorreos
from tests.test_correo_real import CFG, CITA_GMAIL, IMAPFalso, correo
from tests.test_respuesta_no_valida import RecordadorFalso

RESPONSABLE = "be.palmap@duocuc.cl"
SUPERVISOR = "supervisor@duocuc.cl"


@pytest.fixture
def bitacora(tmp_path):
    return Bitacora("RPA_T", usar_sheets=False, carpeta_logs=tmp_path / "logs")


@pytest.fixture
def cola(tmp_path):
    cola = ColaCorreos(tmp_path / "c.db")
    destinatarios = [RESPONSABLE, "gust.espinoza+pc2@duocuc.cl", RESPONSABLE]
    cola.encolar([{"clave_unica": f"L|{i}", "destinatario": d, "asunto": "x", "cuerpo": "y"}
                  for i, d in enumerate(destinatarios, start=1)], "LOTE_X", "E")
    for _ in range(3):  # los tres quedan ENVIADO, como después del performer
        cola.marcar_enviado(cola.tomar_siguiente("P")["id"])
    return cola


def clasificar(imap, cola, bitacora, recordador, **kw):
    kw.setdefault("autorizados", set())
    kw.setdefault("supervisor", SUPERVISOR)
    return cr.clasificar(cr.BuzonIMAP(CFG, conexion=imap), cola, "robot@curso.cl", bitacora,
                         recordador=recordador, **kw)


# ------------------------------------------------- 2. solo vale el responsable

def test_otra_persona_no_puede_decidir(cola, bitacora):
    imap = IMAPFalso([correo(b"1", "intruso@gmail.com", "RE: [RPA-TF #1] x", "APROBADO" + CITA_GMAIL)])
    recordador = RecordadorFalso()
    r = clasificar(imap, cola, bitacora, recordador)
    assert r["no_autorizados"] == 1 and r[cr.APROBADO] == 0
    assert cola.obtener(1)["respuesta"] is None  # la decisión no se registró
    assert recordador.enviados == []  # al desconocido no se le contesta
    assert imap.carpetas["RPA_REVISAR"] == [b"1"]


def test_el_responsable_si_decide_aunque_use_alias_o_mayusculas(cola, bitacora):
    imap = IMAPFalso([
        correo(b"1", "Benjamin <BE.PALMAP@duocuc.cl>", "RE: [RPA-TF #1] x", "APROBADO"),
        # caso 2 se envió a gust.espinoza+pc2@...: Gmail responde desde la dirección sin el alias
        correo(b"2", "gust.espinoza@duocuc.cl", "RE: [RPA-TF #2] x", "RECHAZADO"),
    ])
    r = clasificar(imap, cola, bitacora, RecordadorFalso())
    assert (r[cr.APROBADO], r[cr.RECHAZADO], r["no_autorizados"]) == (1, 1, 0)


def test_el_supervisor_y_los_autorizados_tambien_pueden_decidir(cola, bitacora):
    imap = IMAPFalso([correo(b"1", SUPERVISOR, "RE: [RPA-TF #1] x", "APROBADO"),
                      correo(b"2", "jefa@duocuc.cl", "RE: [RPA-TF #2] x", "RECHAZADO")])
    r = clasificar(imap, cola, bitacora, RecordadorFalso(), autorizados={"jefa@duocuc.cl"})
    assert (r[cr.APROBADO], r[cr.RECHAZADO]) == (1, 1)


def test_sin_validacion_se_acepta_cualquier_remitente(cola, bitacora):
    imap = IMAPFalso([correo(b"1", "otro@gmail.com", "RE: [RPA-TF #1] x", "APROBADO")])
    r = clasificar(imap, cola, bitacora, RecordadorFalso(), autorizados=None)
    assert r[cr.APROBADO] == 1


# ------------------------------------- 1. recordatorio por falta de respuesta

def test_recuerda_a_quien_no_responde_y_luego_escala_una_vez(cola, bitacora):
    recordador = RecordadorFalso()
    for _ in range(4):  # 4 ejecuciones del Procesador sin que nadie conteste
        clasificar(IMAPFalso([]), cola, bitacora, recordador, horas_sin_respuesta=0)

    para = [str(m["To"]) for m in recordador.enviados]
    # 2 recordatorios a cada uno de los 3 responsables, y 1 aviso al supervisor por caso
    assert para.count(SUPERVISOR) == 3
    assert len(recordador.enviados) == 3 * 2 + 3
    recordatorio = next(m for m in recordador.enviados if m["To"] != SUPERVISOR)
    assert "[RPA-TF #" in recordatorio["Subject"]
    assert cr.decidir(f"RE: {recordatorio['Subject']}", "APROBADO") == cr.APROBADO  # asunto sin palabras clave
    escalamiento = next(m for m in recordador.enviados if m["To"] == SUPERVISOR)
    assert "[RPA-TF #" not in escalamiento["Subject"]  # la respuesta del supervisor no se toma como decisión
    assert all(cola.obtener(i)["escalado_en"] for i in (1, 2, 3))


def test_no_recuerda_antes_de_tiempo_ni_a_casos_decididos(cola, bitacora):
    cola.registrar_respuesta(1, "APROBADO", RESPONSABLE, "2026-12-07T10:00:00")
    recordador = RecordadorFalso()
    clasificar(IMAPFalso([]), cola, bitacora, recordador, horas_sin_respuesta=24)
    assert recordador.enviados == []  # recién enviados: todavía no pasan 24 h
    clasificar(IMAPFalso([]), cola, bitacora, recordador, horas_sin_respuesta=0)
    assert sorted(str(m["To"]) for m in recordador.enviados) == ["be.palmap@duocuc.cl", "gust.espinoza+pc2@duocuc.cl"]


def test_un_solo_correo_por_caso_en_cada_ejecucion(cola, bitacora):
    # Respuesta no válida al caso 1: recibe el aviso, y no además el recordatorio por inactividad.
    imap = IMAPFalso([correo(b"1", RESPONSABLE, "RE: [RPA-TF #1] x", "ok")])
    recordador = RecordadorFalso()
    clasificar(imap, cola, bitacora, recordador, horas_sin_respuesta=0)
    al_caso_1 = [m for m in recordador.enviados if m["X-RPA-Caso"] == "1"]
    assert len(al_caso_1) == 1


def test_si_el_aviso_al_supervisor_falla_se_reintenta(cola, bitacora):
    for i in (1, 2, 3):
        cola.registrar_recordatorio(i)
        cola.registrar_recordatorio(i)
    r = clasificar(IMAPFalso([]), cola, bitacora, RecordadorFalso(falla=OSError("SMTP caído")),
                   horas_sin_respuesta=0)
    assert r["escalados_supervisor"] == 0
    assert cola.obtener(1)["escalado_en"] is None  # queda pendiente para la próxima ejecución


# ------------------------------------------ 4. lote según el contenido extraído

def excel_discrepancias(ruta, filas):
    libro = Workbook()
    hoja = libro.active
    hoja.title = "Discrepancias"
    hoja.append(["id_transaccion", "id_cuenta", "accion", "monto", "estado_conciliacion", "monto_clp"])
    for fila in filas:
        hoja.append(fila)
    libro.save(ruta)
    return ruta


FILAS = [["17088", "800028", "deposit", 1284, "Con diferencias: Monto", 1295000],
         ["17081", "800028", "deposit", 1234, "Solo en TestFire", 1244847]]


def test_mismo_contenido_mismo_lote_aunque_cambie_el_orden_o_el_dolar():
    a = dispatcher_correos.leer_excepciones(excel_discrepancias(_tmp("a.xlsx"), FILAS))
    otro_orden_y_dolar = [FILAS[1][:5] + [999], FILAS[0][:5] + [111]]
    b = dispatcher_correos.leer_excepciones(excel_discrepancias(_tmp("b.xlsx"), otro_orden_y_dolar))
    dia = datetime(2026, 12, 11, 10, 0)
    assert dispatcher_correos.nombre_lote(a, dia) == dispatcher_correos.nombre_lote(b, dia)
    assert dispatcher_correos.nombre_lote(a, dia).startswith("LOTE_20261211_")
    distinto = dispatcher_correos.leer_excepciones(excel_discrepancias(_tmp("c.xlsx"), FILAS[:1]))
    assert dispatcher_correos.nombre_lote(distinto, dia) != dispatcher_correos.nombre_lote(a, dia)


def test_tres_encoladores_con_la_misma_tabla_no_duplican(tmp_path, monkeypatch, capsys):
    excel = excel_discrepancias(tmp_path / "reporte_final_20261211.xlsx", FILAS)
    db = tmp_path / "cola.db"
    resultados = []
    for _ in range(3):  # como si 3 PCs ejecutaran el Encolador sobre la misma tabla
        assert dispatcher_correos.main(["--excel", str(excel), "--cola", str(db), "--destinatarios",
                                        "be.palmap@duocuc.cl,gust.espinoza@duocuc.cl", "--sin-sheets",
                                        "--sin-adjunto"]) == 0
        resultados.append(json.loads(capsys.readouterr().out.strip().splitlines()[-1]))
    assert [r["encolados"] for r in resultados] == [2, 0, 0]
    assert len({r["lote"] for r in resultados}) == 1
    assert ColaCorreos(db).resumen()["TOTAL"] == 2


_TMP = {}


def _tmp(nombre):
    import tempfile
    from pathlib import Path
    carpeta = _TMP.setdefault("d", Path(tempfile.mkdtemp()))
    return carpeta / nombre
