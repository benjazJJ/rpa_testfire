"""
Cierra los casos de lotes anteriores que siguen sin respuesta, para que el
recordatorio por falta de respuesta no les escriba (útil antes de una demo).

    py scripts/cerrar_casos_antiguos.py LOTE_20261207_25e58dde

Deja abierto solo el lote indicado. Los demás quedan con escalado_en = ahora:
el robot no les manda más correos. No envía nada.
"""

from __future__ import annotations

import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from src.cola_correos import url_cola_compartida  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("Uso: py scripts/cerrar_casos_antiguos.py <LOTE_QUE_QUEDA_ABIERTO>")
        return 2
    url = url_cola_compartida()
    if not url:
        print('[X] config\\config.json no tiene "cola": {"url": "postgresql://..."}')
        return 1
    import psycopg

    with psycopg.connect(url) as con:
        n = con.execute("UPDATE cola_correos SET escalado_en = now() "
                        "WHERE escalado_en IS NULL AND lote <> %s", [argv[0]]).rowcount
    print(f"[OK] {n} casos de lotes anteriores cerrados. Sigue abierto: {argv[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
