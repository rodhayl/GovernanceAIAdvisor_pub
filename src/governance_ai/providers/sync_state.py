#!/usr/bin/env python3
"""governance_ai.providers.sync_state — sincronización incremental del write-back (escalabilidad).

Con miles de tickets, reescribir cada comentario/campo a diario aunque nada haya
cambiado es O(tickets) llamadas a la API del proveedor cada vez — el camino
directo al rate-limit y a horas de sync. Este módulo recuerda **lo que se
escribió** por (proveedor, ticket, ventana) y deja saltar los que no cambiaron:
el sync diario pasa a ser O(tickets con espejo NUEVO).

Lo que se recuerda es el texto exacto del espejo, no solo su coste. El comentario
que ve el cliente incluye la ventana, las sesiones, las personas y el estado de
presupuesto: guardando solo el coste, un ticket que suma una persona o cruza el
presupuesto sin mover el gasto se quedaba con el comentario viejo para siempre.

Estado en ~/.local/state/governance-ai/sync-state.json (plano, inspeccionable).
Un fichero editado a mano o a medio escribir no puede tumbar el sync: cualquier
valor que no se entienda significa «reescribe este ticket», nunca una excepción.
"""
import contextlib
import math
import pathlib
from typing import Any, Protocol

from governance_ai.core.file_lock import InterProcessLock
from governance_ai.core.platform import atomic_write_json, ensure_private_directory, read_json, state_dir

EPSILON = 0.0001  # medio ciento de milésima de dólar: por debajo, no hay novedad


class Mirror(Protocol):
    """Lo que este módulo necesita de un espejo: `governance.mirror.MirrorEntry`."""

    ticket: str
    days: float

    def text(self) -> str: ...


def _path() -> pathlib.Path:
    return state_dir() / "sync-state.json"


def _lock_path() -> pathlib.Path:
    return _path().with_name(".sync-state.lock")


@contextlib.contextmanager
def operation_lock(*, timeout: float | None = None):
    """Protege el ciclo leer/decidir/escribir de un entrypoint completo."""
    path = _lock_path()
    ensure_private_directory(path.parent)
    with InterProcessLock(path, timeout=timeout):
        yield


def _key(provider: str, entry: Mirror) -> str:
    """Clave por proveedor **y ventana**.

    Sin la ventana, un sync semanal y uno mensual del mismo ticket se pisaban la
    entrada: el segundo veía un coste distinto, reescribía, y el primero volvía a
    reescribir al día siguiente. Además el texto dice la ventana, así que un
    espejo de 7 días no acredita el de 30.
    """
    return f"{provider}:{entry.ticket}|{float(entry.days):g}"


def load() -> dict:
    """Devuelve el estado guardado; `{}` si no hay ninguno o es ilegible.

    Un estado ilegible se comporta como «primera vez»: se reescribe todo. Es
    ruidoso pero correcto; lo que no puede pasar es que reviente el sync.
    """
    with operation_lock():
        data = read_json(_path(), {})
        return data if isinstance(data, dict) else {}


def _readable(previous: Any, destination: str | None = None) -> tuple[float, str] | None:
    """Interpreta una entrada guardada, o `None` si no acredita nada.

    Devuelve `None` para valores corruptos (`null`, `"abc"`, un objeto sin coste)
    y también para las entradas del **formato antiguo**, que solo guardaban un
    número: acreditan el coste, pero no el texto que quedó escrito en el ticket.
    Darlas por buenas dejaría congelados los espejos anteriores a este cambio. Se
    reescriben una vez —solo los del periodo, no el histórico— y a partir de ahí
    ya acreditan las dos cosas.
    """
    if not isinstance(previous, dict):
        return None
    if destination is not None and previous.get("destination") != destination:
        return None
    text = previous.get("text")
    if not isinstance(text, str):
        return None
    try:
        raw_cost = previous["cost"]
        if isinstance(raw_cost, bool):
            return None
        cost = float(raw_cost)
        if not math.isfinite(cost) or cost < 0:
            return None
        return cost, text
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _previous_for_destination(previous: Any, destination: str | None) -> Any:
    """Selecciona la acreditación del destino sin perder las anteriores."""
    if destination is None or not isinstance(previous, dict):
        return previous
    destinations = previous.get("destinations")
    if isinstance(destinations, dict):
        if destination in destinations:
            return destinations[destination]
        return None
    if previous.get("destination") == destination:
        return previous
    if "destination" in previous:
        return None
    return previous


def should_sync(state: dict, provider: str, entry: Mirror,
                destination: str | None = None) -> bool:
    """True si el espejo que toca escribir difiere del último que se escribió."""
    previous = state.get(_key(provider, entry))
    if previous is None:
        previous = state.get(f"{provider}:{entry.ticket}")
    previous = _previous_for_destination(previous, destination)
    readable = _readable(previous, destination)
    if readable is None:
        return True
    prev_cost, prev_text = readable
    if abs(prev_cost - float(entry.cost)) > EPSILON:
        return True
    return prev_text != entry.text()


def mark(state: dict, provider: str, entry: Mirror,
         destination: str | None = None) -> None:
    """Anota en memoria el espejo recién escrito. No toca el disco: eso es `save`."""
    key = _key(provider, entry)
    ticket_prefix = f"{provider}:{entry.ticket}"
    value = {
        "cost": round(float(entry.cost), 6),
        "days": float(entry.days),
        "text": entry.text(),
    }
    previous = state.get(key)
    if previous is None:
        previous = state.get(ticket_prefix)

    destinations = (dict(previous.get("destinations"))
                    if isinstance(previous, dict)
                    and isinstance(previous.get("destinations"), dict)
                    else {})
    if destination is not None:
        value["destination"] = destination
        # Una versión intermedia ya podía haber guardado un único destino en
        # la entrada raíz. Al pasar al historial por destinos se conserva esa
        # acreditación ajena, siempre que siga siendo legible.
        previous_destination = (previous.get("destination")
                                if isinstance(previous, dict) else None)
        if (isinstance(previous_destination, str)
                and previous_destination != destination
                and previous_destination not in destinations
                and _readable(previous, previous_destination) is not None):
            destinations[previous_destination] = {
                "cost": previous["cost"],
                "days": previous.get("days", float(entry.days)),
                "text": previous["text"],
                "destination": previous_destination,
            }
        destinations[destination] = {
            "cost": round(float(entry.cost), 6),
            "days": float(entry.days),
            "text": entry.text(),
            "destination": destination,
        }
        value["destinations"] = destinations
    elif destinations:
        value["destinations"] = dict(destinations)
    state[key] = value

    # Invalidar en otras entradas del mismo ticket la acreditación del mismo destino,
    # ya que al sobrescribir el artefacto remoto (comentario o campo) el contenido
    # anterior dejó de existir en el proveedor.
    for other_key, other_val in list(state.items()):
        if other_key == key:
            continue
        if other_key == ticket_prefix or other_key.startswith(f"{ticket_prefix}|"):
            if isinstance(other_val, dict):
                if destination is not None:
                    if other_val.get("destination") == destination:
                        other_val.pop("destination", None)
                        other_val.pop("text", None)
                    other_dests = other_val.get("destinations")
                    if isinstance(other_dests, dict) and destination in other_dests:
                        del other_dests[destination]
                else:
                    other_val.pop("text", None)


def save(state: dict) -> None:
    """Guarda el estado de forma atómica: temporal en el mismo directorio y `os.replace`."""
    with operation_lock():
        current = load()
        merged = dict(current)
        if isinstance(state, dict):
            merged.update(state)
        atomic_write_json(_path(), merged, indent=0, sort_keys=True)


def format_sync_summary(skipped: int, *, dry_run: bool) -> str:
    """Formatea la línea estándar de tickets saltados en el write-back."""
    prefix = "dry-run: " if dry_run else ""
    return f"({prefix}{skipped} ticket(s) sin cambio: saltados; --force para reescribir)"


def sync_ticket(
    state: dict,
    provider: str,
    entry: Mirror,
    writer: Any,
    destination: str | None = None,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> tuple[str, bool]:
    """Sincroniza un ticket contra el estado persistente de write-back.

    Devuelve (resultado, saltado). Si no ha cambiado y force es False, devuelve ("", True).
    Si se escribe, ejecuta writer() y, si no hubo error y no es dry-run, registra y
    guarda el estado atómicamente ticket a ticket.
    """
    if not force and not should_sync(state, provider, entry, destination=destination):
        return "", True
    result = writer()
    if not result.startswith("ERROR") and not dry_run:
        mark(state, provider, entry, destination=destination)
        save(state)
    return result, False
