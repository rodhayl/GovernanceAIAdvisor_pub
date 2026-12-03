"""Bloqueo de fichero pequeño y portable para operaciones locales críticas.

El fichero permanece en disco como nombre estable; el bloqueo del descriptor se
libera automáticamente cuando termina el proceso. La capa de ``RLock`` evita
que dos hilos del mismo proceso compitan y permite que una operación llame a
helpers que vuelven a adquirir el mismo bloqueo.
"""
from __future__ import annotations

import errno
import math
import os
import pathlib
import threading
import time

from governance_ai.core.validation import positive_float_env

try:  # pragma: no cover - se elige según el sistema anfitrión
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:  # pragma: no cover - se elige según el sistema anfitrión
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = threading.TIMEOUT_MAX
POLL_INTERVAL = 0.05
_configured_timeout = DEFAULT_TIMEOUT


def timeout_value(name="GOVAI_LOCK_TIMEOUT", default=DEFAULT_TIMEOUT, *, env=None):
    value = positive_float_env(name, default, allow_zero=True, env=env)
    if value > MAX_TIMEOUT:
        raise ValueError(f"{name} exceeds the native lock timeout limit")
    return value


def default_timeout():
    return timeout_value(default=_configured_timeout)


def configure_timeout(value):
    """Set the process startup default; environment and explicit callers still win."""
    global _configured_timeout
    validated = timeout_value(env={"GOVAI_LOCK_TIMEOUT": str(value)})
    _configured_timeout = validated


class LockTimeout(TimeoutError):
    """El bloqueo no estuvo disponible dentro del tiempo permitido."""


class _Entry:
    def __init__(self) -> None:
        self.mutex = threading.RLock()
        self.depth = 0
        self.handle = None


_ENTRIES: dict[str, _Entry] = {}
_ENTRIES_LOCK = threading.Lock()


def _entry_for(path: pathlib.Path) -> _Entry:
    key = str(path.resolve())
    with _ENTRIES_LOCK:
        return _ENTRIES.setdefault(key, _Entry())


def _deadline(timeout: float) -> float:
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout < 0 or timeout > MAX_TIMEOUT):
        raise ValueError("timeout debe ser finito y no negativo")
    return time.monotonic() + float(timeout)


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _open(path: pathlib.Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    descriptor = os.open(path, flags, 0o600)
    handle = os.fdopen(descriptor, "a+b", closefd=True)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if msvcrt is not None:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
    return handle


def _try_acquire(handle) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
    if msvcrt is not None:  # pragma: no cover - Windows
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33) or exc.errno in (
                    errno.EACCES, errno.EAGAIN):
                return False
            raise
    raise OSError("el sistema no ofrece un bloqueo de fichero compatible")


def _release(handle) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


class InterProcessLock:
    """Context manager con espera acotada y reentrada por hilo."""

    def __init__(self, path: os.PathLike | str, *, timeout: float | None = None) -> None:
        self.path = pathlib.Path(path)
        self.timeout = default_timeout() if timeout is None else timeout
        self._entry: _Entry | None = None
        self._entered = False

    def __enter__(self) -> "InterProcessLock":
        deadline = _deadline(self.timeout)
        entry = _entry_for(self.path)
        remaining = _remaining(deadline)
        if not entry.mutex.acquire(timeout=remaining):
            raise LockTimeout(f"bloqueo ocupado: {self.path.name}")
        try:
            if entry.depth == 0:
                handle = _open(self.path)
                try:
                    while not _try_acquire(handle):
                        remaining = _remaining(deadline)
                        if remaining <= 0:
                            raise LockTimeout(f"bloqueo ocupado: {self.path.name}")
                        time.sleep(min(POLL_INTERVAL, remaining))
                except Exception:
                    handle.close()
                    raise
                entry.handle = handle
            entry.depth += 1
            self._entry = entry
            self._entered = True
            return self
        except Exception:
            entry.mutex.release()
            raise

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if not self._entered or self._entry is None:
            return
        entry = self._entry
        entry.depth -= 1
        try:
            if entry.depth == 0:
                handle = entry.handle
                entry.handle = None
                if handle is not None:
                    _release(handle)
        finally:
            # Un error del sistema al cerrar el descriptor no puede dejar
            # bloqueados para siempre los hilos posteriores del mismo proceso.
            entry.mutex.release()
            self._entered = False


__all__ = ["DEFAULT_TIMEOUT", "InterProcessLock", "LockTimeout"]
