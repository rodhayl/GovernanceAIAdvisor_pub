#!/usr/bin/env python3
"""langfuse-checks.py — F4+F7 (PHASE4): dos fugas silenciosas, un verificador.

F4  Sesiones SIN launcher: si una traza llega con el hash anónimo de instalación
    como userId (64 hex), alguien arrancó `claude` sin el alias — su coste no
    queda atribuido a persona. La firma se conoce desde GOV-42.
F7  Modelos sin precio: observaciones con tokens pero coste 0 calculado —
    Langfuse no tiene tarifa para ese modelo y el gasto se subestima.

Exit 0 limpio; 1 con hallazgos (los imprime con su arreglo). Lo llama doctor.sh.
"""
import re
import sys

from governance_ai.core.platform import langfuse_host
from governance_ai.reporting.capture import capture_run

HOST = langfuse_host()
ANON = re.compile(r"^[0-9a-f]{64}$")


from governance_ai.core.validation import load_mapping_file
from governance_ai.langfuse import backend as _backend


def capture(days: int = 7) -> tuple[int, str]:
    def _err(exc: Exception) -> int:
        print(f"no comprobable: {exc}")
        return 2

    return capture_run(_run, days, on_error=_err)


def _identities() -> dict:
    return load_mapping_file("GOVAI_IDENTITIES", "identities.toml", "identities")


def main() -> int:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    try:
        return _run(days)
    except Exception as e:  # noqa: BLE001 — sin red/credenciales no hay veredicto
        print(f"no comprobable: {e}")
        return 2


def _run(days: int) -> int:
    findings = 0

    # Un hash presente en identities.toml está atribuido a una persona: no es bypass.
    known = set(_identities())
    bypass = sum(1 for t in _backend.traces(days)
                 if ANON.match(str(t.get("userId") or ""))
                 and t.get("userId") not in known)
    if bypass:
        findings += 1
        print(f"F4: {bypass} traza(s) con hash anónimo como usuario en {days} días — "
              "alguien arranca el CLI sin el alias del launcher. "
              "Arreglo: install.sh --write-profile en esa máquina (y abrir shell nuevo).")

    unpriced = {}
    for o in _backend.observations(days):
        ud = o.get("usageDetails") or {}
        cost = float(o.get("calculatedTotalCost") or 0)
        if ud and sum(int(v or 0) for v in ud.values()) > 0 and cost == 0 and o.get("model"):
            unpriced[o["model"]] = unpriced.get(o["model"], 0) + 1
    if unpriced:
        findings += 1
        detalle = ", ".join(f"{m} ({n} obs)" for m, n in sorted(unpriced.items()))
        print(f"F7: modelos con tokens pero coste 0 — sin tarifa en Langfuse: {detalle}. "
              "Arreglo: Langfuse -> Settings -> Models -> añadir el precio.")

    if not findings:
        print(f"sin fugas: ni sesiones sin launcher ni modelos sin tarifa ({days} días)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
