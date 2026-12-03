"""Recogida diaria del piloto y evaluación de umbrales sobre snapshots.

Antes, el piloto se leía a sí mismo con expresiones regulares sobre un informe
en prosa: `Total: 1.23 USD` y `(45% del cupo`. Eso ataba los umbrales al idioma
y al formato de una tabla, de modo que traducir una etiqueta apagaba una alerta
sin que nadie lo notara. Ahora se archiva el snapshot serializado y los umbrales
se calculan sobre números.

Los registros antiguos se siguen leyendo tal cual: un piloto en curso no puede
perder su historia porque cambie el formato. Lo que no se hace es *fingir* que
un registro legacy trae lo que no traía —si un umbral no consta, no se evalúa en
vez de asumir cero.

Los avisos salen por un `NotificationSink` y solo cuando el estado cambia; el
estado recordado vive en `alert-state.json` junto al resto del estado local.
"""
from __future__ import annotations

import calendar
import datetime
import json
import math
import os
import pathlib
import re
import urllib.request

from governance_ai import diagnostics
from governance_ai.core.i18n import t_default
from governance_ai.core.platform import json_dumps_bytes, read_json, state_dir, write_json
from governance_ai.core.validation import positive_float_env
from governance_ai.governance import serialization
from governance_ai.governance.models import SCHEMA_VERSION, Dimension
from governance_ai.reporting import costs, governance_views as views

#: Umbrales del piloto. Están aquí, con nombre, y no incrustados en un `if`.
UNTRACKED_LIMIT = 0.20
UNIT_PROJECTION_LIMIT = 80.0
PILOT_DAYS = 5
DEFAULT_WEBHOOK_TIMEOUT = 10.0


class WebhookNotificationSink:
    """`NotificationSink` sobre un webhook HTTP. Solo códigos, nunca contenido.

    El aviso lleva regla, scope de atribución, estado y la cifra comparada. No
    lleva prompt, respuesta, ruta ni argumentos: quien reciba el mensaje sabe
    *qué* pasó y cuánto, no qué se estaba escribiendo.
    """

    def __init__(self, url: str, *, opener=None, timeout: float | None = None) -> None:
        self._url = url
        self._opener = opener or urllib.request.urlopen
        self._timeout = positive_float_env(
            "GOVAI_WEBHOOK_TIMEOUT", DEFAULT_WEBHOOK_TIMEOUT,
            env=None if timeout is None else {"GOVAI_WEBHOOK_TIMEOUT": str(timeout)})

    def text(self, notification) -> str:
        scope = " ".join(f"{name}={value}" for name, value
                         in sorted(notification.scope.as_dict().items()))
        previous = f" (antes {notification.previous_state})" \
            if notification.previous_state else ""
        # Sin la cifra el aviso obliga a abrir el panel para saber si sobró un
        # céntimo o diez veces el límite; el importe agregado no es contenido.
        figures = (f" Total: {notification.observed} USD"
                   if notification.observed is not None else "")
        if notification.limit is not None:
            figures += f" / {notification.limit} USD"
        return (f"[governance-ai] {notification.code} {notification.rule_id or ''} "
                f"{scope} {notification.period}{previous}{figures}").strip()

    def send(self, notification) -> None:
        payload = json_dumps_bytes({"text": self.text(notification)})
        response = self._opener(urllib.request.Request(
            self._url, data=payload,
            headers={"Content-Type": "application/json"}), timeout=self._timeout)
        if response is not None:
            response.close()


def _state() -> pathlib.Path:
    return state_dir()


def _alert_state_path() -> pathlib.Path:
    return state_dir() / "alert-state.json"


def load_alert_state() -> dict[str, str]:
    """Estado recordado. Un fichero corrupto no puede parar la recogida."""
    data = read_json(_alert_state_path(), {})
    if not isinstance(data, dict):
        return {}
    states = data.get("states") if "states" in data else data
    if not isinstance(states, dict):
        return {}
    return {str(key): str(value) for key, value in states.items()}


def save_alert_state(states: dict[str, str]) -> None:
    write_json(_alert_state_path(), {
        "schema_version": SCHEMA_VERSION,
        "states": states,
    })


def _finite_nonnegative(value) -> float | None:
    """Convierte una cifra de estado solo si es finita y no negativa."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _readable_entry(entry: object) -> bool:
    """Valida la envoltura antes de que un informe la trate como datos."""
    if not isinstance(entry, dict):
        return False
    date = entry.get("date")
    if not isinstance(date, str):
        return False
    try:
        datetime.date.fromisoformat(date)
    except (TypeError, ValueError):
        return False
    doctor_exit = entry.get("doctor_exit")
    if isinstance(doctor_exit, bool) or not isinstance(doctor_exit, int):
        return False
    snapshot = entry.get("snapshot")
    if snapshot is not None:
        if not isinstance(snapshot, dict):
            return False
        if _finite_nonnegative(snapshot.get("total_cost")) is None:
            return False
        for key in ("coverage", "units", "query"):
            if key in snapshot and not isinstance(snapshot[key], dict):
                return False
    else:
        cost_report = entry.get("cost_report")
        if cost_report is not None and not isinstance(cost_report, str):
            return False
        usage = entry.get("usage")
        if usage is not None and not isinstance(usage, dict):
            return False
    budget_snapshot = entry.get("budget_snapshot")
    if budget_snapshot is not None:
        if not isinstance(budget_snapshot, dict):
            return False
        budgets = budget_snapshot.get("budgets")
        if budgets is not None and (not isinstance(budgets, list)
                                    or any(not isinstance(item, dict)
                                           or any(key not in item for key in
                                                  ("key", "observed", "limit",
                                                   "rule_id"))
                                           for item in budgets)):
            return False
    return True


# --- lectura de registros, nueva y legacy ------------------------------------
def _untracked_fraction(entry: dict) -> float | None:
    """Fracción de trazas sin ticket, del snapshot o del registro legacy."""
    snapshot = entry.get("snapshot")
    if isinstance(snapshot, dict):
        if snapshot.get("degraded"):
            return None
        coverage = snapshot.get("coverage")
        if not isinstance(coverage, dict):
            return None
        missing_map = coverage.get("missing") or {}
        if not isinstance(missing_map, dict):
            return None
        total = _finite_nonnegative(coverage.get("total_traces", 0))
        missing = _finite_nonnegative(
            missing_map.get(Dimension.TICKET.value, 0))
        if total is None or missing is None or missing > total:
            return None
        if total:
            return missing / total
        return 0.0
    usage = entry.get("usage")
    candidates = [entry.get("untracked_fraction")]
    if isinstance(usage, dict):
        candidates.append(usage.get("untracked_fraction"))
    for value in candidates:
        fraction = _finite_nonnegative(value)
        if fraction is not None and fraction <= 1:
            return fraction
    return None


def _total_cost(entry: dict) -> float | None:
    snapshot = entry.get("snapshot")
    if isinstance(snapshot, dict):
        if snapshot.get("degraded"):
            return None
        return _finite_nonnegative(snapshot.get("total_cost"))
    cost_report = entry.get("cost_report", "")
    if not isinstance(cost_report, str):
        return None
    total = re.search(r"Total: ([\d.]+) USD", cost_report)
    return _finite_nonnegative(total.group(1)) if total else None


def _unit_projection(entry: dict) -> float | None:
    """Porcentaje del cupo mensual de unidades que proyecta el día observado."""
    snapshot = entry.get("snapshot")
    if isinstance(snapshot, dict) and snapshot.get("degraded"):
        return None
    units = (snapshot.get("units") if isinstance(snapshot, dict)
             else entry.get("usage")) or {}
    if not isinstance(units, dict):
        return None
    limit = units.get("monthly_limit") or units.get("monthly_unit_limit")
    observed = units.get("units")
    if observed is None:
        observed = units.get("langfuse_units")
    if limit is None or observed is None:
        cost_report = entry.get("cost_report", "")
        if not isinstance(cost_report, str):
            return None
        old = re.search(r"\(([\d.]+)% del cupo", cost_report)
        return _finite_nonnegative(old.group(1)) if old else None
    limit_number = _finite_nonnegative(limit)
    observed_number = _finite_nonnegative(observed)
    if limit_number is None or limit_number <= 0 or observed_number is None:
        return None
    measured = 1
    if isinstance(snapshot, dict):
        query = snapshot.get("query") or {}
        if not isinstance(query, dict):
            return None
        measured = _finite_nonnegative(query.get("measured_days") or 1)
    else:
        measured = _finite_nonnegative((entry.get("usage") or {}).get("days") or 1)
    if measured is None or measured <= 0:
        return None
    try:
        date = datetime.date.fromisoformat(entry["date"])
        daily = observed_number / max(1.0, measured)
        return daily * calendar.monthrange(date.year, date.month)[1] / limit_number * 100
    except (TypeError, ValueError, OverflowError):
        return None


def _exceeded_budgets(entry: dict) -> list[str]:
    """Presupuestos superados, del snapshot o del texto del registro legacy."""
    snapshot = entry.get("budget_snapshot") or entry.get("snapshot")
    if isinstance(snapshot, dict) and "budgets" in snapshot:
        return [f"{item['key']} {item['observed']}/{item['limit']} "
                f"({item['rule_id']})"
                for item in snapshot["budgets"] if item.get("state") == "exceeded"]
    if entry.get("budget_exit"):
        return [next((line for line in entry.get("budget_report", "").splitlines()
                      if "SUPERADO" in line or "EXCEEDED" in line),
                     "presupuesto superado")]
    return []


def entries(log_path: pathlib.Path | None = None) -> list[dict]:
    """Registros del piloto, uno por día; el último de cada día supersede."""
    log = log_path or (_state() / "pilot-log.jsonl")
    if not log.exists():
        return []
    by_date: dict[str, dict] = {}
    for line in log.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            # Una línea rota no invalida el piloto entero; se ignora y consta
            # en el recuento de días, que es lo que decide el cierre de etapa.
            continue
        if _readable_entry(entry):
            by_date[entry["date"]] = entry
    return [by_date[day] for day in sorted(by_date)]


def report() -> tuple[int, str]:
    log = _state() / "pilot-log.jsonl"
    if not log.exists():
        return 1, f"sin datos de piloto todavía ({log} no existe); la recogida diaria los añade"
    collected = entries()
    lines = [f"PILOTO — {len(collected)} día(s) registrados", ""]
    alerts = []
    for entry in collected:
        doctor_fails = entry.get("doctor_fails", [])
        doctor = "verde" if entry["doctor_exit"] == 0 else f"ROJO {doctor_fails}"
        if any(isinstance(entry.get(key), dict) and entry[key].get("degraded")
               for key in ("snapshot", "budget_snapshot")):
            alerts.append(t_default("reports.archived_unverifiable").format(date=entry["date"]))
        untracked_fraction = _untracked_fraction(entry)
        untracked_pct = untracked_fraction * 100 if untracked_fraction is not None else None
        projected = _unit_projection(entry)
        total_cost = _total_cost(entry)
        cost_text = f"{total_cost:.4f} USD" if total_cost is not None else "coste no comprobable"
        untracked_text = (f"{untracked_pct:.0f}%" if untracked_pct is not None
                          else "no comprobable")
        projected_text = (f"{projected:.1f}%" if projected is not None
                          else "no comprobable")
        lines.append(f"  {entry['date']}: doctor {doctor} · "
                     f"{cost_text} · untracked {untracked_text} · "
                     f"proyección unidades {projected_text}")
        if entry["doctor_exit"] != 0:
            alerts.append(f"{entry['date']}: doctor en rojo -> {doctor_fails}")
        if untracked_fraction is not None and untracked_fraction > UNTRACKED_LIMIT:
            alerts.append(f"{entry['date']}: untracked {untracked_pct:.0f}% > 20%")
        if projected is not None and projected > UNIT_PROJECTION_LIMIT:
            alerts.append(f"{entry['date']}: proyección unidades {projected:.1f}% > 80%")
        for detail in _exceeded_budgets(entry):
            alerts.append(f"{entry['date']}: {detail}")
    lines.append("")
    if alerts:
        lines.append("UMBRALES SUPERADOS:")
        lines.extend(f"  ! {alert}" for alert in alerts)
        return 1, "\n".join(lines)
    suffix = (f" Piloto completo (>={PILOT_DAYS} días laborables): apto para cierre de etapa 5."
              if len(collected) >= PILOT_DAYS
              else f" Faltan {PILOT_DAYS - len(collected)} día(s) para el mínimo del piloto.")
    lines.append(f"Sin umbrales superados en {len(collected)} día(s).{suffix}")
    return 0, "\n".join(lines)


# --- recogida ----------------------------------------------------------------
def collect_daily(*, notification_sink=None) -> tuple[int, str]:
    """Archiva el snapshot del día y avisa solo de lo que haya cambiado."""
    state = _state()
    state.mkdir(parents=True, exist_ok=True)
    doctor_rc, doctor_out = diagnostics.capture()

    webhook = os.environ.get("GOVAI_WEBHOOK_URL")
    if notification_sink is None and webhook:
        notification_sink = WebhookNotificationSink(webhook)
    service = views.service(notification_sink=notification_sink)
    daily = service.snapshot(views.query(days=1))
    # Los presupuestos se piden por informe, no por snapshot: un snapshot sin
    # scope no evalúa reglas por ticket, y el piloto vigila exactamente eso.
    monthly = service.budget_report(views.query(days=30))

    today = datetime.date.today().isoformat()
    entry = {
        "date": today,
        "schema_version": SCHEMA_VERSION,
        "doctor_exit": doctor_rc,
        "doctor_fails": [line for line in doctor_out.splitlines()
                         if line.startswith("[fail]")],
        "snapshot": serialization.snapshot_dict(daily),
        "budget_snapshot": {"budgets": [serialization.budget_dict(item)
                                        for item in monthly.evaluations],
                            "degraded": monthly.degraded},
    }

    archive = state / "archive"
    archive.mkdir(exist_ok=True)
    # El snapshot versionado se archiva aparte del log: el log responde "cómo
    # fue el piloto" y el archivo responde "qué se midió exactamente ese día".
    (archive / f"snapshot-{today}.json").write_text(
        json.dumps(entry["snapshot"], ensure_ascii=False), encoding="utf-8")
    month = datetime.date.today().strftime("%Y-%m")
    for suffix, extra in (("tickets", []), ("usuarios", ["--by-user"])):
        dump_rc, dump = costs.capture(["--days", "31", "--csv", *extra])
        if dump_rc == 0 and dump.strip():
            (archive / f"{month}-{suffix}.csv").write_text(dump, encoding="utf-8")

    delivered, remembered = service.notify(monthly, load_alert_state())
    entry["alerts"] = [serialization.notification_dict(item) for item in delivered]
    save_alert_state(remembered)

    with (state / "pilot-log.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    output = (f"pilot-daily: registrado {entry['date']} en "
              f"{state / 'pilot-log.jsonl'} "
              f"(doctor={'OK' if doctor_rc == 0 else 'FALLOS'})")
    if daily.degraded:
        # Un piloto que registra ceros por un backend caído concluiría que todo
        # va bien justo el día en que no se pudo mirar.
        output += f"\npilot-daily: gasto no comprobable ({daily.degraded_reason})"
    if notification_sink is not None:
        output += (f"\npilot-daily: {len(delivered)} aviso(s) entregados"
                   if delivered else
                   "\npilot-daily: sin cambios de estado, ningún aviso enviado")
    return 0, output


__all__ = ["PILOT_DAYS", "UNIT_PROJECTION_LIMIT", "UNTRACKED_LIMIT",
           "WebhookNotificationSink", "collect_daily", "entries",
           "load_alert_state", "report", "save_alert_state"]
