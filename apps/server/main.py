#!/usr/bin/env python3
"""govai-server.py — servidor multiusuario de gobernanza (PHASE5 S1-S4).

Un despliegue por organización. Sirve la web con login, roles y vistas
recortadas; lee el coste desde Langfuse reutilizando los scripts del agent
mediante la API Python compartida. SQLite guarda
SOLO cuentas/sesiones/config/auditoría — jamás telemetría (BYOI intacto).

Roles: admin, manager, developer, client (ver matriz en PHASE5.md §3).
Ranking de developers: decisión del owner (2026-07-11) — disponible, con
salvaguardas por perfil regional (PHASE5.md §7): eu exige acuse de
transparencia; us directo; asia exige confirmación de aviso a empleados.

Arranque:  GOVAI_SERVER_DB=... GOVAI_ADMIN_PASSWORD=... server/govai-server.py
"""
import hashlib
import html
import http.cookies
import json
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from governance_ai.core import governance_config
from governance_ai.core.i18n import detect, t
from governance_ai.core import file_lock
from governance_ai.core.file_lock import InterProcessLock
from governance_ai.core.platform import (
    ensure_private_directory,
    set_private_permissions,
    state_dir,
    timestamp_tag,
)
from governance_ai.core.rate_limit import SlidingWindowRateLimiter
from governance_ai.core.validation import (
    InvalidConfiguration,
    boolean_env,
    parse_iso_datetime,
    port_from_env,
    positive_float_env,
    positive_int_env,
    tokens_match,
)
from governance_ai.governance import access, budgets as budget_engine, serialization
from governance_ai.governance.outcome_health import inspect_outcome_source
from governance_ai.governance.models import (
    AuditEvent, BaselineConfig, BaselineImpactSnapshot, BaselineKind,
    BaselineMetric, CohortThresholds, Dimension, OutcomeQuery,
    Notification, PortfolioSnapshot, Scope, Severity, TicketImpactSnapshot,
)
from governance_ai.governance.service import GovernanceService
from governance_ai.providers import (
    DEFAULT_WRITEBACK_TIMEOUT, DEFAULT_WRITEBACK_PAGE_SIZE, DEFAULT_WRITEBACK_MAX_PAGES, dispatcher,
)
from governance_ai.langfuse import backend
from governance_ai.providers.jira_outcomes import DEFAULT_JIRA_STATUS_MAP
from governance_ai.providers.outcome_config import parse_outcome_config
from governance_ai.providers.outcomes import (
    CombinedOutcomeSource, FailedOutcomeSource, configured_outcome_sources_dict,
)
from governance_ai.providers.trello_outcomes import DEFAULT_TRELLO_LIST_MAP
from governance_ai.reporting import governance_views as views, weekly, pilot
from governance_ai.web import (
    FormBodyError, FormBodyTooLarge, QueryParameterError, STANDARD_SECURITY_HEADERS,
    alert_callout, asset_response, kpi_grid, query_param_dimension,
    query_param_identity, query_param_int, read_form_params,
    reject_duplicate_params, render_csrf_input, render_table_cell,
    send_http_json, send_http_redirect, send_http_response,
    sparkline_points,
)

_positive_int_env = positive_int_env
_positive_float_env = positive_float_env

PORT = port_from_env("GOVAI_SERVER_PORT", 4490, allow_zero=True)
HOST = os.environ.get("GOVAI_SERVER_HOST", "127.0.0.1")
COOKIE_SECURE = boolean_env("GOVAI_COOKIE_SECURE", "0")
DB_PATH = os.environ.get("GOVAI_SERVER_DB", str(state_dir() / "server.db"))
SESSION_TTL = 12 * 3600
MAX_FORM_BYTES = 1024 * 1024


MalformedForm = FormBodyError
OversizedForm = FormBodyTooLarge


ROLES = ("admin", "manager", "developer", "client")
AGENT_ROLES = frozenset(("admin", "manager", "developer"))
# Única fuente de verdad de quién puede enviar cada POST: la consumen tanto las
# guardas de `do_POST` como su rama de cierre, para que no puedan divergir.
POST_ROUTE_ROLES = {
    "/api/agent-devices": ("admin", "manager", "developer"),
    "/users": ("admin",),
    "/config": ("admin",),
    "/credentials": ("admin",),
    "/policies": ("admin", "manager"),
    "/sync": ("admin", "manager"),
    "/alerts": ("admin",),
    "/backups": ("admin",),
}
PROFILES = ("eu", "us", "asia")
SCHEMA_VERSION = 3
RESTORE_CONFIRMATION = "RESTORE"
RESET_ADMIN_CONFIRMATION = "RESET-ADMIN"
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
DEFAULT_BRAND_COLOR = "#e67e22"


MAX_SQLITE_TIMEOUT = (2**31 - 1) / 1000  # SQLite busy_timeout uses signed milliseconds.
DEFAULT_SQLITE_BUSY_TIMEOUT = 10.0
DEFAULT_SQLITE_MAINTENANCE_TIMEOUT = 5.0
SQLITE_BUSY_TIMEOUT = DEFAULT_SQLITE_BUSY_TIMEOUT
SQLITE_MAINTENANCE_TIMEOUT = DEFAULT_SQLITE_MAINTENANCE_TIMEOUT

DEFAULT_LOGIN_FAILURE_LIMIT = 5
DEFAULT_LOGIN_FAILURE_WINDOW = 300.0
LOGIN_LIMITER = SlidingWindowRateLimiter(
    positive_int_env("GOVAI_LOGIN_FAILURE_LIMIT", DEFAULT_LOGIN_FAILURE_LIMIT),
    positive_float_env("GOVAI_LOGIN_FAILURE_WINDOW", DEFAULT_LOGIN_FAILURE_WINDOW),
)


def safe_brand_color(value: str | None) -> str:
    """Return a CSS-safe brand color without allowing style injection."""
    candidate = (value or "").strip()
    return candidate if _SAFE_COLOR.fullmatch(candidate) else DEFAULT_BRAND_COLOR



# --- almacenamiento ----------------------------------------------------------
def sqlite_timeout(default, *, env=None):
    value = positive_float_env("GOVAI_SQLITE_BUSY_TIMEOUT", default, allow_zero=True, env=env)
    if value > MAX_SQLITE_TIMEOUT:
        raise ValueError(f"GOVAI_SQLITE_BUSY_TIMEOUT must not exceed {MAX_SQLITE_TIMEOUT} seconds")
    return value


def _sqlite_connect(database, *, default_timeout=None, **kwargs):
    # Startup snapshots avoid reading settings while opening their own database.
    default = SQLITE_MAINTENANCE_TIMEOUT if default_timeout is None else default_timeout
    return sqlite3.connect(database, timeout=sqlite_timeout(default), **kwargs)


@contextmanager
def db():
    conn = _sqlite_connect(DB_PATH, default_timeout=SQLITE_BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _schema_version(conn):
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _set_schema_version(conn, version):
    if not isinstance(version, int) or not 0 <= version <= SCHEMA_VERSION:
        raise ValueError(f"invalid schema version: {version}")
    conn.execute(f"PRAGMA user_version = {version}")


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migration_0_to_1(conn):
    # Keep each DDL statement in the caller's transaction.  executescript()
    # implicitly commits before running, which would make a failed migration
    # leave a partially upgraded database.
    for statement in (
        """CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT,
          pass TEXT NOT NULL, role TEXT NOT NULL, projects TEXT DEFAULT '', lang TEXT DEFAULT 'es')""",
        """CREATE TABLE IF NOT EXISTS sessions(
          token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, csrf TEXT NOT NULL, expires REAL)""",
        """CREATE TABLE IF NOT EXISTS audit(
          id INTEGER PRIMARY KEY, ts TEXT DEFAULT (datetime('now')),
          actor TEXT, action TEXT, detail TEXT)""",
        "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)",
    ):
        conn.execute(statement)
    _set_schema_version(conn, 1)


def _migration_1_to_2(conn):
    # P-2: token API de solo-lectura por usuario (clientes/BI).  Checking the
    # table first makes this safe for databases created by the pre-versioning
    # server and for a partially completed upgrade.
    if "api_token" not in _columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN api_token TEXT")
    _set_schema_version(conn, 2)


def _migration_2_to_3(conn):
    """Per-device agent credentials.

    The token itself is deliberately not a database value.  A token contains
    the public device id and a high-entropy secret; only the scrypt hash of the
    latter is stored here.  Keeping the owner on the same SQLite database also
    makes the single-organization boundary explicit.
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS agent_devices(
          id TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL,
          device_name TEXT NOT NULL,
          scopes TEXT NOT NULL DEFAULT 'otlp:write,config:read',
          secret_hash TEXT NOT NULL,
          created_at TEXT NOT NULL,
          last_seen_at TEXT,
          expires_at TEXT,
          revoked_at TEXT,
          FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_devices_user "
        "ON agent_devices(user_id)"
    )
    _set_schema_version(conn, 3)


def _validate_connection(conn):
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise ValueError(f"integrity_check failed: {integrity}")
    version = _schema_version(conn)
    if version > SCHEMA_VERSION:
        raise ValueError(f"unsupported schema version: {version}")
    required = {
        "users": {"id", "email", "name", "pass", "role", "projects", "lang"},
        "sessions": {"token", "user_id", "csrf", "expires"},
        "audit": {"id", "ts", "actor", "action", "detail"},
        "settings": {"key", "value"},
    }
    if version >= 3:
        required["agent_devices"] = {
            "id", "user_id", "device_name", "scopes", "secret_hash",
            "created_at", "last_seen_at", "expires_at", "revoked_at",
        }
    for table, columns in required.items():
        actual = _columns(conn, table)
        if not actual:
            raise ValueError(f"missing table: {table}")
        missing = sorted(columns - actual)
        if missing:
            raise ValueError(f"missing columns in {table}: {', '.join(missing)}")
    if version >= 2 and "api_token" not in _columns(conn, "users"):
        raise ValueError("missing columns in users: api_token")
    return version


def validate_database(path):
    """Validate a SQLite file without creating or changing it.

    This deliberately uses only Python's stdlib SQLite API, so it also works in
    the Alpine image where the ``sqlite3`` command-line utility is absent.
    Returns ``(True, detail)`` or ``(False, reason)`` for CLI-friendly callers.
    """
    candidate = pathlib.Path(path).expanduser().resolve()
    if not candidate.is_file():
        return False, f"database does not exist: {candidate}"
    conn = None
    try:
        # A validation probe must not create journals/WAL state or otherwise
        # mutate an operator backup. URI mode=ro also makes the contract true
        # when the backup itself is intentionally read-only.
        conn = _sqlite_connect(f"{candidate.as_uri()}?mode=ro", uri=True)
        version = _validate_connection(conn)
        return True, f"schema={version} integrity=ok"
    except (OSError, sqlite3.Error, ValueError) as exc:
        return False, str(exc)
    finally:
        if conn is not None:
            conn.close()


def _copy_database(source, destination):
    src = _sqlite_connect(str(source))
    dst = _sqlite_connect(str(destination))
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()


def _backup_label(label):
    stamp = label or time.strftime("%Y%m%d")
    if not _SAFE_LABEL.fullmatch(stamp):
        raise ValueError("backup label contains unsafe characters")
    return stamp


def _backup_directory() -> pathlib.Path:
    return pathlib.Path(DB_PATH).parent / "backups"


def _validation_target(raw_target: str) -> pathlib.Path:
    """Allow validation only for the active DB or an owned backup file."""
    if not isinstance(raw_target, str) or not raw_target.strip():
        raise ValueError("backup target is empty")
    candidate = pathlib.Path(raw_target).expanduser().resolve()
    active = pathlib.Path(DB_PATH).resolve()
    backup_dir = _backup_directory().resolve()
    is_owned_backup = (candidate.parent == backup_dir
                       and candidate.name.startswith("server-")
                       and candidate.name.endswith(".db"))
    if candidate != active and not is_owned_backup:
        raise ValueError("backup target is outside the server backup directory")
    return candidate


def _prune_backups(current: pathlib.Path, retention: int) -> None:
    backups = sorted((p for p in current.parent.glob("server-*.db") if p != current),
                     key=lambda p: p.stat().st_mtime)
    # Un backup importado o un reloj corregido no debe desplazar la copia actual.
    for old in backups[:max(0, len(backups) - retention + 1)]:
        old.unlink()


def backup_once(label=None):
    """Create an atomic, consistent SQLite backup with configured retention."""
    with InterProcessLock(_backup_directory() / ".backup.lock"):
        source = pathlib.Path(DB_PATH)
        if not source.is_file():
            raise FileNotFoundError(f"database does not exist: {source}")
        retention = operational_integer("backup_retention")
        bdir = _backup_directory()
        bdir.mkdir(parents=True, exist_ok=True)
        try:
            bdir.chmod(0o700)
        except OSError:
            pass
        dest = bdir / f"server-{_backup_label(label)}.db"
        fd, temporary = tempfile.mkstemp(prefix=".server-backup-", suffix=".db", dir=bdir)
        os.close(fd)
        temporary_path = pathlib.Path(temporary)
        src = _sqlite_connect(str(source))
        try:
            dst = _sqlite_connect(str(temporary_path))
            try:
                with dst:
                    src.backup(dst)
                    _validate_connection(dst)
            finally:
                dst.close()
            os.replace(temporary_path, dest)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise
        finally:
            src.close()
        set_private_permissions(dest)
        _prune_backups(dest, retention)
        print(f"[server] backup: {dest.name} ({len(list(bdir.glob('server-*.db')))} retenidos)",
              flush=True)
        return dest


def restore_database(source, confirmation=None):
    """Restore *source* atomically after a confirmation token and safety backup.

    The source may be one schema version behind; ``init_db`` upgrades it after
    replacement.  If that upgrade fails, the safety backup is restored instead.
    """
    if confirmation != RESTORE_CONFIRMATION:
        raise ValueError(f"restore requires --confirm {RESTORE_CONFIRMATION}")
    source = pathlib.Path(source)
    target = pathlib.Path(DB_PATH)
    if not source.is_file():
        raise FileNotFoundError(f"restore source does not exist: {source}")
    if source.resolve() == target.resolve():
        raise ValueError("restore source must differ from the active database")
    valid, detail = validate_database(source)
    if not valid:
        raise ValueError(f"invalid restore source: {detail}")
    target.parent.mkdir(parents=True, exist_ok=True)
    safety = None
    rollback_source = None
    keep_rollback = False
    fd, temporary = tempfile.mkstemp(prefix=".server-restore-", suffix=".db",
                                      dir=target.parent)
    os.close(fd)
    temporary_path = pathlib.Path(temporary)
    try:
        _copy_database(source, temporary_path)
        valid, detail = validate_database(temporary_path)
        if not valid:
            raise ValueError(f"copied restore source is invalid: {detail}")
        # Copiar primero la fuente: el backup de seguridad puede podarla.
        if target.is_file() and target.stat().st_size:
            # El backup de seguridad usa `Connection.backup`, que exige una base legible.
            # Si la activa está corrupta —el escenario exacto para el que existe restore—
            # ese paso abortaba la restauración entera (hallazgo del goal 21, bloque B).
            # Sin base legible no hay backup consistente que tomar y tampoco hay nada a lo
            # que volver: se guarda una copia cruda para forense y se sigue adelante.
            if validate_database(target)[0]:
                safety = backup_once(f"{timestamp_tag()}-pre-restore-{os.getpid()}")
                # Una migración posterior también puede podar la copia de seguridad.
                # Conserva el rollback fuera del catálogo sujeto a retención.
                rollback_fd, rollback_name = tempfile.mkstemp(
                    prefix=".server-restore-safety-", suffix=".db", dir=target.parent)
                os.close(rollback_fd)
                rollback_source = pathlib.Path(rollback_name)
                _copy_database(safety, rollback_source)
            else:
                bdir = ensure_private_directory(_backup_directory())
                safety = bdir / (f"server-{timestamp_tag()}"
                                 f"-pre-restore-{os.getpid()}-corrupt.db")
                shutil.copy2(target, safety)
                set_private_permissions(safety)
                print(f"[server] restore: base activa ilegible, copia cruda en {safety.name}",
                      flush=True)
        os.replace(temporary_path, target)
        try:
            init_db()
            valid, detail = validate_database(target)
            if not valid:
                raise ValueError(detail)
            if rollback_source is not None:
                # Mantener disponible la copia anunciada al operador, incluso
                # cuando init_db creó y podó un backup de migración intermedio.
                with InterProcessLock(_backup_directory() / ".backup.lock"):
                    if not safety.is_file():
                        os.replace(rollback_source, safety)
                        rollback_source = safety
                    _prune_backups(safety, operational_integer("backup_retention"))
        except Exception:
            if rollback_source is not None:
                rollback = target.parent / f".server-rollback-{os.getpid()}.db"
                try:
                    _copy_database(rollback_source, rollback)
                    os.replace(rollback, target)
                except Exception as recovery_error:
                    keep_rollback = True
                    raise RuntimeError(t("srv.restore_recovery_failed").format(
                        path=rollback_source)) from recovery_error
            raise
    finally:
        temporary_path.unlink(missing_ok=True)
        if rollback_source is not None and rollback_source != safety and not keep_rollback:
            rollback_source.unlink(missing_ok=True)
    print(f"[server] restore: {target} (safety backup: {safety or 'none'})", flush=True)
    return safety


def init_db():
    state_dir = ensure_private_directory(pathlib.Path(DB_PATH).parent)
    existing = pathlib.Path(DB_PATH)
    if existing.is_file() and existing.stat().st_size:
        with _sqlite_connect(str(existing)) as probe:
            old_version = _schema_version(probe)
        if old_version < SCHEMA_VERSION:
            backup_once(f"{timestamp_tag()}-pre-migrate-{os.getpid()}")
    with db() as c:
        c.execute("PRAGMA foreign_keys=ON")
        version = _schema_version(c)
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"database schema {version} is newer than server {SCHEMA_VERSION}")
        while version < SCHEMA_VERSION:
            # BEGIN explícito: con el `isolation_level` heredado, el driver sqlite3
            # solo abre transacción implícita para DML. El DDL de las migraciones
            # corría en autocommit, así que un corte a mitad dejaba la columna nueva
            # puesta con `user_version` sin avanzar — exactamente el estado a medias
            # que se quería evitar (hallazgo del goal 21, bloque B). Dentro de la
            # transacción, el rollback se lleva también el ALTER y el PRAGMA.
            c.execute("BEGIN")
            if version == 0:
                _migration_0_to_1(c)
            elif version == 1:
                _migration_1_to_2(c)
            elif version == 2:
                _migration_2_to_3(c)
            c.execute("COMMIT")
            version = _schema_version(c)
        _validate_connection(c)
        if not c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            pwd = os.environ.get("GOVAI_ADMIN_PASSWORD") or secrets.token_urlsafe(12)
            c.execute("INSERT INTO users(email,name,pass,role) VALUES(?,?,?,?)",
                      ("admin@local", "Admin", hash_pw(pwd), "admin"))
            if not os.environ.get("GOVAI_ADMIN_PASSWORD"):
                print(f"[server] primer arranque: admin@local / {pwd}", flush=True)
        for k, v in (("region_profile", "eu"), ("ranking_ack", "0"),
                     ("agent_token", secrets.token_urlsafe(24)),
                     ("identities", ""), ("teams", ""), ("budgets", ""), ("policy", ""),
                     ("providers", ""), ("outcomes", ""),
                     ("brand_name", ""), ("brand_color", "#e67e22")):
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    # La DB contiene hashes, sesiones y tokens. chmod es efectivo en POSIX e inocuo
    # en Windows, donde la ACL la gestiona el instalador/operador.
    set_private_permissions(state_dir, is_dir=True)
    set_private_permissions(DB_PATH)


def backup_loop():
    """Copia periódica del SQLite en el hilo existente."""
    import threading
    initial_delay = operational_integer("backup_interval_seconds")
    def loop():
        delay = initial_delay
        while True:
            try:
                delay = operational_integer("backup_interval_seconds")
                backup_once(timestamp_tag(micro=True))
            except Exception as e:  # noqa: BLE001
                print(f"[server] backup falló: {e}", flush=True)
            time.sleep(delay)

    threading.Thread(target=loop, daemon=True).start()


def hash_pw(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + "$" + h.hex()


def check_pw(pw: str, stored: str) -> bool:
    try:
        salt_hex, h_hex = stored.split("$")
        h = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
        return secrets.compare_digest(h.hex(), h_hex)
    except Exception:  # noqa: BLE001
        return False


DEVICE_TOKEN_PREFIX = "govai_dev_"
DEVICE_TOKEN_SECRET_BYTES = 32
DEVICE_TOKEN_MAX_AGE_DAYS = 3650


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _device_hash(secret: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        secret.encode("utf-8"), salt=salt, n=2**14, r=8, p=1
    )
    return salt.hex() + "$" + digest.hex()


def _check_device_secret(secret: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        digest = hashlib.scrypt(
            secret.encode("utf-8"), salt=bytes.fromhex(salt_hex),
            n=2**14, r=8, p=1
        )
        return secrets.compare_digest(digest.hex(), digest_hex)
    except (TypeError, ValueError, UnicodeError):
        return False


def _device_token(device_id: str, secret: str) -> str:
    return f"{DEVICE_TOKEN_PREFIX}{device_id}_{secret}"


def _parse_device_token(token: str) -> tuple[str, str] | None:
    if not isinstance(token, str) or not token.startswith(DEVICE_TOKEN_PREFIX):
        return None
    value = token[len(DEVICE_TOKEN_PREFIX):]
    device_id, separator, secret = value.partition("_")
    if (not separator or not re.fullmatch(r"[0-9a-f]{32}", device_id)
            or not re.fullmatch(r"[A-Za-z0-9_-]{40,}", secret)):
        return None
    return device_id, secret


def create_agent_device(user_id: int, device_name: str, *,
                        scopes: str = "otlp:write,config:read",
                        expires_at: str | None = None,
                        actor: str | None = None,
                        conn=None) -> tuple[dict, str]:
    """Create a device and return its one-time token.

    The returned token is intentionally never reconstructed from the database:
    callers must show it immediately and place it in the client's private
    configuration.  This function never logs it.
    """
    if not isinstance(device_name, str):
        raise ValueError("device name is invalid")
    device_name = device_name.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,95}", device_name):
        raise ValueError("device name is invalid")
    scope_values = [item.strip() for item in (scopes or "").split(",") if item.strip()]
    if not scope_values or any(item not in {"otlp:write", "config:read"}
                               for item in scope_values):
        raise ValueError("device scopes are invalid")
    if expires_at:
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                raise ValueError
            expires_at = expiry.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            raise ValueError("device expiry is invalid") from None
        if expiry <= _utc_now():
            raise ValueError("device expiry must be in the future")
    device_id = secrets.token_hex(16)
    secret = secrets.token_urlsafe(DEVICE_TOKEN_SECRET_BYTES)
    token = _device_token(device_id, secret)
    own_connection = conn is None
    if own_connection:
        context = db()
        conn = context.__enter__()
    try:
        user = conn.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            raise ValueError("device owner does not exist")
        created_at = _utc_now().isoformat()
        conn.execute(
            """INSERT INTO agent_devices
               (id,user_id,device_name,scopes,secret_hash,created_at,expires_at)
               VALUES(?,?,?,?,?,?,?)""",
            (device_id, user_id, device_name, ",".join(dict.fromkeys(scope_values)),
             _device_hash(secret), created_at, expires_at),
        )
        if actor:
            log_audit(actor, "agent_device_create",
                      f"user_id={user_id};device_id={device_id}", conn=conn)
        result = {
            "id": device_id, "user_id": user_id, "device_name": device_name,
            "scopes": ",".join(dict.fromkeys(scope_values)),
            "created_at": created_at, "expires_at": expires_at,
        }
        if own_connection:
            context.__exit__(None, None, None)
        return result, token
    except Exception as exc:
        if own_connection:
            context.__exit__(type(exc), exc, exc.__traceback__)
        raise


def verify_agent_token(token: str, *, touch: bool = True,
                       required_scope: str = "otlp:write"):
    """Return (device row, reason), without exposing token material."""
    parsed = _parse_device_token(token)
    if not parsed:
        return None, "invalid"
    device_id, secret = parsed
    with db() as conn:
        lookup = ("SELECT d.*,u.email,u.role FROM agent_devices d "
                  "JOIN users u ON u.id=d.user_id WHERE d.id=?")
        row = conn.execute(lookup, (device_id,)).fetchone()
        if not row or not _check_device_secret(secret, row["secret_hash"]):
            return None, "invalid"
        verified_hash = row["secret_hash"]
        if touch:
            conn.execute("BEGIN IMMEDIATE")
        # La comprobación costosa del secreto no bloquea escritores. Autorizar
        # contra una lectura nueva evita aceptar revocaciones/roles ya cambiados.
        row = conn.execute(lookup, (device_id,)).fetchone()
        if not row or row["secret_hash"] != verified_hash:
            return None, "invalid"
        if row["role"] not in AGENT_ROLES:
            return None, "role"
        if row["revoked_at"]:
            return None, "revoked"
        if row["expires_at"]:
            expiry = parse_iso_datetime(row["expires_at"])
            if expiry is None or expiry <= _utc_now():
                return None, "expired"
        if required_scope not in {s.strip() for s in row["scopes"].split(",")}:
            return None, "scope"
        if touch:
            now = _utc_now()
            now_text = now.isoformat()
            # La transacción serializa los usos antes de tomar el reloj y consultar
            # la última auditoría. last_seen conserva la actividad de cada petición.
            conn.execute("UPDATE agent_devices SET last_seen_at=? WHERE id=?",
                         (now_text, device_id))
            last_audit = conn.execute(
                "SELECT ts FROM audit WHERE action='agent_device_use' AND detail=? ORDER BY id DESC LIMIT 1",
                (f"device_id={device_id}",)).fetchone()
            previous = None
            if last_audit and isinstance(last_audit["ts"], str):
                # SQLite datetime('now') histórico guarda UTC sin sufijo.
                previous = (parse_iso_datetime(last_audit["ts"])
                            or parse_iso_datetime(last_audit["ts"] + "Z"))
            interval = operational_integer("device_usage_audit_interval_seconds", conn=conn)
            should_audit = (previous is None or now < previous
                            or (now - previous).total_seconds() >= interval)
            if should_audit:
                log_audit(
                    f"user:{row['user_id']}", "agent_device_use",
                    f"device_id={device_id}", conn=conn, timestamp=now_text,
                )
            row = conn.execute(lookup, (device_id,)).fetchone()
        return row, "ok"


def revoke_agent_device(device_id: str, *, actor: str | None = None) -> bool:
    if not re.fullmatch(r"[0-9a-f]{32}", device_id or ""):
        return False
    with db() as conn:
        row = conn.execute("SELECT id FROM agent_devices WHERE id=?",
                           (device_id,)).fetchone()
        if not row:
            return False
        now = _utc_now().isoformat()
        conn.execute("UPDATE agent_devices SET revoked_at=? "
                     "WHERE id=? AND revoked_at IS NULL", (now, device_id))
        if actor:
            log_audit(actor, "agent_device_revoke", f"device_id={device_id}",
                      conn=conn)
        return True


def rotate_agent_device(device_id: str, device_name: str, *,
                        owner_id: int, scopes: str,
                        expires_at: str | None = None,
                        actor: str | None = None) -> tuple[dict, str]:
    """Revoke and replace a device atomically."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT user_id,revoked_at FROM agent_devices WHERE id=?",
            (device_id,),
        ).fetchone()
        if not old or old["user_id"] != owner_id or old["revoked_at"]:
            raise ValueError("device_not_found")
        now = _utc_now().isoformat()
        conn.execute("UPDATE agent_devices SET revoked_at=? WHERE id=?",
                     (now, device_id))
        if actor:
            log_audit(actor, "agent_device_revoke", f"device_id={device_id}",
                      conn=conn)
        return create_agent_device(
            owner_id, device_name, scopes=scopes, expires_at=expires_at,
            actor=actor, conn=conn,
        )


def agent_config_for_device(row) -> dict:
    """Return client configuration only; upstream credentials never leave server."""
    domain = os.environ.get("GOVAI_DOMAIN", "localhost").strip()
    endpoint = os.environ.get(
        "GOVAI_REMOTE_OTLP_ENDPOINT",
        f"https://{domain}/otlp/v1/traces",
    )
    parsed = urllib.parse.urlsplit(endpoint)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or any(char.isspace() or ord(char) < 32 for char in endpoint)
    ):
        raise ValueError("GOVAI_REMOTE_OTLP_ENDPOINT must be an https URL without query")
    try:
        if not parsed.hostname or parsed.port is None and ":" in parsed.netloc:
            raise ValueError
    except ValueError:
        raise ValueError("GOVAI_REMOTE_OTLP_ENDPOINT has an invalid host") from None
    return {
        "otlp_endpoint": endpoint,
        "device_id": row["id"],
        "user_id": str(row["user_id"]),
        "device_name": row["device_name"],
        "scopes": row["scopes"],
        "expires_at": row["expires_at"],
    }


def setting(key, value=None, *, conn=None, default=""):
    if conn is not None:
        if value is None:
            row = conn.execute("SELECT value FROM settings WHERE key=?",
                               (key,)).fetchone()
            return row["value"] if row else default
        conn.execute("REPLACE INTO settings(key,value) VALUES(?,?)",
                     (key, value))
        return None
    with db() as c:
        return setting(key, value, conn=c, default=default)


OPERATIONAL_INTEGERS = {
    "writeback_page_size": ("GOVAI_WRITEBACK_PAGE_SIZE", DEFAULT_WRITEBACK_PAGE_SIZE, 1, 100, "writeback_page_size"),
    "writeback_max_pages": ("GOVAI_WRITEBACK_MAX_PAGES", DEFAULT_WRITEBACK_MAX_PAGES, 1, 1000, "writeback_max_pages"),
    "login_failure_limit": ("GOVAI_LOGIN_FAILURE_LIMIT", DEFAULT_LOGIN_FAILURE_LIMIT, 1, None, "login_failure_limit"),
    "device_usage_audit_interval_seconds": ("GOVAI_DEVICE_USAGE_AUDIT_INTERVAL_SECONDS", 300, 60, 86400, "device_usage_audit_interval"),
    "login_delay_ms": ("GOVAI_LOGIN_DELAY_MS", 300, 300, 5000, "login_delay"),
    "session_ttl_seconds": ("GOVAI_SESSION_TTL_SECONDS", SESSION_TTL, 60, 2592000, "session_ttl"),
    "backup_retention": ("GOVAI_BACKUP_RETENTION", 14, 1, 1000, "backup_retention"),
    "backup_interval_seconds": ("GOVAI_BACKUP_INTERVAL_SECONDS", 86400, 60, 2592000, "backup_interval"),
}
SQLITE_SETTINGS = {
    "sqlite_busy_timeout_seconds": ("GOVAI_SQLITE_BUSY_TIMEOUT", DEFAULT_SQLITE_BUSY_TIMEOUT,
                                    0, MAX_SQLITE_TIMEOUT, "sqlite_busy_timeout"),
    "sqlite_maintenance_timeout_seconds": ("GOVAI_SQLITE_BUSY_TIMEOUT", DEFAULT_SQLITE_MAINTENANCE_TIMEOUT,
                                           0, MAX_SQLITE_TIMEOUT, "sqlite_maintenance_timeout"),
}
OPERATIONAL_SETTINGS = {
    **SQLITE_SETTINGS,
    "lock_timeout_seconds": ("GOVAI_LOCK_TIMEOUT", file_lock.DEFAULT_TIMEOUT,
                             0, file_lock.MAX_TIMEOUT, "lock_timeout"),
    **OPERATIONAL_INTEGERS,
    "login_failure_window": ("GOVAI_LOGIN_FAILURE_WINDOW", DEFAULT_LOGIN_FAILURE_WINDOW, 0, None, "login_failure_window"),
    "provider_timeout_seconds": ("GOVAI_PROVIDER_TIMEOUT", dispatcher.DEFAULT_PROVIDER_TIMEOUT,
                                 0, None, "provider_timeout"),
    "webhook_timeout_seconds": ("GOVAI_WEBHOOK_TIMEOUT", pilot.DEFAULT_WEBHOOK_TIMEOUT,
                                0, None, "webhook_timeout"),
    "writeback_timeout_seconds": ("GOVAI_WRITEBACK_TIMEOUT", DEFAULT_WRITEBACK_TIMEOUT,
                                  0, None, "writeback_timeout"),
}
LANGFUSE_SERVER_SETTINGS = {
    name.removeprefix("GOVAI_").lower(): name for name in backend.TRANSPORT_SETTINGS
}
OPERATIONAL_SETTINGS.update({
    key: (name, default, 1 if validator is positive_int_env else 0,
          options.get("maximum"), "langfuse_transport")
    for key, name in LANGFUSE_SERVER_SETTINGS.items()
    for default, validator, options in (backend.TRANSPORT_SETTINGS[name],)
})


def operational_number(key, raw=None):
    if key in OPERATIONAL_INTEGERS:
        return operational_integer(key, raw)
    env_name, default, _minimum, _maximum, _label = OPERATIONAL_SETTINGS[key]
    if raw is None:
        raw = os.environ.get(env_name)
        if raw is None:
            raw = setting(key, default=str(default))
    if not isinstance(raw, str):
        raise ValueError(key)
    if key == "lock_timeout_seconds":
        return file_lock.timeout_value(env_name, default, env={env_name: raw})
    if key in SQLITE_SETTINGS:
        return sqlite_timeout(default, env={env_name: raw})
    if key in LANGFUSE_SERVER_SETTINGS:
        return backend.transport_value(env_name, env={env_name: raw})
    return dispatcher.require_positive_number(float(raw), name=key)


def operational_integer(key, raw=None, *, conn=None):
    """El entorno del despliegue precede a SQLite; entradas inválidas fallan."""
    env_name, default, minimum, maximum, _label = OPERATIONAL_INTEGERS[key]
    if raw is None:
        raw = os.environ.get(env_name)
        if raw is None:
            raw = setting(key, default=str(default), conn=conn)
    if key == "login_failure_limit" and isinstance(raw, str):
        return positive_int_env(key, default, env={key: raw})
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal():
        raise ValueError(key)
    value = int(raw)
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(key)
    return value


def session_ttl(raw=None):
    return operational_integer("session_ttl_seconds", raw)


def settings_snapshot(keys):
    # All related values come from one SQLite read transaction.
    keys = tuple(keys)
    if not keys:
        return {}
    with db() as c:
        rows = c.execute(
            "SELECT key,value FROM settings WHERE key IN (%s)" %
            ",".join("?" for _ in keys), keys).fetchall()
    values = {row["key"]: row["value"] for row in rows}
    return {key: values.get(key, "") for key in keys}


def log_audit(actor, action, detail="", *, conn=None, timestamp=None):
    if conn is not None:
        conn.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(COALESCE(?,datetime('now')),?,?,?)",
                     (timestamp, actor, action, detail))
        return
    with db() as c:
        log_audit(actor, action, detail, conn=c, timestamp=timestamp)


def reset_admin_password(email: str, confirmation: str):
    """Recover one existing admin without deleting the organization database."""
    if confirmation != RESET_ADMIN_CONFIRMATION:
        raise ValueError(f"reset requires --confirm {RESET_ADMIN_CONFIRMATION}")
    password = os.environ.get("GOVAI_ADMIN_PASSWORD", "")
    if not password:
        raise ValueError("GOVAI_ADMIN_PASSWORD is empty")
    valid, detail = validate_database(DB_PATH)
    if not valid:
        raise ValueError(f"database validation failed: {detail}")
    safety = backup_once(f"{timestamp_tag()}-pre-admin-reset")
    with db() as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE email=? AND role='admin'", (email,)
        ).fetchone()
        if not row:
            raise ValueError(f"existing admin not found: {email}")
        conn.execute("UPDATE users SET pass=? WHERE id=?", (hash_pw(password), row["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
        conn.execute(
            "INSERT INTO audit(actor,action,detail) VALUES(?,?,?)",
            ("offline-recovery", "admin_password_reset", email),
        )
    return safety


# --- consultas de coste (API compartida, nunca CLI/subprocess) ----------------
def run_report(*args, timeout=60, lang=None):
    del timeout  # retained for compatibility with callers
    cfg = settings_snapshot(("identities", "teams", "budgets"))
    _rc, output = weekly.capture(
        list(args), lang=lang,
        identities_toml=cfg["identities"], teams_toml=cfg["teams"],
        budgets_toml=cfg["budgets"],
    )
    output = output or t("srv.no_data", lang or "es")
    # La vista HTML histórica usa casing legible para la cabecera inglesa;
    # conservarlo aquí mantiene el contrato visible del portal.
    return output.replace("COST USD", "cost USD") if lang == "en" else output


def access_for(user) -> access.AccessScope:
    """Alcance de lectura de un rol, aplicado antes de consultar y de renderizar.

    El cliente ve sus prefijos y ninguna persona; cero prefijos significa cero
    datos. El aislamiento del developer no es por proyecto sino por usuario, y
    va en el scope de la consulta, no aquí.
    """
    if user["role"] == "client":
        return access.AccessScope.of_projects(user["projects"], people=False)
    return access.AccessScope.everything()


class SqliteAuditSink:
    """`AuditSink` del dominio sobre la tabla `audit` que el Server ya tenía.

    No es un almacén nuevo ni una segunda copia de la telemetría: se guarda
    quién, qué y bajo qué reglas, con códigos de razón. Coste, tokens y prompts
    se quedan en Langfuse; duplicarlos aquí crearía una verdad paralela que
    nadie reconciliaría, justo lo que el producto promete no hacer.

    Es el mismo puerto que escribe `JsonlAuditSink` en el equipo del
    desarrollador, así que un evento significa lo mismo en los dos sitios.
    """

    def record(self, event: AuditEvent) -> None:
        codes = [code for code in (event.detail or "").split(",") if code]
        detail = " ".join(filter(None, [
            event.action.value if event.action else "",
            "rules=" + (",".join(event.rule_ids) or "-"),
            "codes=" + (",".join(codes) or "-"),
            " ".join(f"{name}={value}"
                     for name, value in sorted(event.scope.as_dict().items())),
        ]))
        log_audit(event.actor, event.kind, detail[:500])


AUDIT = SqliteAuditSink()


def audit_access(user, kind: str, detail: str = "") -> None:
    """Quién miró qué gobernanza. La consulta, nunca las cifras que devolvió."""
    AUDIT.record(AuditEvent(kind=kind, actor=user["email"], scope=Scope(),
                            detail=detail))


def configured_outcome_sources(settings=None):
    """Construye las fuentes reales del Server y conserva el estado de configuración."""
    settings = settings or {"outcomes": setting("outcomes")}
    try:
        cfg = parse_outcome_config(settings["outcomes"])
    except ValueError as exc:
        return None, {}, exc
    sources = configured_outcome_sources_dict(cfg)
    return cfg, sources, None


def configured_outcome_source(settings=None):
    """Construye la fuente compuesta del Server desde su configuración central."""
    cfg, sources, error = configured_outcome_sources(settings)
    if error is not None:
        return FailedOutcomeSource(t("ui.outcomes_invalid_file", "es").format(
            error=error))
    del cfg
    return CombinedOutcomeSource(*sources.values()) if sources else None


def governance(user=None, *, scope=None, settings=None) -> GovernanceService:
    """Servicio compartido con la configuración central del Server.

    Central de verdad: si la organización no distribuye presupuestos, no debe
    colarse el budgets.toml del contenedor por detrás. A caller that also
    needs provider routing can pass the same snapshot to avoid mixing versions.
    """
    cfg = settings or settings_snapshot(
        ("budgets", "policy", "identities", "teams", "outcomes"))
    return views.service(
        access_for(user) if user is not None else (scope or access.AccessScope.everything()),
        budgets_toml=cfg["budgets"], policy_toml=cfg["policy"],
        identities_toml=cfg["identities"], teams_toml=cfg["teams"],
        central=True, audit_sink=AUDIT,
        outcome_source=configured_outcome_source(cfg))


def organization_budget_report(lang="es") -> str:
    """Presupuestos centrales contra el gasto medido, vía el servicio compartido."""
    return views.budget_text(governance(), days=30, lang=lang)


def client_report(user, days=30, lang="es") -> str:
    """Vista de cliente: SOLO sus proyectos y SIN personas."""
    return views.client_csv(governance(user), access_for(user), days=days, lang=lang)


def project_series(user, weeks: int = 8):
    """Serie semanal de gasto de los proyectos del cliente."""
    if access_for(user).sees_nothing:
        return []
    series = views.cost_series(governance(user), weeks=weeks)
    return [(label, float(amount)) for label, amount in series.points]


def series_svg(series, color="#e67e22", lang="es"):
    if len(series) < 2:
        return f"<p>{html.escape(t('srv.series_pending', lang))}</p>"
    color = safe_brand_color(color)
    vals = [v for _, v in series]
    top = max(vals) or 1.0
    w, h = 560, 90
    pts = sparkline_points(vals, width=w, height=h, padding_y=14, offset_y=6)
    return (f'<svg width="{w}" height="{h}"><polyline points="{pts}" fill="none" '
            f'stroke="{html.escape(color)}" stroke-width="2"/>'
            f'<text x="4" y="12" font-size="10" fill="currentColor" '
            f'style="color:var(--tblr-body-color)">{html.escape(str(series[0][0]))} … '
            f'{html.escape(str(series[-1][0]))} · {html.escape(t("srv.series_max_week", lang).format(amount=top))}'
            f'</text></svg>')


def project_budget_line(user, lang="es") -> str:
    """Estado contra el presupuesto acordado de cada proyecto del cliente."""
    return views.project_budget_text(governance(user), access_for(user), days=30,
                                     lang=lang)


def _statement_month(moment: datetime, timezone_name: str) -> str:
    """Etiqueta el extracto con el mismo calendario que limita sus datos."""
    return moment.astimezone(budget_engine.zone(timezone_name)).strftime("%Y-%m")


def statement_html(user, lang) -> str:
    """Extracto mensual imprimible (Ctrl-P -> PDF), con branding."""
    brand = setting("brand_name") or t("srv.welcome", lang)
    color = safe_brand_color(setting("brand_color"))
    rows, total = [], 0.0
    service = governance(user)
    # El mes del extracto es el de la organización, no el del reloj UTC.
    snapshot = service.snapshot(views.month_query(
        timezone_name=service.configuration.timezone_name))
    if snapshot.degraded:
        # Un extracto con ceros parecería una factura de cero euros.
        return (f'<h2>{html.escape(brand)}</h2><p>'
                f'{html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</p>')
    month = _statement_month(snapshot.query.end,
                             service.configuration.timezone_name)
    for row in snapshot.rows:
        cost, n = float(row.cost), row.traces
        total += cost
        rows.append(f"<tr><td>{html.escape(row.key or 'untracked')}</td><td>{n}</td>"
                    f"<td style='text-align:right'>{views.format_money(cost)}</td></tr>")
    heading = t("srv.statement_title", lang).format(month=month)
    generated = t("srv.generated_at", lang).format(
        timestamp=time.strftime("%Y-%m-%d %H:%M"))
    return (f'<style>@media print {{ .lang, form, .nav {{ display:none }} }}'
            f'h2{{color:{html.escape(color)}}}</style>'
            f'<h2>{html.escape(brand)} — {html.escape(heading)}</h2>'
            f'<table><caption>{html.escape(heading)}</caption><thead><tr>'
            f'<th scope="col">{t("srv.ticket", lang)}</th>'
            f'<th scope="col">{t("srv.sessions", lang)}</th>'
            f'<th scope="col">{t("srv.cost_usd", lang)}</th></tr></thead><tbody>'
            + "".join(rows) +
            f'<tr><th scope="row">{t("srv.total", lang)}</th><td></td>'
            f'<td style="text-align:right">{views.format_money(total)}</td></tr>'
            f'</tbody></table><p><small>{t("srv.measured_note", lang)} '
            f'{html.escape(generated)}</small></p>')


def ranking_report(lang) -> str:
    snap = settings_snapshot(("region_profile", "ranking_ack"))
    prof = snap["region_profile"]
    if prof in ("eu", "asia") and snap["ranking_ack"] != "1":
        blocked_key = "srv.rank_blocked_eu" if prof == "eu" else "srv.rank_blocked_asia"
        return t("srv.blocked", lang) + ": " + t(blocked_key, lang)
    return t("srv.rank_note", lang) + "\n\n" + run_report("--by-user", lang=lang)


def parse_scope_str(s: str) -> Scope:
    s = (s or "").strip()
    if not s or s.lower() == "global":
        return Scope()
    if ":" in s:
        kind, _, val = s.partition(":")
        kind_clean, val_clean = kind.strip().lower(), val.strip()
        if kind_clean not in views.DIMENSIONS:
            raise InvalidQueryParameter("scope", "unknown dimension")
        if not val_clean:
            raise InvalidQueryParameter("scope", "value must not be empty")
        dim = views.DIMENSIONS[kind_clean]
        return Scope().with_dimension(dim, val_clean)
    return Scope(ticket=s)


# --- HTTP --------------------------------------------------------------------
def current_user(handler):
    try:
        cookie = http.cookies.SimpleCookie(handler.headers.get("Cookie", ""))
    except http.cookies.CookieError:
        return None
    tok = cookie.get("session")
    if not tok:
        return None
    with db() as c:
        row = c.execute(
            "SELECT u.*, s.csrf FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token=? AND s.expires>?", (tok.value, time.time())).fetchone()
    return row


PAGE_CSS = """:root{color-scheme:light dark;font-family:system-ui}body{max-width:960px;
margin:0 auto;padding:1.2rem}button,input,select{padding:.45rem;border-radius:.4rem;
border:1px solid #8884}button{cursor:pointer;background:#7772221a}
pre{background:#00000014;padding:1rem;border-radius:.6rem;white-space:pre-wrap}
.grid{display:flex;gap:.5rem;flex-wrap:wrap;margin:1rem 0}.lang{float:right}
.nav{display:flex;gap:.7rem;align-items:center;flex-wrap:wrap}.logout-form{display:inline;margin:0}
table{border-collapse:collapse}td,th{border:1px solid #8884;padding:.3rem .6rem}"""


class InvalidQueryParameter(QueryParameterError):
    """Filtro HTTP inválido que no debe convertirse en otra consulta."""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    # ---------- helpers ----------
    def _security_headers(self):
        for name, value in STANDARD_SECURITY_HEADERS:
            self.send_header(name, value)

    def _send(self, code, body, ctype="text/html; charset=utf-8", cookies=(),
              headers=()):
        if ctype.startswith("application/json"):
            send_http_json(self, code, body, cookies=cookies, headers=headers)
            return
        send_http_response(self, code, body, ctype=ctype, cookies=cookies,
                           headers=headers, cache_control="no-store")

    def _send_json(self, code, data, cookies=(), headers=()):
        send_http_json(self, code, data, cookies=cookies, headers=headers)

    def _redirect(self, to, cookies=()):
        send_http_redirect(self, to, code=303, cookies=cookies)

    def _form(self):
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if transfer_encoding and transfer_encoding.strip():
            # Este servidor solo implementa cuerpos delimitados por una única
            # cabecera Content-Length; aceptar chunked dejaría bytes sin
            # consumir y podría desalinear la siguiente petición keep-alive.
            raise MalformedForm("unsupported transfer encoding")
        return read_form_params(self.rfile, self.headers, MAX_FORM_BYTES)

    def _bearer_token(self):
        authorization = self.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        return token.strip() if separator and scheme.lower() == "bearer" else ""

    def _lang(self, user=None):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,
                                  keep_blank_values=True)
        return detect(q.get("lang", [""])[0] or (user["lang"] if user else ""),
                      self.headers.get("Accept-Language", ""))

    def _page(self, lang, title, inner, user=None):
        nav = ""
        if user:
            nav = (f'<div class="nav">{html.escape(user["email"])} · '
                   f'{t("srv.role", lang)}: {user["role"]} · '
                   f'<form class="logout-form" method="post" action="/logout">'
                   f'{render_csrf_input(user["csrf"])}'
                   f'<button type="submit">{t("srv.logout", lang)}</button></form></div>')
        other = "en" if lang == "es" else "es"
        brand = setting("brand_name")
        color = safe_brand_color(setting("brand_color"))
        shown = (f"{html.escape(brand)} · {html.escape(title)}"
                 if brand else html.escape(title))
        skip_label = t("web.skip_content", lang)
        return (f'<!doctype html><html lang="{html.escape(lang)}"><head>'
                f'<meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<meta name="description" content="AI cost and delivery governance">'
                f'<title>{shown}</title>'
                f'<link rel="stylesheet" href="/assets/tabler-1.4.0.min.css">'
                f'<link rel="stylesheet" href="/assets/govai.css">'
                f'<style>{PAGE_CSS}'
                f'h1{{border-bottom:3px solid {html.escape(color)}}}</style>'
                f'</head><body><a class="gov-skip-link" href="#main">'
                f'{html.escape(skip_label)}</a><header>'
                f'<div class="lang"><a href="?lang={other}">{other.upper()}</a></div>'
                f'<h1>🎛️ {shown}</h1>{nav}</header>'
                f'<main id="main">{inner}</main></body></html>')

    def _invalid_configuration(self, user, lang, exc, *, json_response=False):
        """Expose corrupt central maps as unavailable, never as a server 500."""
        detail = str(exc)
        if json_response:
            return self._send(503, json.dumps({
                "error": "invalid_configuration", "detail": detail,
            }), "application/json")
        body = (f'<p>{html.escape(t("srv.invalid_config_section", lang).format(section="identities/teams"))}: '
                f'{html.escape(detail)}</p>')
        return self._send(503, self._page(lang, t("srv.welcome", lang), body, user))

    def sync_view(self, user, lang):
        service = governance(user)
        snapshot, entries = views.mirrors(svc=service, days=30)
        degraded = snapshot.degraded or bool(service.configuration.errors)

        header_warn = ""
        if degraded:
            header_warn = alert_callout(
                f"{views.unverifiable(snapshot.degraded_reason or '; '.join(service.configuration.errors), lang)}: {t('srv.sync_disabled', lang)}.",
                kind="warning")

        rows = []
        see_cmt = t("srv.see_comment", lang)
        for entry in entries:
            ticket = html.escape(entry.ticket)
            cost_str = views.format_money(entry.cost)
            status = html.escape(entry.budget_state or "ok")
            comment = html.escape(entry.text())
            rows.append(f'<tr><td>{ticket}</td><td>{cost_str}</td><td>{status}</td><td><details><summary>{see_cmt}</summary><pre>{comment}</pre></details></td></tr>')

        empty_msg = t("srv.empty", lang)
        empty_tr = f'<tr><td colspan="4">{empty_msg}</td></tr>'
        rows_html = "".join(rows) if rows else empty_tr
        th_t = t("srv.ticket", lang).capitalize()
        th_c = t("srv.cost_usd", lang)
        th_b = t("srv.budget_title", lang)
        th_m = t("srv.comment", lang)
        preview_table = (f'<table><thead><tr><th scope="col">{th_t}</th>'
                         f'<th scope="col">{th_c}</th><th scope="col">{th_b}</th>'
                         f'<th scope="col">{th_m}</th></tr></thead><tbody>'
                         f'{rows_html}</tbody></table>')

        disabled_attr = ' disabled="disabled"' if degraded else ""
        title_sync = t("srv.sync", lang) + " (" + t("srv.dry_run", lang) + ")"
        title_real = t("srv.real_sync", lang)
        btn_real = t("srv.run_real", lang)
        warn_real = t("srv.real_sync_warning", lang)
        type_sync = t("srv.type_sync", lang)

        actions_html = (f'<form method="post" action="/sync">'
                        f'{render_csrf_input(user["csrf"])}'
                        f'<button name="mode" value="dry">{title_sync}</button>'
                        f'<fieldset><legend>{title_real}</legend>'
                        f'<p>{warn_real}</p>'
                        f'<label>{type_sync} <input name="confirm" autocomplete="off"{disabled_attr}></label> '
                        f'<button name="mode" value="real"{disabled_attr}>{btn_real}</button>'
                        f'</fieldset></form>')

        return f'{header_warn}<h3>{t("srv.preview", lang)}</h3>{preview_table}{actions_html}'

    def costs_view(self, user, lang, dimension, scope=Scope()):
        days = self.param_int("days", 30, 365)
        snapshot = governance(user).snapshot(
            views.query(
                days=days, dimension=dimension, scope=scope,
                allow_aggregate=(dimension is Dimension.MODEL
                                 and scope.ticket is None
                                 and scope.user is None)))
        if snapshot.degraded:
            return f'<p>{html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</p>'
        label_key = {Dimension.TICKET: "cli.ticket", Dimension.USER: "cli.user",
                     Dimension.TEAM: "cli.team", Dimension.EPIC: "cli.epic",
                     Dimension.MODEL: "cli.model"}.get(dimension, "cli.ticket")
        if dimension is Dimension.MODEL:
            self._row_header = False
            rows = [[row.key or t("cli.no_model", lang), views.format_money(row.cost),
                     row.total_tokens] for row in snapshot.rows]
            table = self._table(
                (t("cli.model", lang), t("cli.cost", lang),
                 t("cli.tokens", lang)), rows,
                t("cli.no_traces", lang).format(days=days, suffix=""))
            total = t("cli.model_total", lang).format(
                total=float(snapshot.total_cost), days=days)
            return table + f"<p>{html.escape(total)}</p>"
        context_key = "cli.tickets" if dimension is Dimension.USER else "cli.devs"
        rows = []
        for row in snapshot.rows:
            key = row.key or "untracked"
            context = ", ".join(value or "untracked" for value in row.context) or "-"
            rows.append([key, views.format_money(row.cost), row.traces,
                         row.observations, context])
        self._row_header = True
        cost_label = t("cli.cost", lang)
        if lang == "en":
            cost_label = cost_label.replace("COST USD", "cost USD")
        table = self._table(
            (t(label_key, lang), cost_label, t("cli.traces", lang),
             t("cli.obs", lang), t(context_key, lang)), rows,
            t("cli.no_traces", lang).format(days=days, suffix=""))
        total = t("cli.total", lang).format(
            total=float(snapshot.total_cost), traces=snapshot.traces,
            obs=snapshot.observations, units=snapshot.units.units,
            pct=snapshot.units.window_fraction,
            limit=snapshot.units.monthly_limit or 0, days=days)
        self._row_header = False
        return table + f"<p>{html.escape(total)}</p>"

    def ranking_view(self, user, lang):
        config_state = settings_snapshot(("region_profile", "ranking_ack"))
        prof = config_state["region_profile"]
        if prof == "eu" and config_state["ranking_ack"] != "1":
            return (f'<p>{html.escape(t("srv.blocked", lang))}: '
                    f'{html.escape(t("srv.rank_blocked_eu", lang))}</p>')
        if prof == "asia" and config_state["ranking_ack"] != "1":
            return (f'<p>{html.escape(t("srv.blocked", lang))}: '
                    f'{html.escape(t("srv.rank_blocked_asia", lang))}</p>')
        return (f'<p>{html.escape(t("srv.rank_note", lang))}</p>'
                + self.costs_view(user, lang, Dimension.USER))

    # ---------- GET ----------
    def do_GET(self):  # noqa: C901
        url = urllib.parse.urlsplit(self.path)

        if url.path == "/health":
            return self._send(200, '{"status":"ok"}', "application/json")

        if url.path == "/internal/agent-auth":
            expected = os.environ.get("GOVAI_INTERNAL_SERVICE_SECRET", "")
            supplied = self.headers.get("X-GovAI-Internal-Secret", "")
            if not tokens_match(supplied, expected):
                return self._send_json(403, {"error": "internal_auth"})
            token = self._bearer_token()
            device, reason = verify_agent_token(
                token, required_scope="otlp:write")
            if not device:
                return self._send_json(
                    401 if reason in {"invalid", "role"} else 403,
                    {"error": "device_auth"},
                )
            return self._send_json(200, {
                "device_id": device["id"],
                "user_id": str(device["user_id"]),
                "scopes": device["scopes"],
                "expires_at": device["expires_at"],
            })

        if url.path.startswith("/assets/"):
            code, data, ctype = asset_response(url.path)
            return self._send(code, data, ctype)

        user = current_user(self)
        lang = self._lang(user)

        if url.path == "/agent-config":
            token = self._bearer_token()
            bundle_keys = ("agent_token", "identities", "teams", "budgets",
                           "policy", "providers", "outcomes")
            device, reason = verify_agent_token(token, required_scope="config:read")
            if device:
                if "config:read" not in {s.strip() for s in device["scopes"].split(",")}:
                    return self._send(403, "forbidden", "text/plain")
                bundle = settings_snapshot(bundle_keys[1:])
                try:
                    bundle.update(agent_config_for_device(device))
                except ValueError:
                    return self._send(503, '{"error":"remote_endpoint_misconfigured"}',
                                      "application/json")
                return self._send(200, json.dumps(bundle), "application/json")
            # The historical organization token is deliberately a loopback-only
            # compatibility path.  It is never accepted by remote OTLP ingress.
            legacy_remote = (
                os.environ.get("GOVAI_ALLOW_LEGACY_AGENT_TOKEN", "0") == "1"
                and self.headers.get("X-Forwarded-Proto", "").lower() == "https"
            )
            if not token or (
                self.client_address[0] not in {"127.0.0.1", "::1"}
                and not legacy_remote
            ):
                return self._send(401 if reason == "invalid" else 403,
                                  "forbidden", "text/plain")
            bundle = settings_snapshot(bundle_keys)
            expected = bundle.pop("agent_token", "")
            if not tokens_match(token, expected):
                return self._send(403, "forbidden", "text/plain")
            return self._send(200, json.dumps(bundle), "application/json")

        if url.path == "/api/client/costs.json":
            # P-2: token de SOLO lectura para el BI del cliente (sin cuenta/sesión).
            tok = self._bearer_token()
            with db() as c:
                row = c.execute("SELECT * FROM users WHERE api_token=? AND role='client'",
                                (tok,)).fetchone() if tok else None
            if not row:
                return self._send(403, '{"error":"token"}', "application/json")
            try:
                snapshot = governance(row).snapshot(views.query(days=30))
            except InvalidConfiguration as exc:
                return self._invalid_configuration(row, self._lang(row), exc,
                                                   json_response=True)
            log_audit(row["email"], "api_client_costs")
            if snapshot.degraded:
                # El BI del cliente debe poder distinguir "no hubo gasto" de
                # "no se pudo leer": un 200 con ceros mentiría en su cuadro.
                return self._send(503, json.dumps(
                    {"error": "unavailable", "detail": snapshot.degraded_reason}),
                    "application/json")
            agg = {(row_item.key or "untracked"): {
                "cost_usd": float(row_item.cost), "sessions": row_item.traces}
                for row_item in snapshot.rows}
            return self._send(200, json.dumps({"days": 30, "tickets": agg}),
                              "application/json")

        if url.path == "/api/agent-devices":
            if not user:
                return self._send_json(401, {"error": "authentication_required"})
            if user["role"] not in AGENT_ROLES:
                return self._send_json(403, {"error": "forbidden"})
            with db() as c:
                if user["role"] == "admin":
                    rows = c.execute(
                        "SELECT id,user_id,device_name,scopes,created_at,last_seen_at,"
                        "expires_at,revoked_at FROM agent_devices ORDER BY created_at"
                    ).fetchall()
                else:
                    rows = c.execute(
                        "SELECT id,user_id,device_name,scopes,created_at,last_seen_at,"
                        "expires_at,revoked_at FROM agent_devices "
                        "WHERE user_id=? ORDER BY created_at", (user["id"],)
                    ).fetchall()
            return self._send_json(200, {"devices": [dict(row) for row in rows]})

        if url.path == "/login":
            inner = (f'<form method="post" action="/login">'
                     f'<input name="email" placeholder="{t("srv.email", lang)}" autofocus> '
                     f'<input name="password" type="password" placeholder="{t("srv.password", lang)}"> '
                     f'<button>{t("srv.login", lang)}</button></form>')
            if "err" in url.query:
                inner += f'<p style="color:#c33">{t("srv.bad_login", lang)}</p>'
            return self._send(200, self._page(lang, t("srv.welcome", lang), inner))

        if not user:
            return self._redirect("/login")

        if url.path == "/logout":
            return self._send(405, "POST required", "text/plain",
                              headers=(("Allow", "POST"),))

        if url.path == "/":
            return self._send(200, self._page(lang, t("srv.welcome", lang),
                                              self.dashboard(user, lang), user))

        # Los filtros del cockpit viajan en la query; las vistas los leen por
        # aquí en lugar de recibir la URL entera y volver a parsearla.
        self.params = urllib.parse.parse_qs(url.query, keep_blank_values=True)
        if self.query_access_allowed(url.path, user):
            try:
                self.validate_query(url.path)
            except InvalidQueryParameter as exc:
                if url.path.endswith(".json"):
                    return self._send(400, json.dumps({
                        "error": "invalid_parameter", "parameter": exc.name,
                        "detail": exc.detail,
                    }), "application/json")
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    f'<p>{html.escape(t("srv.invalid_query", lang).format(parameter=exc.name))}</p>',
                    user))

        if url.path == "/governance.json":
            if user["role"] not in ("admin", "manager"):
                return self._send(403, '{"error":"forbidden"}', "application/json")
            days, dimension = self.param_int("days", 30, 365), self.param_dimension()
            # Un export se lleva datos fuera del portal: queda registrado con la
            # consulta exacta, para poder responder después "¿quién sacó esto?".
            audit_access(user, "governance.export",
                         f"days={days},dimension={dimension.value}")
            try:
                snapshot = governance(user).snapshot(
                    views.query(days=days, dimension=dimension))
            except InvalidConfiguration as exc:
                return self._invalid_configuration(user, lang, exc,
                                                   json_response=True)
            return self._send(503 if snapshot.degraded else 200,
                              json.dumps(serialization.snapshot_dict(snapshot),
                                         ensure_ascii=False),
                              "application/json")

        if url.path in ("/impact.json", "/portfolio.json", "/baseline.json"):
            if user["role"] not in ("admin", "manager"):
                return self._send(403, '{"error":"forbidden"}',
                                  "application/json")
            try:
                if url.path == "/impact.json":
                    snapshot = self.impact_snapshot(user)
                    payload = serialization.ticket_impact_snapshot_dict(snapshot)
                    action = "impact.export"
                elif url.path == "/portfolio.json":
                    snapshot = self.portfolio_snapshot(user)
                    payload = serialization.portfolio_snapshot_dict(snapshot)
                    action = "portfolio.export"
                else:
                    snapshot = self.baseline_snapshot(user)
                    payload = serialization.baseline_impact_snapshot_dict(snapshot)
                    action = "baseline.export"
            except InvalidConfiguration as exc:
                return self._invalid_configuration(user, lang, exc,
                                                   json_response=True)
            audit_access(user, action, f"days={self.param_int('days', 30, 90)}")
            return self._send(503 if snapshot.degraded else 200,
                              json.dumps(payload, ensure_ascii=False),
                              "application/json")

        view = url.path.strip("/")
        try:
            body, code = self.render_view(view, user, lang)
        except InvalidConfiguration as exc:
            return self._invalid_configuration(user, lang, exc)
        if url.path == "/auditlog" and "csv" in self.params:
            return self._send(
                code, body, "text/csv; charset=utf-8",
                headers=(("Content-Disposition", 'attachment; filename="audit-log.csv"'),))
        return self._send(code, self._page(lang, t("srv.welcome", lang),
                                           body, user))

    #: Filtros de la petición en curso; vacío en las vistas que no los usan.
    params: dict = {}

    def validate_query(self, path):
        """Valida filtros que cambian el conjunto de datos consultado."""
        reject_duplicate_params(self.params, error_factory=InvalidQueryParameter)
        for name in ("ticket", "team", "issue_type", "key"):
            if name in self.params:
                query_param_identity(self.params, name, error_factory=InvalidQueryParameter)
        cost_paths = {
            "/me", "/costs", "/teams", "/epics", "/models",
        }
        impact_paths = {
            "/impact", "/impact.json", "/portfolio", "/portfolio.json",
            "/baseline", "/baseline.json", "/outcomes",
        }
        if path in ("/governance", "/governance.json"):
            self.param_int("days", 30, 365)
            self.param_dimension()
        elif path in cost_paths:
            self.param_int("days", 30, 365)
        elif path in impact_paths:
            self.param_int("days", 30, 90)
            if path in ("/portfolio", "/portfolio.json"):
                self.portfolio_dimension()
            if path in ("/baseline", "/baseline.json"):
                self.param_int("baseline_days", 30, 90)
        elif path == "/auditlog":
            self.param_int("page", 1, 1000)
        elif path == "/policies":
            parse_scope_str(self.param("scope", "global"))

    @staticmethod
    def query_access_allowed(path, user):
        """Evita que la validación de filtros se convierta en un chequeo de rol."""
        role = user["role"]
        if path in {"/governance", "/governance.json", "/impact", "/impact.json",
                    "/portfolio", "/portfolio.json", "/baseline", "/baseline.json",
                    "/outcomes"}:
            return role in ("admin", "manager")
        if path in {"/costs", "/teams", "/epics", "/models"}:
            return role in ("admin", "manager")
        if path == "/me":
            return role in ("developer", "admin", "manager")
        if path == "/auditlog":
            return role == "admin"
        return True

    def portfolio_dimension(self):
        values = self.params.get("by")
        if values and len(values) != 1:
            raise InvalidQueryParameter("by", "must appear exactly once")
        name = (values[0] if values else "epic").strip()
        if name not in {"epic", "team", "project"}:
            raise InvalidQueryParameter("by", "must be epic, team, or project")
        return {"epic": Dimension.EPIC, "team": Dimension.TEAM,
                "project": Dimension.PROJECT}[name]

    def param(self, name, default=""):
        return (self.params.get(name) or [default])[0].strip()

    def param_int(self, name, default, maximum):
        return query_param_int(
            self.params, name, default, maximum,
            error_factory=InvalidQueryParameter,
        )

    def param_dimension(self):
        return query_param_dimension(
            self.params, views.DIMENSIONS, Dimension.TICKET,
            error_factory=InvalidQueryParameter,
        )

    def cockpit(self, user, lang):
        """Cockpit de gobernanza: filtros, gasto, presupuestos, reglas y hallazgos.

        Una sola lectura por sección y todas del mismo servicio central: el
        número que aquí se ve es el que el launcher aplica.
        """
        pre = lambda s: f"<pre>{html.escape(s)}</pre>"  # noqa: E731
        days = self.param_int("days", 30, 365)
        dimension = self.param_dimension()
        audit_access(user, "governance.view",
                     f"days={days},dimension={dimension.value}")
        service = governance(user)
        snapshot = service.snapshot(views.query(days=days, dimension=dimension))
        options = "".join(
            f'<option value="{name}"'
            + (" selected" if value is dimension else "")
            + f">{html.escape(name)}</option>"
            for name, value in sorted(views.DIMENSIONS.items()))
        form = (f'<form method="get" action="/governance">'
                f'<input type="hidden" name="lang" value="{html.escape(lang)}">'
                f'<label>{t("gov.days", lang)} '
                f'<input name="days" type="number" min="1" max="365" value="{days}">'
                f'</label> <label>{t("gov.dimension", lang)} '
                f'<select name="dimension">{options}</select></label> '
                f'<button>{t("gov.apply", lang)}</button> '
                f'<a href="/governance.json?days={days}&dimension={dimension.value}">'
                f'<button type="button">{t("gov.export", lang)}</button></a></form>')
        errors = service.configuration.errors
        header = (f'<p style="color:#c33">{t("gov.config_errors", lang)}: '
                  f'{html.escape("; ".join(errors))}</p>' if errors else "")
        spend = (views.unverifiable(snapshot.degraded_reason, lang)
                 if snapshot.degraded else
                 t("gov.spend_total", lang).format(
                     total=float(snapshot.total_cost),
                     days=snapshot.query.measured_days, traces=snapshot.traces))
        rows = "".join(
            f"<tr><td>{html.escape(row.key or 'untracked')}</td>"
            f"<td style='text-align:right'>${float(row.cost):.4f}</td>"
            f"<td style='text-align:right'>{row.traces}</td></tr>"
            for row in snapshot.rows)
        table = (f'<table><thead><tr><th scope="col">{html.escape(dimension.value)}</th>'
                 f'<th scope="col">{t("srv.cost_usd", lang)}</th>'
                 f'<th scope="col">{t("srv.sessions", lang)}</th>'
                 f'</tr></thead><tbody>{rows}</tbody></table>' if rows else "")
        policy_link = f'<p><a href="/policies?lang={lang}"><button type="button">📋 {t("srv.policies", lang)}</button></a></p>'
        return (f'<h2>{t("gov.cockpit", lang)}</h2>' + header + form + policy_link
                + f'<h3>{t("gov.spend", lang)}</h3>' + pre(spend) + table
                + f'<h2>{t("srv.budgets_all", lang)}</h2>'
                + pre(views.budget_text(service, days=days, lang=lang))
                + f'<h3>{t("gov.violations", lang)}</h3>'
                + pre("\n".join(views.violation_lines(snapshot, lang)))
                + f'<h3>{t("gov.rules", lang)}</h3>'
                + pre("\n".join(views.rule_lines(service, lang)))
                + f'<h2>{t("srv.forecast", lang)}</h2>'
                + pre(views.forecast_text(service, lang=lang))
                + f'<h2>{t("srv.cache", lang)}</h2>'
                + pre(views.cache_text(service, days=7, lang=lang)))

    def policies_view(self, user, lang):
        policy_settings = settings_snapshot(("budgets", "policy", "identities", "teams", "outcomes", "providers"))
        service = governance(user, settings=policy_settings)
        cfg = service.configuration
        editor_settings = policy_settings
        # GovernanceConfiguration expone budgets y policies; nunca "rules". Un fallback
        # a ese nombre solo serviria para que un doble de test con la forma equivocada
        # pasara mientras produccion falla, que es justo el fallo que cerro este view.
        budgets = cfg.budgets
        policies = cfg.policies
        rule_rows = []
        for r in list(budgets):
            status = t("srv.applicable", lang) if r.enabled else t("srv.disabled", lang)
            if cfg.errors:
                status = f"INVALID_CONFIG ({'; '.join(cfg.errors)})"
            dim_val = r.dimension.value
            match_val = r.match
            scope_desc = f"{dim_val}:{match_val}"
            period_kind = r.period.value
            limit_val = r.limit
            rule_rows.append(
                f"<tr><td><code>{html.escape(r.id)}</code></td><td>{html.escape(scope_desc)}</td>"
                f"<td>{period_kind}</td><td>${float(limit_val):.2f}</td><td>{cfg.currency}</td><td>{r.priority}</td>"
                f"<td>{status}</td></tr>"
            )
        for p in policies:
            status = t("srv.applicable", lang) if p.enabled else t("srv.disabled", lang)
            if cfg.errors:
                status = f"INVALID_CONFIG ({'; '.join(cfg.errors)})"
            dim_val = p.dimension.value
            match_val = p.match
            scope_desc = f"{dim_val}:{match_val}"
            rule_rows.append(
                f"<tr><td><code>{html.escape(p.id)}</code></td><td>{html.escape(scope_desc)}</td>"
                f"<td>{p.when}</td><td>{p.action.value}</td><td>{cfg.currency}</td><td>{p.priority}</td>"
                f"<td>{status}</td></tr>"
            )
        rules_table = (f'<table><thead><tr><th scope="col">{t("srv.col_id", lang)}</th>'
                       f'<th scope="col">{t("srv.col_scope", lang)}</th>'
                       f'<th scope="col">{t("srv.col_period", lang)}</th>'
                       f'<th scope="col">{t("srv.col_limit", lang)}</th>'
                       f'<th scope="col">{t("srv.col_currency", lang)}</th>'
                       f'<th scope="col">{t("srv.col_priority", lang)}</th>'
                       f'<th scope="col">{t("srv.col_status", lang)}</th></tr></thead>'
                       f'<tbody>{"".join(rule_rows)}</tbody></table>'
                       if rule_rows else f'<p>{t("srv.no_rules_table", lang)}</p>')

        scope_query = self.param("scope", "global")
        parsed_scope = parse_scope_str(scope_query)
        matched_rules = service.governing_rules(parsed_scope)
        matched_lines = [f"• {r.id}: {r.dimension.value}:{r.match} -> {r.limit:.2f} USD ({r.period.value})" for r in matched_rules]
        no_rules_text = t("srv.no_rules_applicable", lang)
        resolver_html = (f'<form method="get" action="/policies">'
                         f'<input type="hidden" name="lang" value="{html.escape(lang)}">'
                         f'<label>{t("srv.scope_to_resolve", lang)}: <input name="scope" value="{html.escape(scope_query)}"></label> '
                         f'<button>{t("srv.resolve", lang)}</button></form>'
                         f'<pre>{html.escape(chr(10).join(matched_lines) or no_rules_text)}</pre>')

        editor_html = (f'<form method="post" action="/policies">'
                       f'{render_csrf_input(user["csrf"])}'
                       f'<h4>budgets.toml</h4><textarea name="budgets" rows="6" style="width:100%;">{html.escape(editor_settings["budgets"])}</textarea><br>'
                       f'<h4>policy.toml</h4><textarea name="policy" rows="6" style="width:100%;">{html.escape(editor_settings["policy"])}</textarea><br>'
                       f'<button>{t("srv.validate_and_save", lang)}</button></form>')

        prop_card = (f'<div class="card"><h3>{t("srv.deployment_props", lang)}</h3>'
                     f'<p>• <b>{t("srv.single_currency", lang)}:</b> {cfg.currency}</p>'
                     f'<p>• <b>{t("srv.org_tz", lang)}:</b> {cfg.timezone_name}</p></div>')

        err_header = alert_callout(
            f"{t('gov.config_errors', lang)}: {'; '.join(cfg.errors)}",
            kind="warning") if cfg.errors else ""

        return (f'{err_header}'
                f'<div class="card"><h3>{t("srv.rules_active", lang)}</h3>{rules_table}</div>'
                f'<div class="card"><h3>{t("srv.scope_resolver", lang)}</h3>{resolver_html}</div>'
                f'{prop_card}'
                f'<div class="card"><h3>{t("srv.rule_editor", lang)}</h3>{editor_html}</div>')

    def alerts_view(self, user, lang):
        service = governance(user)
        cfg = service.configuration
        test_btn = ""
        if user["role"] == "admin":
            test_btn = (f'<form method="post" action="/alerts" style="margin-top:12px;">'
                        f'{render_csrf_input(user["csrf"])}'
                        f'<input type="hidden" name="mode" value="test">'
                        f'<button>{t("srv.send_test_alert", lang)}</button></form>')

        webhook_configured = bool(os.environ.get("GOVAI_WEBHOOK_URL", "").strip())
        channel_label = (t("srv.configured", lang) if webhook_configured
                         else t("srv.no_webhook", lang))
        no_err = t("srv.none", lang)
        alerts_info = (f'<div class="card"><h3>{t("srv.alert_config", lang)}</h3>'
                       f'<p>{t("srv.channel_configured", lang)}: <code>{html.escape(channel_label)}</code></p>'
                       f'<p>{t("srv.config_errors_label", lang)}: <code>{html.escape("; ".join(cfg.errors) or no_err)}</code></p>'
                       f'{test_btn}</div>')
        return alerts_info

    def auditlog_view(self, user, lang):
        actor_f = self.param("actor")
        action_f = self.param("action")
        q_f = self.param("q")
        page_val = self.param_int("page", 1, 1000)
        limit_val = 50

        where = []
        params = []
        if actor_f:
            where.append("actor LIKE ?")
            params.append(f"%{actor_f}%")
        if action_f:
            where.append("action LIKE ?")
            params.append(f"%{action_f}%")
        if q_f:
            where.append("(detail LIKE ? OR actor LIKE ? OR action LIKE ?)")
            params.extend([f"%{q_f}%", f"%{q_f}%", f"%{q_f}%"])

        where_clause = " WHERE " + " AND ".join(where) if where else ""

        with db() as c:
            total_count = c.execute(f"SELECT count(*) FROM audit{where_clause}", params).fetchone()[0]
            offset = (page_val - 1) * limit_val
            rows = c.execute(f"SELECT ts,actor,action,detail FROM audit{where_clause} ORDER BY id DESC LIMIT {limit_val} OFFSET {offset}", params).fetchall()

        if "csv" in self.params:
            audit_access(user, "auditlog.export", f"query={q_f},page={page_val}")
            csv_cols = ("ts", "actor", "action", "detail")
            return views.render_csv(
                csv_cols,
                ([row[col] for col in csv_cols] for row in rows)
            ), 200

        ph_actor = t("srv.actor", lang)
        ph_action = t("srv.action", lang)
        ph_search = t("srv.search_ph", lang)
        btn_filter = t("srv.filter_btn", lang)
        btn_export = t("srv.export_csv", lang)

        filter_form = (f'<form method="get" action="/auditlog">'
                       f'<input type="hidden" name="lang" value="{html.escape(lang)}">'
                       f'<input name="actor" placeholder="{ph_actor}" value="{html.escape(actor_f)}"> '
                       f'<input name="action" placeholder="{ph_action}" value="{html.escape(action_f)}"> '
                       f'<input name="q" placeholder="{ph_search}" value="{html.escape(q_f)}"> '
                       f'<button>{btn_filter}</button> '
                       f'<a href="/auditlog?csv=1&q={html.escape(q_f)}"><button type="button">{btn_export}</button></a></form>')

        table_rows = []
        for r in rows:
            act = html.escape(r["action"])
            table_rows.append(f'<tr><td>{html.escape(r["ts"])}</td><td>{html.escape(r["actor"])}</td><td><code>{act}</code></td><td><code>{html.escape(r["detail"] or "")}</code></td></tr>')

        pagination = f'<p>{t("srv.total_records", lang).format(total=total_count, page=page_val)}</p>'
        th_ts = t("srv.timestamp", lang)
        th_act = t("srv.actor", lang)
        th_ac = t("srv.action", lang)
        th_dt = t("srv.detail", lang)
        table = (f'<table><thead><tr><th scope="col">{th_ts}</th>'
                 f'<th scope="col">{th_act}</th><th scope="col">{th_ac}</th>'
                 f'<th scope="col">{th_dt}</th></tr></thead><tbody>'
                 f'{"".join(table_rows)}</tbody></table>')
        return f'<div class="card">{filter_form}{pagination}{table}</div>', 200

    def users_view(self, user, lang):
        with db() as c:
            rows = c.execute("SELECT email,role,projects,api_token IS NOT NULL AND api_token != '' AS has_token FROM users ORDER BY id").fetchall()
        table = (f'<table><thead><tr><th scope="col">{t("srv.email", lang)}</th>'
                 f'<th scope="col">{t("srv.table_role", lang)}</th>'
                 f'<th scope="col">{t("srv.table_projects", lang)}</th>'
                 f'<th scope="col">{t("srv.bi_token", lang)}</th></tr></thead><tbody>') + "".join(
            f"<tr><td>{html.escape(r['email'])}</td><td>{r['role']}</td>"
            f"<td>{html.escape(r['projects'] or '')}</td>"
            f"<td>{self.credential_form(user, lang, 'bi', r['email']) if r['has_token'] else '—'}</td></tr>"
            for r in rows) + "</tbody></table>"
        opts = "".join(f'<option value="{html.escape(r)}">{html.escape(r)}</option>' for r in ROLES)
        warnings = (f'<div style="font-size:0.82rem;color:var(--tblr-secondary-color);margin-bottom:12px;">'
                    f'<p>{t("srv.user_warn_sessions", lang)}</p>'
                    f'<p>{t("srv.user_warn_bi", lang)}</p>'
                    f'<p>{t("srv.user_warn_admin", lang)}</p></div>')
        form = (f'<h3>{t("srv.add_user", lang)}</h3>{warnings}'
                f'<form method="post" action="/users">'
                f'{render_csrf_input(user["csrf"])}'
                f'<input name="email" placeholder="{t("srv.email", lang)}" required> '
                f'<input name="password" type="password" '
                f'placeholder="{t("srv.password", lang)}" required> '
                f'<select name="role">{opts}</select> '
                f'<input name="projects" placeholder="{t("srv.projects_placeholder", lang)}"> '
                f'<label><input type="checkbox" name="rotate_api_token"> '
                f'{t("srv.rotate_bi", lang)}</label> '
                f'<button>+</button></form>')
        return table + f'<p>{t("srv.credential_hint", lang)}</p>' + form

    def credential_form(self, user, lang, kind, email=""):
        return (f'<form method="post" action="/credentials">'
                f'{render_csrf_input(user["csrf"])}'
                f'<input type="hidden" name="kind" value="{kind}">'
                f'<input type="hidden" name="email" value="{html.escape(email, quote=True)}">'
                f'<button>{t("srv.download_credential", lang)}</button></form>')

    def config_view(self, user, lang):
        state = settings_snapshot(("region_profile", "ranking_ack", "identities",
                                   "teams", "budgets", "policy", "providers",
                                   "outcomes", "brand_name", "brand_color"))
        operational_fields = []
        for key, (env_name, _default, minimum, maximum, label) in OPERATIONAL_SETTINGS.items():
            fixed = env_name in os.environ
            is_langfuse = key in LANGFUSE_SERVER_SETTINGS
            integer = key in OPERATIONAL_INTEGERS or (is_langfuse and
                backend.TRANSPORT_SETTINGS[env_name][1] is positive_int_env)
            maximum_attr = (f'max="{maximum}" ' if maximum is not None else "")
            maximum_attr += 'step="1" ' if integer else 'step="any" '
            running = ({"login_failure_limit": LOGIN_LIMITER.limit,
                        "login_failure_window": LOGIN_LIMITER.window_seconds}).get(key)
            if key == "lock_timeout_seconds":
                running = file_lock.default_timeout()
            if key in SQLITE_SETTINGS:
                running = sqlite_timeout(SQLITE_BUSY_TIMEOUT if key == "sqlite_busy_timeout_seconds"
                                         else SQLITE_MAINTENANCE_TIMEOUT)
            if is_langfuse:
                running = backend.transport_snapshot()[env_name]
            field_label = t("ui." + env_name.lower() if is_langfuse else "srv." + label, lang)
            running_text = (t("srv.operational_running", lang).format(value=running)
                            if running is not None else "")
            operational_fields.append(
                f'<p><label>{field_label} '
                f'<input name="{key}" type="number" min="{minimum}" {maximum_attr}'
                f'value="{operational_number(key)}" {"disabled" if fixed else ""}></label><br>'
                f'{t("srv." + label + "_apply", lang)} '
                f'{running_text} '
                f'{t("srv.operational_fixed", lang).format(variable=env_name) if fixed else ""}</p>')
        ttl_field = "".join(operational_fields)
        prof = state["region_profile"]
        ack = state["ranking_ack"] == "1"
        popts = "".join(f'<option {"selected" if p == prof else ""}>{p}</option>'
                        for p in PROFILES)
        ack_label = t("srv.ack_eu" if prof == "eu" else "srv.ack_asia", lang)
        try:
            outcome_config = parse_outcome_config(state["outcomes"])
            transport_hint = t("outcomes.transport_hint", lang).format(
                timeout=outcome_config.timeout_seconds, pages=outcome_config.max_pages, size=outcome_config.page_size,
                retries=outcome_config.max_retries, base=outcome_config.retry_base_delay,
                delay=outcome_config.retry_max_delay)
        except ValueError as exc:
            transport_hint = str(exc)
        areas = "".join(
            f'<h4>{k}.toml</h4><textarea name="{k}" rows="4" cols="70">'
            f'{html.escape(state[k])}</textarea><br>'
            for k in ("identities", "teams", "budgets", "policy", "providers",
                      "outcomes"))
        return (f'<form method="post" action="/config">'
                f'{render_csrf_input(user["csrf"])}'
                f'<p>{t("srv.profile", lang)}: <select name="region_profile">{popts}</select></p>'
                f'<p><label><input type="checkbox" name="ranking_ack" '
                f'{"checked" if ack else ""}> {ack_label}</label></p>'
                f'<p>{t("srv.white_label", lang)}: '
                f'<input name="brand_name" placeholder="{t("srv.name", lang)}" '
                f'value="{html.escape(state["brand_name"])}"> '
                f'<input name="brand_color" type="color" '
                f'value="{html.escape(safe_brand_color(state["brand_color"]))}"></p>'
                f'{ttl_field}{areas}<p>{html.escape(transport_hint)}</p>'
                f'<p>{t("srv.agent_token", lang)}: '
                f'<label><input type="checkbox" name="rotate_agent_token"> '
                f'{t("srv.rotate_agent", lang)}</label></p>'
                f'<button>{t("srv.save", lang)}</button></form>'
                f'<p>{t("srv.credential_hint", lang)}</p>'
                f'{self.credential_form(user, lang, "agent")}')

    def backups_view(self, user, lang):
        backups = sorted(_backup_directory().glob("server-*.db"), reverse=True)
        backup_rows = []
        val_btn = t("srv.validate_backup", lang)
        for b in backups:
            size_kb = b.stat().st_size / 1024
            name = b.name
            backup_rows.append(f'<tr><td>{name}</td><td>{size_kb:.1f} KB</td><td><form method="post" action="/backups" style="display:inline;">{render_csrf_input(user["csrf"])}<input type="hidden" name="action" value="validate"><input type="hidden" name="target" value="{html.escape(str(b))}"><button type="submit">{val_btn}</button></form></td></tr>')

        no_b = t("srv.no_backups", lang)
        th_f = t("srv.file", lang)
        th_s = t("srv.size", lang)
        th_a = t("srv.action", lang)
        empty_row = f'<tr><td class="text-secondary" colspan="3">{html.escape(no_b)}</td></tr>'
        rows_markup = "".join(backup_rows) if backup_rows else empty_row
        table = (f'<table><thead><tr><th scope="col">{th_f}</th>'
                 f'<th scope="col">{th_s}</th><th scope="col">{th_a}</th>'
                 f'</tr></thead><tbody>{rows_markup}</tbody></table>')

        create_btn = t("srv.create_backup", lang)
        create_form = (f'<form method="post" action="/backups" style="margin-bottom:16px;">'
                       f'{render_csrf_input(user["csrf"])}'
                       f'<input type="hidden" name="action" value="create">'
                       f'<button>➕ {create_btn}</button></form>')

        restore_title = t("srv.restore_title", lang)
        restore_hint = (f'<div class="card"><h3>{restore_title}</h3>'
                        f'<p>{t("srv.restore_cmd_hint", lang)}</p>'
                        f'<pre>python3 -m apps.server.main --restore-db &lt;ruta-al-backup.db&gt; --confirm RESTORE</pre></div>')

        return f'<div class="card">{create_form}{table}</div>{restore_hint}'

    def projects_view(self, user, lang):
        color = safe_brand_color(setting("brand_color"))

        def pre(s: str) -> str:
            return f"<pre>{html.escape(s)}</pre>"

        body = (series_svg(project_series(user), color, lang)
                + f'<h3>{t("srv.budget_title", lang)}</h3>'
                + pre(project_budget_line(user, lang))
                + f'<h3>{t("srv.details_30d", lang)}</h3>'
                + pre(client_report(user, lang=lang))
                + f'<p class="nav"><a href="/statement?lang={lang}">'
                f'<button>{t("srv.statement", lang)}</button></a></p>')
        return body

    def statement_view(self, user, lang):
        stmt = statement_html(user, lang)
        disclaimer = (f'<div style="margin-top:16px;padding:12px;border:1px solid var(--tblr-border-color);border-radius:8px;font-size:0.82rem;color:var(--tblr-secondary-color);">'
                      f'<p><b>⚠️ {t("srv.not_invoice", lang)}</b></p>'
                      f'<p>{t("srv.scope_disclaimer", lang)}</p></div>')
        return stmt + disclaimer

    def dashboard(self, user, lang):
        role = user["role"]
        btn = lambda href, key: f'<a href="/{href}?lang={lang}"><button>{t(key, lang)}</button></a>'  # noqa: E731
        items = []
        if role in ("admin", "manager"):
            items += [btn("costs", "srv.cost_tickets"), btn("teams", "srv.cost_teams"),
                      btn("epics", "srv.cost_epics"), btn("models", "srv.cost_models"),
                      btn("governance", "srv.governance"), btn("impact", "srv.impact"),
                      btn("portfolio", "srv.portfolio"), btn("baseline", "srv.baseline"),
                      btn("outcomes", "srv.outcome_health"), btn("weekly", "srv.weekly"),
                      btn("ranking", "srv.ranking"), btn("policies", "srv.policies"),
                      btn("alerts", "srv.alerts"), btn("sync", "srv.sync")]
        if role == "developer":
            items += [btn("me", "srv.my_cost")]
        if role == "client":
            items += [btn("projects", "srv.projects"), btn("statement", "srv.statement")]
        if role == "admin":
            items += [btn("users", "srv.users"), btn("config", "srv.config"),
                      btn("backups", "srv.backups"), btn("auditlog", "srv.audit")]
        return '<div class="grid">' + "".join(items) + "</div>"

    def render_view(self, view, user, lang):  # noqa: C901
        role = user["role"]
        deny = (f"<p>{t('srv.forbidden', lang)}</p>", 403)

        if view == "me":
            return (self.costs_view(user, lang, Dimension.USER,
                                    Scope(user=user["email"])), 200) \
                if role in ("developer", "admin", "manager") else deny
        if view == "costs":
            return (self.costs_view(user, lang, Dimension.TICKET), 200) if role in ("admin", "manager") else deny
        if view == "teams":
            return (self.costs_view(user, lang, Dimension.TEAM), 200) if role in ("admin", "manager") else deny
        if view == "epics":
            return (self.costs_view(user, lang, Dimension.EPIC), 200) if role in ("admin", "manager") else deny
        if view == "models":
            return (self.costs_view(user, lang, Dimension.MODEL), 200) if role in ("admin", "manager") else deny
        if view == "governance":
            return (self.cockpit(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "impact":
            return (self.impact_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "portfolio":
            return (self.portfolio_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "baseline":
            return (self.baseline_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "outcomes":
            return (self.outcomes_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "policies":
            return (self.policies_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "alerts":
            return (self.alerts_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "sync":
            return (self.sync_view(user, lang), 200) if role in ("admin", "manager") else deny
        if view == "auditlog":
            if role != "admin":
                return deny
            body, code = self.auditlog_view(user, lang)
            return body, code
        if view == "users":
            return (self.users_view(user, lang), 200) if role == "admin" else deny
        if view == "config":
            return (self.config_view(user, lang), 200) if role == "admin" else deny
        if view == "backups":
            return (self.backups_view(user, lang), 200) if role == "admin" else deny
        if view == "projects":
            return (self.projects_view(user, lang), 200) if role == "client" else deny
        if view == "statement":
            return (self.statement_view(user, lang), 200) if role in ("client", "admin", "manager") else deny
        if view == "weekly":
            weekly_settings = settings_snapshot(("identities", "teams", "budgets"))
            return (weekly.render(
                lang, identities_toml=weekly_settings["identities"],
                teams_toml=weekly_settings["teams"], budgets_toml=weekly_settings["budgets"]), 200) if role in ("admin", "manager") else deny
        if view == "ranking":
            if role not in ("admin", "manager"):
                return deny
            log_audit(user["email"], "view_ranking", setting("region_profile"))
            return (self.ranking_view(user, lang), 200)

        return "<p>404</p>", 404

    def _table(self, headers, rows, empty):
        """Tabla HTML pequeña para valores ya producidos por presenters."""
        cells = []
        for row in rows:
            row_cells = []
            for index, value in enumerate(row):
                is_row_header = index == 0 and getattr(self, "_row_header", False)
                tag = "th" if is_row_header else "td"
                scope = ' scope="row"' if is_row_header else ""
                row_cells.append(
                    f"<{tag}{scope}>{render_table_cell(value)[1]}</{tag}>"
                )
            cells.append("<tr>" + "".join(row_cells) + "</tr>")
        if not cells:
            cells = [f'<tr><td class="text-secondary" colspan="{max(1, len(headers))}">'
                     f'{html.escape(str(empty))}</td></tr>']
        return ("<table><thead><tr>" + "".join(
            f'<th scope="col">{html.escape(str(value))}</th>' for value in headers) +
                "</tr></thead><tbody>" + "".join(cells) + "</tbody></table>")

    def _card(self, title, body):
        return f'<div class="card"><h3>{html.escape(title)}</h3>{body}</div>'

    def impact_snapshot(self, user):
        days = self.param_int("days", 30, 90)
        ticket = self.param("ticket") or None
        try:
            thresholds = CohortThresholds(
                Decimal(self.param("heavy_cost", "10")),
                int(self.param("heavy_sessions", "5")))
        except (InvalidOperation, ValueError):
            return TicketImpactSnapshot(
                outcomes_degraded=True, degraded_reason="invalid_thresholds")
        query = views.query(days=days, dimension=Dimension.TICKET,
                            scope=Scope(ticket=ticket), observations=True)
        return governance(user).ticket_impacts(query, thresholds=thresholds)

    def impact_view(self, user, lang):
        audit_access(user, "impact.view", f"days={self.param_int('days', 30, 90)}")
        days = self.param_int("days", 30, 90)
        ticket = self.param("ticket")
        form = (f'<form method="get" action="/impact" class="card">'
                f'<label>{t("srv.window_days", lang)} '
                f'<input type="number" name="days" min="1" max="90" value="{days}"></label> '
                f'<label>{t("srv.ticket", lang)} '
                f'<input name="ticket" value="{html.escape(ticket, quote=True)}"></label> '
                f'<label>{t("srv.heavy_cost", lang)} '
                f'<input name="heavy_cost" value="{html.escape(self.param("heavy_cost", "10"), quote=True)}"></label> '
                f'<label>{t("srv.heavy_sessions", lang)} '
                f'<input name="heavy_sessions" value="{html.escape(self.param("heavy_sessions", "5"), quote=True)}"></label> '
                f'<button>{t("ui.impact_run", lang)}</button></form>')
        snapshot = self.impact_snapshot(user)
        if snapshot.degraded:
            reason = (t("ui.impact_invalid_thresholds", lang)
                      if snapshot.degraded_reason == "invalid_thresholds"
                      else views.unverifiable(snapshot.degraded_reason, lang))
            return (f'<h2>{t("srv.impact", lang)}</h2>'
                    f'<p>{t("srv.impact_intro", lang)}</p>{form}'
                    + self._card(t("srv.impact", lang),
                                 f'<p>{html.escape(reason)}</p>'))
        summary = self._table(
            (t("srv.cohort", lang), t("srv.items", lang),
             t("srv.outcome_sample", lang), t("srv.completion_rate", lang),
             t("srv.cycle_avg", lang), t("srv.cost_usd", lang),
             t("srv.sessions", lang), t("srv.guardrails", lang)),
            views.impact_summary_rows(snapshot, lang), t("srv.empty", lang))
        detail = self._table(
            (t("srv.ticket", lang), t("srv.cohort", lang),
             t("srv.cost_usd", lang), t("srv.sessions", lang),
             t("srv.active_days", lang), t("srv.status", lang),
             t("srv.cycle_time", lang), t("srv.reopenings", lang),
             t("srv.guardrails", lang)),
            views.impact_ticket_rows(snapshot, lang), t("srv.empty", lang))
        ticket_detail = ""
        if ticket:
            match = next((row for row in snapshot.rows if row.ticket == ticket), None)
            if match:
                def shown(value):
                    return html.escape(str(value))

                evidence = (
                    f'<dl><dt>{t("srv.provider", lang)}</dt><dd>{shown(match.provider or t("srv.no_outcome", lang))}</dd>'
                    f'<dt>{t("srv.models", lang)}</dt><dd>{shown(", ".join(match.models) or "—")}</dd>'
                    f'<dt>{t("srv.trace_evidence", lang)}</dt><dd><code>{shown(", ".join(match.traces) or "—")}</code></dd>'
                    f'<dt>{t("srv.guardrails", lang)}</dt><dd>{shown(", ".join(match.guardrails) or "—")}</dd>'
                    f'<dt>{t("srv.status", lang)}</dt><dd>{shown(match.current_stage.value if match.current_stage else t("srv.no_outcome", lang))}</dd>'
                    f'<dt>{t("srv.issue_type_filter", lang)}</dt><dd>{shown(match.issue_type or "—")}</dd>'
                    f'<dt>{t("srv.metric_lead_time", lang)}</dt><dd>{shown(views.duration_days(match.lead_time))}</dd>'
                    f'<dt>{t("srv.cycle_time", lang)}</dt><dd>{shown(views.duration_days(match.cycle_time))}</dd>'
                    f'<dt>{t("srv.metric_review_time", lang)}</dt><dd>{shown(views.duration_days(match.review_time))}</dd>'
                    f'<dt>{t("srv.reopenings", lang)}</dt><dd>{shown(match.reopenings if match.reopenings is not None else "—")}</dd>'
                    f'<dt>{t("srv.linked_defects", lang)}</dt><dd>{shown(match.linked_defects if match.linked_defects is not None else "—")}</dd></dl>')
                timeline = self._table(
                    (t("srv.timestamp", lang), t("srv.from_stage", lang),
                     t("srv.to_stage", lang), t("srv.source_state", lang)),
                    views.impact_timeline_rows(match), t("srv.empty", lang))
                ticket_detail = self._card(
                    t("srv.ticket_detail", lang).format(ticket=ticket),
                    evidence + f'<h4>{t("srv.timeline", lang)}</h4>' + timeline)
        return (f'<h2>{t("srv.impact", lang)}</h2>'
                f'<p>{t("srv.impact_intro", lang)}</p>{form}'
                + self._card(t("srv.cohort_comparison", lang), summary)
                + self._card(t("srv.impact_table", lang), detail)
                + ticket_detail)

    def portfolio_snapshot(self, user):
        dimension = self.portfolio_dimension()
        try:
            thresholds = CohortThresholds(
                Decimal(self.param("heavy_cost", "10")),
                int(self.param("heavy_sessions", "5")))
        except (InvalidOperation, ValueError):
            return PortfolioSnapshot(dimension=dimension,
                                     outcomes_degraded=True,
                                     degraded_reason="invalid_thresholds")
        return governance(user).portfolio(
            views.query(days=self.param_int("days", 30, 90),
                        dimension=Dimension.TICKET, observations=True),
            dimension=dimension, thresholds=thresholds)

    def portfolio_view(self, user, lang):
        audit_access(user, "portfolio.view", f"by={self.param('by', 'epic')}")
        dimension_name = self.param("by", "epic")
        snapshot = self.portfolio_snapshot(user)
        form = (f'<form method="get" action="/portfolio" class="card">'
                f'<label>{t("srv.portfolio_dimension", lang)} '
                f'<select name="by">' + "".join(
                    f'<option value="{name}"{" selected" if name == dimension_name else ""}>'
                    f'{t("srv.dimension_" + name, lang)}</option>'
                    for name in ("epic", "team", "project")) +
                f'</select></label> '
                f'<label>{t("srv.window_days", lang)} '
                f'<input name="days" value="{self.param("days", "30")}"></label> '
                f'<label>{t("srv.heavy_cost", lang)} '
                f'<input name="heavy_cost" value="{html.escape(self.param("heavy_cost", "10"), quote=True)}"></label> '
                f'<label>{t("srv.heavy_sessions", lang)} '
                f'<input name="heavy_sessions" value="{html.escape(self.param("heavy_sessions", "5"), quote=True)}"></label> '
                f'<button>{t("gov.apply", lang)}</button></form>')
        if snapshot.degraded:
            reason = (t("ui.impact_invalid_thresholds", lang)
                      if snapshot.degraded_reason == "invalid_thresholds"
                      else views.unverifiable(snapshot.degraded_reason, lang))
            return (f'<h2>{t("srv.portfolio", lang)}</h2>'
                    f'<p>{t("srv.portfolio_intro", lang)}</p>{form}'
                    + self._card(t("srv.portfolio", lang),
                                 f'<p>{html.escape(reason)}</p>'))
        rows = views.portfolio_rows(
            snapshot, lang, base_href="/portfolio",
            filters={"lang": lang,
                     "days": self.param("days", "30"),
                     "by": dimension_name,
                     "heavy_cost": self.param("heavy_cost", "10"),
                     "heavy_sessions": self.param("heavy_sessions", "5")})
        self._row_header = True
        table = self._table(
            (t("srv.portfolio_dimension", lang), t("srv.items", lang),
             t("srv.throughput", lang), t("srv.outcome_coverage", lang),
             t("srv.cycle_avg", lang), t("srv.cost_usd", lang),
             t("srv.sessions", lang), t("srv.reopenings", lang),
             t("srv.linked_defects", lang), t("srv.exposure_distribution", lang),
             t("srv.guardrails", lang)), rows, t("srv.empty", lang))
        selected_key = self.param("key")
        drilldown = ""
        if selected_key:
            group = (t("srv.unassigned", lang)
                     if selected_key == views.UNASSIGNED else selected_key)
            ticket_rows = views.portfolio_ticket_rows(
                snapshot, lang, selected_key=selected_key,
                impact_href="/impact",
                filters={"lang": lang, "run": 1, "days": self.param("days", "30"),
                         "by": dimension_name, "key": selected_key,
                         "heavy_cost": self.param("heavy_cost", "10"),
                         "heavy_sessions": self.param("heavy_sessions", "5")})
            ticket_table = self._table(
                (t("srv.ticket", lang), t("srv.cohort", lang),
                 t("srv.cost_usd", lang), t("srv.sessions", lang),
                 t("srv.status", lang), t("srv.cycle_time", lang),
                 t("srv.guardrails", lang)), ticket_rows, t("srv.empty", lang))
            drilldown = self._card(
                t("srv.portfolio_drilldown", lang).format(group=group),
                ticket_table)
        self._row_header = False
        return (f'<h2>{t("srv.portfolio", lang)}</h2>'
                f'<p>{t("srv.portfolio_intro", lang)}</p>{form}'
                + self._card(t("srv.portfolio_table", lang), table) + drilldown)

    def baseline_snapshot(self, user):
        try:
            config = BaselineConfig(
                kind=BaselineKind(self.param("kind", "temporal")),
                metric=BaselineMetric(self.param("metric", "cycle_time")),
                min_sample_size=int(self.param("min_sample", "3")),
                hourly_cost=(Decimal(self.param("hourly_cost"))
                             if self.param("hourly_cost") else None))
        except (InvalidOperation, ValueError):
            return BaselineImpactSnapshot(
                outcomes_degraded=True, degraded_reason="invalid_configuration")
        current = views.query(days=self.param_int("days", 30, 90),
                              dimension=Dimension.TICKET, observations=True)
        baseline = None
        if config.kind is BaselineKind.TEMPORAL:
            baseline = views.query(
                days=self.param_int("baseline_days", 30, 90),
                dimension=Dimension.TICKET, observations=True, now=current.start)
        return governance(user).baseline_impact(
            current, baseline_query=baseline, config=config,
            team=self.param("team") or None,
            issue_type=self.param("issue_type") or None)

    def baseline_view(self, user, lang):
        audit_access(user, "baseline.view", "comparison=1")
        kind = self.param("kind", "temporal")
        metric = self.param("metric", "cycle_time")
        form = (f'<form method="get" action="/baseline" class="card">'
                f'<input type="hidden" name="run" value="1">'
                f'<label>{t("srv.baseline_kind", lang)} <select name="kind">'
                f'<option value="temporal"{" selected" if kind == "temporal" else ""}>{t("srv.baseline_temporal", lang)}</option>'
                f'<option value="cohort"{" selected" if kind == "cohort" else ""}>{t("srv.baseline_cohort", lang)}</option></select></label> '
                f'<label>{t("srv.current_days", lang)} <input name="days" value="{self.param("days", "30")}"></label> '
                f'<label>{t("srv.baseline_days", lang)} <input name="baseline_days" value="{self.param("baseline_days", "30")}"></label> '
                f'<label>{t("srv.team_filter", lang)} <input name="team" value="{html.escape(self.param("team"), quote=True)}"></label> '
                f'<label>{t("srv.issue_type_filter", lang)} <input name="issue_type" value="{html.escape(self.param("issue_type"), quote=True)}"></label> '
                f'<label>{t("srv.min_sample", lang)} <input name="min_sample" value="{html.escape(self.param("min_sample", "3"), quote=True)}"></label> '
                f'<label>{t("srv.hourly_cost", lang)} <input name="hourly_cost" value="{html.escape(self.param("hourly_cost"), quote=True)}"></label> '
                f'<label>{t("srv.baseline_metric", lang)} <select name="metric">'
                + "".join(f'<option value="{name}"{" selected" if metric == name else ""}>{t("srv.metric_" + name, lang)}</option>'
                          for name in ("cycle_time", "lead_time", "review_time")) +
                f'</select></label> <button>{t("srv.run_baseline", lang)}</button></form>')
        result = f'<h2>{t("srv.baseline", lang)}</h2><p>{t("srv.baseline_intro", lang)}</p>{form}'
        if self.param("run") != "1":
            return result
        snapshot = self.baseline_snapshot(user)
        if snapshot.degraded:
            reason = (t("ui.health_invalid_config", lang).format(
                          error=t("ui.impact_invalid_thresholds", lang))
                      if snapshot.degraded_reason == "invalid_configuration"
                      else views.unverifiable(snapshot.degraded_reason, lang))
            return result + self._card(t("srv.baseline", lang),
                                       f'<p>{html.escape(reason)}</p>')
        distribution = self._table(
            (t("srv.current_sample", lang), t("srv.sample_size", lang),
             t("srv.sample_total", lang), t("srv.mean", lang),
             t("srv.median", lang), t("srv.dispersion", lang),
             t("srv.range", lang)),
            views.baseline_distribution_rows(snapshot, lang), t("srv.empty", lang))
        formula = self._table(
            (t("srv.formula", lang), t("srv.total", lang),
             t("srv.formula_detail", lang)),
            views.baseline_formula_rows(snapshot, lang), t("srv.empty", lang))
        warnings = views.baseline_warning_labels(snapshot, lang)
        warnings_html = "<ul>" + "".join(
            f"<li>{html.escape(label)}</li>" for label in warnings) + "</ul>"
        filters = {
            "days": self.param("days", "30"),
            "baseline_days": self.param("baseline_days", "30"),
            "kind": kind, "metric": metric,
            "team": self.param("team"), "issue_type": self.param("issue_type"),
            "min_sample": self.param("min_sample", "3"),
            "hourly_cost": self.param("hourly_cost"),
        }
        tickets = self._table(
            (t("srv.current_sample", lang), t("srv.ticket", lang),
             t("srv.dimension_team", lang), t("srv.issue_type_filter", lang),
             t("srv.baseline_metric", lang), t("srv.cost_usd", lang),
             t("srv.estimate_coverage", lang)),
            views.baseline_ticket_rows(snapshot, lang, impact_href="/impact",
                                       filters=filters), t("srv.empty", lang))
        return (result + kpi_grid(views.baseline_kpis(snapshot, lang))
                + self._card(t("srv.distributions", lang), distribution)
                + self._card(t("srv.formula", lang), formula)
                + self._card(t("srv.baseline_warnings", lang), warnings_html)
                + self._card(t("srv.baseline_tickets", lang), tickets))

    def outcomes_view(self, user, lang):
        days = self.param_int("days", 30, 90)
        run = self.param("run") == "1"
        audit_access(user, "outcome_health.view", f"days={days};run={int(run)}")
        form = (f'<form method="get" action="/outcomes" class="card">'
                f'<input type="hidden" name="lang" value="{html.escape(lang)}">'
                f'<input type="hidden" name="run" value="1">'
                f'<label>{t("srv.window_days", lang)} '
                f'<input type="number" name="days" min="1" max="90" value="{days}"></label> '
                f'<button>{t("srv.run_preview", lang)}</button></form>'
                f'<p>{t("srv.preview_readonly", lang)}</p>')
        cfg, sources, config_error = configured_outcome_sources()
        if config_error is not None:
            return (f'<h2>{t("srv.outcome_health", lang)}</h2>'
                    f'<p>{t("srv.outcome_health_intro", lang)}</p>{form}'
                    + self._card(t("srv.outcome_health", lang),
                                 f'<p>{html.escape(t("ui.health_invalid_config", lang).format(error=config_error))}</p>'))

        mappings = {
            "jira": tuple(cfg.jira_status) or tuple(DEFAULT_JIRA_STATUS_MAP.items()),
            "trello": tuple(cfg.trello_lists) or tuple(DEFAULT_TRELLO_LIST_MAP.items()),
        }
        labels = {"jira": "Jira", "trello": "Trello"}
        now = datetime.now(timezone.utc)
        query = OutcomeQuery(start=now - timedelta(days=days), end=now)
        cards = []
        for provider in ("jira", "trello"):
            mapping = mappings[provider]
            source = sources.get(provider)
            details = [
                f'<p>{html.escape(t("srv.mapping_count", lang).format(count=len(mapping)))}</p>',
                '<ul>' + "".join(
                    f'<li><code>{html.escape(str(name))}</code> → '
                    f'<code>{html.escape(stage.value)}</code></li>'
                    for name, stage in mapping) + '</ul>',
            ]
            if source is None:
                details.insert(0, f'<p>{html.escape(t("srv.not_configured", lang))}</p>')
            elif getattr(source, "configuration_error", False):
                details.insert(
                    0, f'<p>{html.escape(t("ui.health_invalid_config", lang).format(error=source.error))}</p>')
            elif not run:
                details.insert(0, f'<p>{html.escape(t("srv.configured", lang))}</p>')
            else:
                health = inspect_outcome_source(provider, source, query)
                if health.degraded:
                    details.insert(0, f'<p>{html.escape(t("ui.health_unavailable", lang).format(error=health.error or ""))}</p>')
                else:
                    item_ratio = (f"{health.coverage.item_ratio:.0%}"
                                  if health.coverage.item_ratio is not None else "N/A")
                    transition_ratio = (f"{health.coverage.transition_ratio:.0%}"
                                        if health.coverage.transition_ratio is not None else "N/A")
                    fields = ", ".join(
                        f"{field} {count}/{health.field_coverage.total_items} "
                        f"({(health.field_coverage.ratio(field) or 0):.0%})"
                        for field, count in health.field_coverage.populated)
                    details.insert(0, f'<p>{html.escape(t("ui.health_items", lang).format(total=health.total_items or 0, completed=health.completed_items or 0))}</p>')
                    details.insert(1, f'<p>{html.escape(t("ui.health_mapping", lang).format(items=item_ratio, transitions=transition_ratio))}</p>')
                    details.insert(2, f'<p>{html.escape(t("ui.health_freshness", lang).format(timestamp=health.freshness.isoformat() if health.freshness else t("ui.no_data", lang)))}</p>')
                    details.insert(3, f'<p>{html.escape(t("ui.health_fields", lang).format(fields=fields or t("ui.no_data", lang)))}</p>')
            cards.append(self._card(labels[provider], "".join(details)))
        return (f'<h2>{t("srv.outcome_health", lang)}</h2>'
                f'<p>{t("srv.outcome_health_intro", lang)}</p>{form}'
                + "".join(cards))

    # ---------- POST ----------
    def do_POST(self):  # noqa: C901
        url = urllib.parse.urlsplit(self.path)
        lang = self._lang(None)
        try:
            form = self._form()
        except OversizedForm:
            return self._send(413, "request too large", "text/plain")
        except (MalformedForm, UnicodeError, ValueError):
            return self._send(400, "invalid request body", "text/plain")
        if any(len(values) != 1 for values in form.values()):
            return self._send(400, "ambiguous form field", "text/plain")

        if url.path == "/login":
            email = form.get("email", [""])[0].strip().lower()
            pw = form.get("password", [""])[0]
            login_key = (self.client_address[0], email)
            retry_after = LOGIN_LIMITER.retry_after(login_key)
            if retry_after:
                return self._send(
                    429, self._page(
                        lang, t("srv.welcome", lang),
                        f'<p>{t("srv.login_rate_limited", lang)}</p>'),
                    headers=(("Retry-After", str(retry_after)),))
            with db() as c:
                row = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            time.sleep(operational_integer("login_delay_ms") / 1000)
            if not row or not check_pw(pw, row["pass"]):
                retry_after = LOGIN_LIMITER.record(login_key)
                if retry_after:
                    return self._send(
                        429, self._page(
                            lang, t("srv.welcome", lang),
                            f'<p>{t("srv.login_rate_limited", lang)}</p>'),
                        headers=(("Retry-After", str(retry_after)),))
                log_audit(email, "login_failed")
                return self._redirect("/login?err=1")
            tok, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            with db() as c:
                # La creación debe comprobar la misma credencial que se verificó.
                # Un UPDATE concurrente puede haber revocado todas las sesiones
                # mientras se comprobaba la contraseña fuera de la transacción.
                inserted = c.execute(
                    "INSERT INTO sessions(token,user_id,csrf,expires) "
                    "SELECT ?,id,?,? FROM users WHERE id=? AND pass=?",
                    (tok, csrf, time.time() + session_ttl(), row["id"], row["pass"]),
                ).rowcount
            if not inserted:
                LOGIN_LIMITER.record(login_key)
                log_audit(email, "login_failed")
                return self._redirect("/login?err=1")
            LOGIN_LIMITER.reset(login_key)
            log_audit(email, "login_ok")
            secure = "; Secure" if COOKIE_SECURE else ""
            return self._redirect(
                "/", [f"session={tok}; HttpOnly; SameSite=Lax; Path=/{secure}"])

        user = current_user(self)
        if not user:
            return self._redirect("/login")
        if not tokens_match(form.get("csrf", [""])[0], user["csrf"]):
            return self._send(403, "CSRF", "text/plain")

        if url.path == "/logout":
            cookie = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            session = cookie.get("session")
            if session:
                with db() as c:
                    c.execute("DELETE FROM sessions WHERE token=?",
                              (session.value,))
            return self._redirect("/login", ["session=; Max-Age=0; Path=/"])

        if url.path == "/credentials" and user["role"] in POST_ROUTE_ROLES[url.path]:
            kind = form.get("kind", [""])[0]
            if kind == "agent":
                token = setting("agent_token")
                variable = "GOVAI_AGENT_TOKEN"
            elif kind == "bi":
                with db() as c:
                    row = c.execute("SELECT api_token FROM users WHERE email=? AND role='client'",
                                    (form.get("email", [""])[0],)).fetchone()
                token = row["api_token"] if row else None
                variable = "GOVAI_BI_TOKEN"
            else:
                return self._send(400, "invalid credential kind", "text/plain")
            if not token:
                return self._send(404, "credential not found", "text/plain")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                return self._send(409, "invalid credential format", "text/plain")
            log_audit(user["email"], "credential_download", f"kind={kind}")
            return self._send(200, f"{variable}={token}\n", "application/octet-stream",
                              headers=(("Content-Disposition", f'attachment; filename="govai-{kind}.env"'),))

        if url.path == "/api/agent-devices" and user["role"] in POST_ROUTE_ROLES[url.path]:
            action = form.get("action", ["create"])[0]
            if action == "revoke":
                device_id = form.get("device_id", [""])[0]
                with db() as conn:
                    owned = conn.execute(
                        "SELECT user_id FROM agent_devices WHERE id=?", (device_id,)
                    ).fetchone()
                if not owned or (user["role"] != "admin"
                                 and owned["user_id"] != user["id"]):
                    return self._send_json(404, {"error": "device_not_found"})
                if not revoke_agent_device(device_id, actor=user["email"]):
                    return self._send_json(404, {"error": "device_not_found"})
                return self._send_json(200, {"revoked": True, "device_id": device_id})
            if action not in {"create", "rotate"}:
                return self._send_json(400, {"error": "unsupported_action"})
            old_id = form.get("device_id", [""])[0] if action == "rotate" else ""
            if action == "rotate" and not old_id:
                return self._send_json(400, {"error": "device_id_required"})
            old = None
            if old_id:
                with db() as conn:
                    old = conn.execute(
                        "SELECT user_id,revoked_at FROM agent_devices WHERE id=?",
                        (old_id,),
                    ).fetchone()
                if not old or (user["role"] != "admin"
                               and old["user_id"] != user["id"]):
                    return self._send_json(404, {"error": "device_not_found"})
            owner_text = form.get(
                "user_id",
                [str(old["user_id"] if old else user["id"])],
            )[0]
            try:
                owner_id = int(owner_text)
            except (TypeError, ValueError):
                return self._send_json(400, {"error": "invalid_user_id"})
            if user["role"] != "admin" and owner_id != user["id"]:
                return self._send_json(403, {"error": "user_isolation"})
            if action == "rotate" and old["user_id"] != owner_id:
                return self._send_json(403, {"error": "user_isolation"})
            try:
                expires_days = form.get("expires_days", [""])[0].strip()
                expires_at = None
                if expires_days:
                    days = int(expires_days)
                    if not 1 <= days <= DEVICE_TOKEN_MAX_AGE_DAYS:
                        raise ValueError
                    expires_at = (_utc_now() + timedelta(days=days)).isoformat()
                if action == "rotate":
                    device, token = rotate_agent_device(
                        old_id, form.get("device_name", [""])[0],
                        owner_id=owner_id,
                        scopes=form.get("scopes", ["otlp:write,config:read"])[0],
                        expires_at=expires_at, actor=user["email"],
                    )
                else:
                    device, token = create_agent_device(
                        owner_id, form.get("device_name", [""])[0],
                        scopes=form.get("scopes", ["otlp:write,config:read"])[0],
                        expires_at=expires_at, actor=user["email"],
                    )
            except (ValueError, sqlite3.Error) as exc:
                return self._send_json(400, {"error": str(exc)[:120]})
            # The secret appears in this response only.  It is not in the
            # device list, audit detail, or SQLite row.
            return self._send_json(201, {"device": device, "token": token})

        if url.path == "/users" and user["role"] in POST_ROUTE_ROLES["/users"]:
            email = form.get("email", [""])[0].strip().lower()
            password = form.get("password", [""])[0]
            role = form.get("role", ["developer"])[0]
            if not email or not password or role not in ROLES:
                lang = self._lang(user)
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    f'<p>{t("srv.invalid_user", lang)}</p>', user))
            projects = form.get("projects", [""])[0]
            rotate_api_token = "rotate_api_token" in form
            with db() as c:
                # La cuenta de administradores que se comprueba debe ser la
                # misma instantánea que recibe el UPDATE. SQLite reserva aquí
                # el lock de escritura; las peticiones ajenas siguen siendo
                # atendidas por otros hilos y solo otra escritura espera.
                c.execute("BEGIN IMMEDIATE")
                existing = c.execute(
                    "SELECT id,api_token,role FROM users WHERE email=?", (email,)).fetchone()
                if existing and existing["role"] == "admin" and role != "admin":
                    admins = c.execute(
                        "SELECT count(*) AS n FROM users WHERE role='admin'").fetchone()["n"]
                    if admins <= 1:
                        lang = self._lang(user)
                        return self._send(400, self._page(
                            lang, t("srv.welcome", lang),
                            f'<p>{t("srv.last_admin", lang)}</p>', user))
                preserved_token = (existing["api_token"] if existing else None)
                api_token = ((None if rotate_api_token else preserved_token)
                             or secrets.token_urlsafe(24)) if role == "client" else None
                if existing:
                    c.execute("UPDATE users SET pass=?,role=?,projects=?,api_token=? "
                              "WHERE id=?", (hash_pw(password), role, projects,
                                             api_token, existing["id"]))
                    # Cambiar credenciales/rol invalida todas las sesiones previas.
                    c.execute("DELETE FROM sessions WHERE user_id=?", (existing["id"],))
                    action = "user_update"
                else:
                    c.execute("INSERT INTO users(email,pass,role,projects,api_token) "
                              "VALUES(?,?,?,?,?)",
                              (email, hash_pw(password), role, projects, api_token))
                    action = "user_create"
            log_audit(user["email"], action, f"{email}:{role}")
            if email == user["email"]:
                return self._redirect("/login")
            return self._redirect("/users")

        if url.path == "/config" and user["role"] in POST_ROUTE_ROLES["/config"]:
            current = settings_snapshot(("region_profile", "identities", "teams",
                                         "budgets", "policy", "providers",
                                         "outcomes", "brand_name", "brand_color",
                                         "agent_token"))
            prof = form.get("region_profile", [current["region_profile"]])[0]
            lang = self._lang(user)
            if prof not in PROFILES:
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    f'<p>{t("srv.invalid_region_profile", lang)}</p>', user))
            if "brand_color" in form and not _SAFE_COLOR.fullmatch(
                    form["brand_color"][0].strip()):
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    f'<p>{t("srv.invalid_config_section", lang).format(section="brand_color")}</p>',
                    user))
            pending_settings = {}
            for key, (env_name, *_rest) in OPERATIONAL_SETTINGS.items():
                if key not in form:
                    continue
                try:
                    if env_name in os.environ:
                        raise ValueError("deployment override")
                    pending_settings[key] = str(operational_number(key, form[key][0]))
                except ValueError:
                    return self._send(400, self._page(
                        lang, t("srv.welcome", lang),
                        alert_callout(t("srv.invalid_config_section", lang).format(
                            section=key)), user))
            pending_settings["region_profile"] = prof
            pending_settings["ranking_ack"] = "1" if "ranking_ack" in form else "0"
            for section in ("identities", "teams", "providers"):
                if section in form:
                    try:
                        governance_config.validate_bundle_section(section, form[section][0])
                    except ValueError:
                        return self._send(400, self._page(
                            lang, t("srv.welcome", lang),
                            f'<p>{t("srv.invalid_config_section", lang).format(section=section)}</p>',
                            user))
            if "budgets" in form or "policy" in form:
                test_b = form.get("budgets", [current["budgets"]])[0]
                test_p = form.get("policy", [current["policy"]])[0]
                try:
                    governance_config.validate_bundle_section("budgets", test_b, policy=test_p)
                except ValueError as exc:
                    return self._send(400, self._page(
                        lang, t("srv.welcome", lang),
                        alert_callout(f"{t('gov.config_errors', lang)}: {exc}"),
                        user))
            if "outcomes" in form:
                try:
                    governance_config.validate_bundle_section("outcomes", form["outcomes"][0])
                except ValueError as exc:
                    return self._send(400, self._page(
                        lang, t("srv.welcome", lang),
                        alert_callout(f"{t('srv.invalid_outcome_config', lang)}: {exc}"),
                        user))
            for k in ("identities", "teams", "budgets", "policy", "providers",
                      "outcomes", "brand_name", "brand_color"):
                if k in form:
                    pending_settings[k] = form[k][0]
            rotated = "rotate_agent_token" in form
            if rotated:
                pending_settings["agent_token"] = secrets.token_urlsafe(24)
            try:
                with db() as conn:
                    for key, value in pending_settings.items():
                        setting(key, value, conn=conn)
                    log_audit(user["email"], "config_update",
                              f"profile={prof};agent_token_rotated={int(rotated)}",
                              conn=conn)
            except sqlite3.Error:
                return self._send(503, self._page(
                    lang, t("srv.welcome", lang),
                    f"<p>{t('srv.config_storage_error', lang)}</p>", user))
            return self._redirect("/config")

        if url.path == "/policies" and user["role"] in POST_ROUTE_ROLES["/policies"]:
            current = settings_snapshot(("budgets", "policy"))
            test_b = form.get("budgets", [current["budgets"]])[0]
            test_p = form.get("policy", [current["policy"]])[0]
            res = governance_config.parse(test_b, test_p)
            if res.errors:
                lang = self._lang(user)
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    alert_callout(f"{t('gov.config_errors', lang)}: {'; '.join(res.errors)}"),
                    user))
            rules_cnt = len(getattr(res, "rules", ())) if hasattr(res, "rules") else (len(getattr(res, "budgets", ())) + len(getattr(res, "policies", ())))
            try:
                with db() as conn:
                    setting("budgets", test_b, conn=conn)
                    setting("policy", test_p, conn=conn)
                    log_audit(user["email"], "policy_update",
                              f"rules={rules_cnt}", conn=conn)
            except sqlite3.Error:
                return self._send(503, self._page(
                    lang, t("srv.welcome", lang),
                    f"<p>{t('srv.config_storage_error', lang)}</p>", user))
            return self._redirect("/policies")

        if url.path == "/sync" and user["role"] in POST_ROUTE_ROLES["/sync"]:
            lang = self._lang(user)
            mode_values = form.get("mode", ["dry"])
            if len(mode_values) != 1 or mode_values[0] not in {"dry", "real", "force"}:
                return self._send(400, "unsupported action", "text/plain")
            mode = mode_values[0]
            real = mode in ("real", "force")
            force = mode == "force"
            if real and form.get("confirm", [""])[0] != "SYNC":
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    f'<p>{t("srv.sync_confirmation_invalid", lang)}</p>', user))
            # Rechazar el formulario o configuración inválida/vacía antes de
            # consultar Langfuse evita que una acción sin efecto dependa de una fuente externa.
            sync_settings = settings_snapshot(
                ("budgets", "policy", "identities", "teams", "outcomes", "providers"))
            try:
                provider_config = dispatcher.parse_providers(sync_settings["providers"])
                dispatcher.validate_known_providers(provider_config)
                provider_timeout = operational_number("provider_timeout_seconds")
                writeback_http_timeout = operational_number("writeback_timeout_seconds")
                writeback_page_size = operational_integer("writeback_page_size")
                writeback_max_pages = operational_integer("writeback_max_pages")
            except ValueError as exc:
                return self._send(400, self._page(
                    lang, t("srv.welcome", lang),
                    alert_callout(t("ui.integration_invalid_config", lang).format(error=str(exc))),
                    user))
            if not provider_config:
                empty_msg = t("providers.empty", lang)
                action = "ticket_sync_force" if force else ("ticket_sync_real" if real else "ticket_sync_dry")
                audit_access(user, action,
                             f"confirmed={int(real)},force={int(force)},providers=0,exit=0")
                return self._send(200, self._page(
                    lang, t("srv.welcome", lang),
                    f"<pre>{html.escape(empty_msg)}</pre>", user))

            try:
                service = governance(user, settings=sync_settings)
                snapshot = service.snapshot(views.query(days=30))
            except InvalidConfiguration as exc:
                return self._invalid_configuration(user, lang, exc)
            if snapshot.degraded or service.configuration.errors:
                return self._send(503, self._page(
                    lang, t("srv.welcome", lang),
                    alert_callout(views.unverifiable(snapshot.degraded_reason or "; ".join(service.configuration.errors), lang)),
                    user))
            sync_rc, sync_output = dispatcher.run(
                dry_run=not real, providers=provider_config, emit=None, force=force,
                service=service, timeout=provider_timeout, http_timeout=writeback_http_timeout,
                page_size=writeback_page_size, max_pages=writeback_max_pages)
            action = "ticket_sync_force" if force else ("ticket_sync_real" if real else "ticket_sync_dry")
            audit_access(user, action,
                         f"confirmed={int(real)},force={int(force)},providers={len(provider_config)},"
                         f"exit={sync_rc}")
            if sync_rc:
                # A provider failure must be visible to callers and operators;
                # HTTP 200 would make a failed write-back look successful.
                return self._send(502, self._page(
                    lang, t("srv.welcome", lang),
                    f"<pre>{html.escape(sync_output)}</pre>", user))
            return self._send(200, self._page(
                lang, t("srv.welcome", lang),
                f"<pre>{html.escape(sync_output)}</pre>", user))

        if url.path == "/alerts" and user["role"] in POST_ROUTE_ROLES["/alerts"]:
            mode = form.get("mode", ["test"])[0]
            lang = self._lang(user)
            if mode == "test":
                webhook = os.environ.get("GOVAI_WEBHOOK_URL", "").strip()
                audit_access(user, "alert_test_attempt", "channel=webhook;test=1")
                if not webhook:
                    audit_access(user, "alert_test_failed",
                                 "channel=webhook;test=1;reason=not_configured")
                    return self._send(503, self._page(
                        lang, t("srv.welcome", lang),
                        f'<div class="card"><h3>{t("srv.test_alert_unconfigured", lang)}</h3></div>',
                        user))
                notification = Notification(
                    code="TEST", severity=Severity.INFO, state="test",
                    rule_id="test", scope=Scope(), period="test",
                    detail="test notification")
                try:
                    pilot.WebhookNotificationSink(
                        webhook, timeout=operational_number("webhook_timeout_seconds")
                    ).send(notification)
                except Exception:
                    audit_access(user, "alert_test_failed",
                                 "channel=webhook;test=1;reason=delivery")
                    return self._send(502, self._page(
                        lang, t("srv.welcome", lang),
                        f'<div class="card"><h3>{t("srv.test_alert_failed", lang)}</h3></div>',
                        user))
                audit_access(user, "alert_test_success",
                             "channel=webhook;test=1;delivered=1")
                return self._send(200, self._page(
                    lang, t("srv.welcome", lang),
                    f'<div class="card"><h3 style="color:#4ade80;">✅ {t("srv.test_alert_sent", lang)}</h3><p><a href="/alerts?lang={lang}"><button type="button">{t("srv.back", lang)}</button></a></p></div>',
                    user))

        if url.path == "/backups" and user["role"] in POST_ROUTE_ROLES["/backups"]:
            action = form.get("action", ["create"])[0]
            lang = self._lang(user)
            if action == "create":
                tag = timestamp_tag()
                backup_once(tag)
                audit_access(user, "backup_create", f"tag={tag}")
                return self._redirect("/backups")
            if action == "validate":
                target = form.get("target", [""])[0]
                target_label = pathlib.Path(target).name or "(vacío)"
                try:
                    candidate = _validation_target(target)
                    valid, detail = validate_database(candidate)
                except ValueError as exc:
                    valid, detail = False, str(exc)
                audit_access(user, "backup_validate",
                             f"target={target_label};valid={int(valid)}")
                msg = t("srv.backup_validation", lang).format(
                    target=html.escape(target_label),
                    status="OK" if valid else "FAIL",
                    detail=html.escape(detail),
                )
                return self._send(200, self._page(
                    lang, t("srv.welcome", lang),
                    f'<div class="card"><h3>{msg}</h3><p><a href="/backups?lang={lang}"><button type="button">{t("srv.back", lang)}</button></a></p></div>',
                    user))

        # Cierre fail-closed de la cadena. Sin esta rama, un POST que no encajaba en
        # ninguna condición —un `client` contra /users, o un admin con una acción
        # desconocida— salía de `do_POST` sin escribir respuesta y dejaba la conexión
        # colgada hasta el timeout del cliente. Los tres códigos son distintos a
        # propósito: 404 si la ruta no existe, 403 si el rol no la puede tocar, y 400
        # si el rol sí la puede tocar pero la acción enviada no existe. Un admin no
        # debe leer "forbidden" cuando lo que ha mandado es un formulario mal formado.
        allowed = POST_ROUTE_ROLES.get(url.path)
        if allowed is None:
            return self._send(404, "not found", "text/plain")
        if user["role"] not in allowed:
            return self._send(403, "forbidden", "text/plain")
        return self._send(400, "unsupported action", "text/plain")


def validate_environment() -> None:
    if os.environ.get("GOVAI_CADDY_IMAGE") or os.environ.get("GOVAI_CADDY_PULL_POLICY"):
        raise RuntimeError(
            "Legacy Caddy proxy configuration variables are forbidden: "
            "GOVAI_CADDY_IMAGE/GOVAI_CADDY_PULL_POLICY. Compose uses a fixed Nginx digest."
        )
    proxy_img = os.environ.get("GOVAI_PROXY_IMAGE", "").strip().lower()
    if "caddy" in proxy_img:
        raise RuntimeError(
            "Caddy proxy images are rejected. Compose uses a fixed official Nginx digest."
        )
    if os.environ.get("GOVAI_PROXY_IMAGE") or os.environ.get("GOVAI_PROXY_PULL_POLICY"):
        raise RuntimeError(
            "Proxy image overrides are forbidden. Compose uses a fixed official Nginx digest."
        )


def main(argv: list[str] | None = None) -> int:
    global LOGIN_LIMITER, SQLITE_BUSY_TIMEOUT, SQLITE_MAINTENANCE_TIMEOUT
    argv = sys.argv[1:] if argv is None else argv
    validate_environment()
    if "--reset-admin-password" in argv:
        index = argv.index("--reset-admin-password")
        if index + 1 >= len(argv):
            print("[server] --reset-admin-password requires an email",
                  file=sys.stderr, flush=True)
            return 2
        email = argv[index + 1].strip().lower()
        confirm = argv[argv.index("--confirm") + 1] if "--confirm" in argv and \
            argv.index("--confirm") + 1 < len(argv) else None
        try:
            safety = reset_admin_password(email, confirm)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            print(f"[server] admin reset failed: {exc}", file=sys.stderr, flush=True)
            return 2 if confirm != RESET_ADMIN_CONFIRMATION else 1
        print(f"[server] admin password reset: {email} (backup: {safety})", flush=True)
        return 0
    if "--validate-db" in argv:
        index = argv.index("--validate-db")
        if index + 1 >= len(argv):
            print("[server] --validate-db requires a path", file=sys.stderr, flush=True)
            return 2
        candidate = argv[index + 1]
        valid, detail = validate_database(candidate)
        print(f"[server] validate: {'OK' if valid else 'FAIL'} {candidate} ({detail})",
              flush=True)
        return 0 if valid else 1
    if "--restore-db" in argv:
        index = argv.index("--restore-db")
        if index + 1 >= len(argv):
            print("[server] --restore-db requires a source path", file=sys.stderr, flush=True)
            return 2
        source = argv[index + 1]
        confirm = argv[argv.index("--confirm") + 1] if "--confirm" in argv and \
            argv.index("--confirm") + 1 < len(argv) else None
        try:
            restore_database(source, confirm)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            print(f"[server] restore failed: {exc}", file=sys.stderr, flush=True)
            return 2 if confirm != RESTORE_CONFIRMATION else 1
        return 0
    init_db()
    if "--backup-now" in argv:
        backup_once(timestamp_tag())
        return 0
    try:
        startup_settings = {key: operational_number(key) for key in OPERATIONAL_SETTINGS}
    except ValueError as exc:
        print(f"invalid operational setting: {exc}", file=sys.stderr)
        return 2
    file_lock.configure_timeout(startup_settings["lock_timeout_seconds"])
    SQLITE_BUSY_TIMEOUT = startup_settings["sqlite_busy_timeout_seconds"]
    SQLITE_MAINTENANCE_TIMEOUT = startup_settings["sqlite_maintenance_timeout_seconds"]
    LOGIN_LIMITER = SlidingWindowRateLimiter(
        operational_integer("login_failure_limit"), operational_number("login_failure_window"))
    backend.configure_transport({name: operational_number(key)
                                 for key, name in LANGFUSE_SERVER_SETTINGS.items()})
    backup_loop()
    print(f"govai-server en http://{HOST}:{PORT} (db: {DB_PATH})", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
