"""Publicación y lectura coherentes del par de configuración local."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
from contextlib import ExitStack, contextmanager

from governance_ai.core.file_lock import InterProcessLock, LockTimeout
from governance_ai.core.i18n import t_default
from governance_ai.core.platform import atomic_write_json, ensure_private_directory


LOCK_NAME = ".governance-config.lock"
JOURNAL_NAME = ".governance-config-journal.json"
_NAMES = frozenset({
    "identities", "teams", "budgets", "policy", "providers", "outcomes", "env",
})


class BundleRecoveryError(RuntimeError):
    """La recuperación duradera no pudo dejar un bundle verificable."""



def lock_path(destination: pathlib.Path) -> pathlib.Path:
    return destination / LOCK_NAME


def journal_path(destination: pathlib.Path) -> pathlib.Path:
    return destination / JOURNAL_NAME


def _safe_name(value: object) -> str:
    if not isinstance(value, str) or value not in _NAMES:
        raise BundleRecoveryError(t_default("cfg.journal_invalid"))
    return value


def _safe_backup(destination: pathlib.Path, value: object) -> pathlib.Path | None:
    if value is None:
        return None
    if (not isinstance(value, str) or not value
            or value.startswith(("/", "\\"))
            or pathlib.PureWindowsPath(value).drive
            or pathlib.PureWindowsPath(value).is_absolute()
            or ".." in pathlib.PurePosixPath(value).parts
            or ".." in pathlib.PureWindowsPath(value).parts):
        raise BundleRecoveryError(t_default("cfg.journal_invalid"))
    candidate = (destination / pathlib.PurePosixPath(value)).resolve()
    try:
        candidate.relative_to(destination.resolve())
    except ValueError as exc:
        raise BundleRecoveryError(t_default("cfg.journal_invalid")) from exc
    return candidate


def _read_journal(destination: pathlib.Path) -> dict:
    try:
        raw = journal_path(destination).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BundleRecoveryError(t_default("cfg.journal_read")) from exc
    if not isinstance(data, dict):
        raise BundleRecoveryError(t_default("cfg.journal_invalid"))
    try:
        previous = [_safe_name(item) for item in data["previous"]]
        created = [_safe_name(item) for item in data["created"]]
        backup = _safe_backup(destination, data.get("backup"))
    except (KeyError, TypeError) as exc:
        raise BundleRecoveryError(t_default("cfg.journal_invalid")) from exc
    if set(previous) & set(created):
        raise BundleRecoveryError(t_default("cfg.journal_invalid"))
    return {"previous": previous, "created": created, "backup": backup}


def _fsync_directory(destination: pathlib.Path) -> None:
    try:
        descriptor = os.open(destination, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _write_journal(destination: pathlib.Path, data: dict) -> None:
    path = journal_path(destination)
    payload = {
        "previous": list(data["previous"]),
        "created": list(data["created"]),
        "backup": (str(data["backup"].relative_to(destination)).replace(os.sep, "/")
                   if data["backup"] is not None else None),
    }
    atomic_write_json(path, payload, indent=None, sort_keys=True)
    _fsync_directory(destination)


def _clear_journal(destination: pathlib.Path) -> None:
    journal_path(destination).unlink(missing_ok=True)
    _fsync_directory(destination)


def _restore_from_journal(destination: pathlib.Path, data: dict) -> None:
    backup = data["backup"]
    if data["previous"] and backup is None:
        raise BundleRecoveryError(t_default("cfg.recovery_backup_missing"))
    for name in data["previous"]:
        filename = "env" if name == "env" else f"{name}.toml"
        source = backup / filename
        if not source.is_file():
            raise BundleRecoveryError(t_default("cfg.recovery_file_missing"))
        try:
            shutil.copy2(source, destination / filename)
        except OSError as exc:
            raise BundleRecoveryError(t_default("cfg.recovery_restore_failed")) from exc
    for name in data["created"]:
        try:
            (destination / ("env" if name == "env" else f"{name}.toml")).unlink(missing_ok=True)
        except OSError as exc:
            raise BundleRecoveryError(t_default("cfg.recovery_remove_failed")) from exc


def _cleanup_stale_temporary_files(destination: pathlib.Path) -> None:
    """Retira staging y journals temporales dejados por un proceso terminado."""
    for pattern in (".staging-*", ".config-journal-*.tmp"):
        for path in destination.glob(pattern):
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                # La publicación ya quedó recuperable; un artefacto de limpieza
                # no debe impedir que el siguiente lector use la configuración.
                pass


def recover(destination: pathlib.Path) -> None:
    """Recupera un commit interrumpido y borra el journal solo al terminar."""
    if not journal_path(destination).exists():
        return
    data = _read_journal(destination)
    _restore_from_journal(destination, data)
    _clear_journal(destination)


@contextmanager
def configuration_lock(destination: pathlib.Path, *, timeout: float | None = None):
    destination = ensure_private_directory(destination)
    with InterProcessLock(lock_path(destination), timeout=timeout):
        recover(destination)
        _cleanup_stale_temporary_files(destination)
        yield


@contextmanager
def configuration_read_lock(paths: list[pathlib.Path], *, timeout: float | None = None):
    """Mantiene una instantánea coherente al leer uno o varios TOML locales."""
    parents = sorted({pathlib.Path(path).parent.resolve() for path in paths
                      if pathlib.Path(path).parent.exists()}, key=str)
    with ExitStack() as stack:
        for parent in parents:
            stack.enter_context(configuration_lock(parent, timeout=timeout))
        yield


@contextmanager
def publication(destination: pathlib.Path, *, timeout: float | None = None):
    """Bloquea y recupera antes de que el publicador toque un fichero."""
    with configuration_lock(destination, timeout=timeout):
        yield


def begin_publication(destination: pathlib.Path, previous: list[str], created: list[str],
                      backup: pathlib.Path | None) -> None:
    _write_journal(destination, {
        "previous": previous, "created": created, "backup": backup,
    })


def finish_publication(destination: pathlib.Path) -> None:
    _clear_journal(destination)


__all__ = [
    "BundleRecoveryError", "JOURNAL_NAME", "LOCK_NAME", "LockTimeout",
    "begin_publication", "configuration_lock", "configuration_read_lock",
    "finish_publication", "journal_path", "lock_path", "publication", "recover",
]
