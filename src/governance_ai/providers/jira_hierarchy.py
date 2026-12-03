#!/usr/bin/env python3
"""governance_ai.providers.jira_hierarchy — PHASE2 v3: resuelve epic/padre de un ticket desde Jira.

Imprime attrs OTel listos para concatenar a OTEL_RESOURCE_ATTRIBUTES, p. ej.::

    ,parent.id=GOV-100,epic.id=GOV-1

(vacío si el ticket no tiene jerarquía, no hay Jira configurado, o Jira falla;
una configuración operativa inválida se rechaza explícitamente).

Caché: ~/.cache/governance-ai/hierarchy.json, TTL predeterminado 24 h — Jira no se consulta
en cada arranque. El TTL protege también el caso «sin credenciales»: si Jira se
configura *después* del primer arranque la caché se renovará en el próximo
arranque pasadas 24 h si el sitio no cambia. Un cambio de sitio invalida la
entrada; el desarrollador puede borrar hierarchy.json para forzar la resolución.

GOVAI_HIERARCHY_CACHE_TTL_SECONDS y GOVAI_HIERARCHY_TIMEOUT admiten segundos
positivos finitos. Timeout predeterminado por petición: 2 s. resolve() puede
hacer dos peticiones en cadena (ticket + padre), cada una con ese timeout.
"""
import json
import hashlib
import math
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from governance_ai.core.http_redirect import open_authenticated, read_response_limited, site_identity
from governance_ai.core.platform import (
    atomic_write_json, basic_auth, cache_dir, ensure_private_directory, read_json,
)
from governance_ai.core.validation import positive_float_env, positive_int_env

TTL = 24 * 3600
CACHE = cache_dir()
DEFAULT_CACHE_MAX_ENTRIES = 10000
CACHE_MAX_ENTRIES = positive_int_env("GOVAI_HIERARCHY_CACHE_MAX_ENTRIES",
                                     DEFAULT_CACHE_MAX_ENTRIES)


def _cache_dir(env=None) -> pathlib.Path:
    """Resuelve el directorio de caché de forma dinámica respetando el entorno."""
    env = os.environ if env is None else env
    if "GOVAI_CACHE_DIR" in env:
        return pathlib.Path(env["GOVAI_CACHE_DIR"])
    return CACHE


#: Segundos de timeout por petición HTTP a Jira. resolve() puede hacer dos
#: peticiones en cadena, así que el peor caso es JIRA_TIMEOUT * 2.
JIRA_TIMEOUT = 2
HIERARCHY_KEYS = frozenset(("epic.id", "parent.id"))


def _fetch_fields(base: str, auth: str, ticket: str, *, timeout=None,
                  epic_field: str = "customfield_10014") -> dict:
    issue = urllib.parse.quote(ticket, safe="")
    fields = ["parent", "issuetype"] + ([epic_field] if epic_field else [])
    query = urllib.parse.urlencode({"fields": ",".join(fields)})
    req = urllib.request.Request(
        f"{base}/rest/api/3/issue/{issue}?{query}",
        headers={"Authorization": f"Basic {auth}"})
    with open_authenticated(req, timeout=JIRA_TIMEOUT if timeout is None else timeout) as resp:
        raw = read_response_limited(resp)
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        return data.get("fields", {}) if isinstance(data, dict) else {}


def _is_epic(issue: dict) -> bool:
    return ((issue.get("fields", {}).get("issuetype", {}) or {})
            .get("name", "").lower() == "epic")


def resolve(ticket: str, *, env=None) -> dict:
    env = os.environ if env is None else env
    timeout = positive_float_env("GOVAI_HIERARCHY_TIMEOUT", JIRA_TIMEOUT, env=env)
    base = env.get("JIRA_BASE_URL", "").rstrip("/")
    email, token = env.get("JIRA_EMAIL"), env.get("JIRA_API_TOKEN")
    if not (base and email and token):
        return {}
    auth = basic_auth(email, token)
    epic_field = env.get("JIRA_EPIC_FIELD", "customfield_10014").strip()
    fields = _fetch_fields(base, auth, ticket, timeout=timeout, epic_field=epic_field)
    out = {}
    parent = fields.get("parent") or {}
    if parent.get("key"):
        out["parent.id"] = parent["key"]
        # Si el padre es una epic, también es la epic del ticket.
        if _is_epic(parent):
            out["epic.id"] = parent["key"]
    # El campo clásico varía por sitio; vacío desactiva Epic Link.
    if epic_field and fields.get(epic_field):
        out["epic.id"] = fields[epic_field]
    # Jira Cloud representa normalmente subtarea -> historia -> epic.  Una
    # segunda lectura del padre completa esa cadena sin convertir el launcher
    # en un crawler de Jira.
    if parent.get("key") and "epic.id" not in out:
        parent_fields = _fetch_fields(base, auth, parent["key"], timeout=timeout, epic_field=epic_field)
        if (parent_fields.get("issuetype") or {}).get("name", "").lower() == "epic":
            out["epic.id"] = parent["key"]
        elif epic_field and parent_fields.get(epic_field):
            out["epic.id"] = parent_fields[epic_field]
        else:
            grandparent = parent_fields.get("parent") or {}
            if grandparent.get("key") and _is_epic(grandparent):
                out["epic.id"] = grandparent["key"]
    return out


def _sanitize_value(value: str) -> str:
    """Limpia un valor para que no corrompa OTEL_RESOURCE_ATTRIBUTES.

    OTEL_RESOURCE_ATTRIBUTES es una cadena de pares clave=valor separados por
    comas. Un valor que contiene ',' o '=' parte el par siguiente y envenena la
    atribución de coste en silencio. Los espacios tampoco son seguros en todos
    los parsers.  Se sustituyen por '_' para que el atributo sea ilegible pero
    no rompa el formato; una cadena vacía se descarta en format_attributes.
    """
    return (value.replace(",", "_").replace("=", "_").replace(" ", "_")
            .replace("\r", "_").replace("\n", "_").replace("\t", "_"))


def _load_cache(cache_file: pathlib.Path) -> dict:
    """Lee solo una caché con forma válida; nunca la convierte en verdad."""
    parsed = read_json(cache_file, {})
    if not isinstance(parsed, dict):
        return {}
    return {str(key): value for key, value in parsed.items()
            if isinstance(value, dict)}


def _write_cache(cache_file: pathlib.Path, cache: dict) -> None:
    """Persiste el derivado mediante replace atómico o no cambia nada."""
    atomic_write_json(cache_file, cache, indent=None, sort_keys=True)


def clear_cache(ticket: str | None = None) -> bool:
    """Invalida de forma reversible todo el derivado o un ticket concreto."""
    current_cache = _cache_dir()
    cache_file = current_cache / "hierarchy.json"
    if ticket is None:
        try:
            cache_file.unlink()
            return True
        except FileNotFoundError:
            return False
    cache = _load_cache(cache_file)
    if ticket not in cache:
        return False
    cache.pop(ticket, None)
    try:
        current_cache.mkdir(parents=True, exist_ok=True)
        _write_cache(cache_file, cache)
    except OSError:
        return False
    return True


def _timestamp(entry: object) -> float:
    raw = entry.get("ts") if isinstance(entry, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            value = float(raw)
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    return float("-inf")


def _fresh(entry: object, now: float, ttl=None) -> bool:
    return (isinstance(entry, dict)
            and 0 <= now - _timestamp(entry) <= (TTL if ttl is None else ttl)
            and isinstance(entry.get("attrs", {}), dict))


def _bounded(cache: dict, maximum: int | None = None) -> dict:
    maximum = CACHE_MAX_ENTRIES if maximum is None else maximum
    if len(cache) <= maximum:
        return cache
    ordered = sorted(cache.items(), key=lambda item: (_timestamp(item[1]), item[0]))
    return dict(ordered[-maximum:])


def attributes(ticket: str, *, env=None) -> dict:
    """Return cached hierarchy attributes; Jira failure never blocks launch."""
    if not ticket or ticket == "untracked":
        return {}
    maximum = (CACHE_MAX_ENTRIES if env is None else positive_int_env(
        "GOVAI_HIERARCHY_CACHE_MAX_ENTRIES", DEFAULT_CACHE_MAX_ENTRIES, env=env))
    ttl = positive_float_env("GOVAI_HIERARCHY_CACHE_TTL_SECONDS", TTL, env=env)
    # Validate even on a cache hit, outside the optional-network failure handler.
    positive_float_env("GOVAI_HIERARCHY_TIMEOUT", JIRA_TIMEOUT, env=env)
    effective_env = os.environ if env is None else env
    base = effective_env.get("JIRA_BASE_URL", "").rstrip("/")
    epic_field = effective_env.get("JIRA_EPIC_FIELD", "customfield_10014").strip()
    try:
        source = hashlib.sha256(site_identity(base).encode()).hexdigest() if base else ""
    except ValueError:
        return {}

    # Si el directorio de caché no tiene permiso de escritura, lo intentamos
    # pero no fallamos si no podemos: la caché es una optimización, no un
    # requisito del arranque.
    current_cache = _cache_dir(env)
    try:
        ensure_private_directory(current_cache)
    except OSError:
        pass

    cache_file = current_cache / "hierarchy.json"
    cache = _load_cache(cache_file)

    entry = cache.get(ticket)
    now = time.time()
    if (not _fresh(entry, now, ttl) or entry.get("source") != source
            or entry.get("epic_field", "customfield_10014") != epic_field):
        try:
            resolved = resolve(ticket) if env is None else resolve(ticket, env=env)
            entry = {"ts": now, "attrs": resolved, "source": source, "epic_field": epic_field}
            cache[ticket] = entry
            _write_cache(cache_file, _bounded(cache, maximum))
        except Exception:  # noqa: BLE001 — sin Jira no hay jerarquía, y no pasa nada
            # Una entrada expirada/corrupta no sustituye a Jira como fuente.
            entry = {"attrs": {}}

    return dict(entry.get("attrs", {}) or {})


def format_attributes(ticket: str, *, env=None) -> str:
    raw = attributes(ticket) if env is None else attributes(ticket, env=env)
    parts = []
    for key, value in sorted(raw.items()):
        if key not in HIERARCHY_KEYS or not isinstance(value, str) or not value.strip():
            continue
        clean = _sanitize_value(str(value))
        if clean:
            parts.append(f",{key}={clean}")
    return "".join(parts)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    ticket = argv[0] if argv else ""
    rendered = format_attributes(ticket)
    if rendered:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
