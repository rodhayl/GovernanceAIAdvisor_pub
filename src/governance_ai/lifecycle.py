"""Per-user installation lifecycle shared by all platform front doors."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shlex
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from contextlib import ExitStack, contextmanager
from functools import wraps

from governance_ai import __version__
from governance_ai.core.i18n import t_default
from governance_ai.core.file_lock import InterProcessLock, LockTimeout
from governance_ai.core.platform import (
    config_dir, file_sha256, is_macos, is_windows, read_json,
    set_private_permissions, state_dir, write_json,
)

COMPONENTS = ("agent", "ui", "server")


def install_root() -> pathlib.Path:
    override = os.environ.get("GOVAI_INSTALL_ROOT")
    if override:
        return pathlib.Path(override).expanduser().resolve()
    if is_windows():
        base = pathlib.Path(os.environ.get(
            "LOCALAPPDATA", pathlib.Path.home() / "AppData/Local")) / "Programs"
        return base / "GovernanceAIAdvisor"
    if is_macos():
        return pathlib.Path.home() / "Library/Application Support/GovernanceAIAdvisor"
    base = pathlib.Path(os.environ.get("XDG_DATA_HOME", pathlib.Path.home() / ".local/share"))
    return base / "governance-ai"


def bin_dir() -> pathlib.Path:
    override = os.environ.get("GOVAI_BIN_DIR")
    if override:
        return pathlib.Path(override).expanduser().resolve()
    if is_windows():
        return install_root() / "bin"
    return pathlib.Path.home() / ".local/bin"


def manifest_path() -> pathlib.Path:
    return state_dir() / "install-state.json"


def previous_manifest_path() -> pathlib.Path:
    return install_root() / "previous-install-state.json"


_hash = file_sha256


def _safe_target(path: pathlib.Path) -> pathlib.Path:
    root = install_root().resolve()
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        raise RuntimeError(f"ruta fuera de la instalación: {resolved}")
    return resolved


def _copy_file(source: pathlib.Path, target: pathlib.Path, owner: str,
               owned: dict[str, dict[str, str]], root: pathlib.Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    relative = target.relative_to(root).as_posix()
    owned[relative] = {"sha256": _hash(target), "component": owner}


def _copy_tree(source: pathlib.Path, target: pathlib.Path, owner: str,
               owned: dict[str, dict[str, str]], root: pathlib.Path) -> None:
    if not source.exists():
        return
    for path in source.rglob("*"):
        if not path.is_file() or any(part in {"__pycache__", ".pytest_cache"}
                                     for part in path.parts):
            continue
        if path.suffix in {".pyc", ".pyo"}:
            continue
        _copy_file(path, target / path.relative_to(source), owner, owned, root)


def _write(path: pathlib.Path, text: str, owner: str,
           owned: dict[str, dict[str, str]], root: pathlib.Path,
           executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if executable and os.name != "nt":
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    owned[path.relative_to(root).as_posix()] = {
        "sha256": _hash(path), "component": owner}


def _runtime_shim(current: pathlib.Path) -> str:
    if is_windows():
        return ""  # Windows uses the .cmd front door below.
    return ("#!/usr/bin/env sh\n"
            f"PYTHONPATH={shlex.quote(str(current / 'src') + ':' + str(current))}"
            '${PYTHONPATH:+":$PYTHONPATH"} '
            f"exec {shlex.quote(sys.executable)} -m governance_ai.cli \"$@\"\n")


def _shim_path() -> pathlib.Path:
    return bin_dir() / ("govai.cmd" if is_windows() else "govai")


def _install_shims(current: pathlib.Path, owned: dict[str, dict[str, str]],
                   root: pathlib.Path) -> list[str]:
    target_bin = bin_dir()
    target_bin.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    if is_windows():
        shim = _shim_path()
        if shim.is_symlink() or (shim.exists() and not shim.is_file()):
            raise RuntimeError(f"shim no es un fichero regular: {shim}")
        text = ("@echo off\r\n"
                f"set \"PYTHONPATH={current / 'src'};{current};%PYTHONPATH%\"\r\n"
                f"\"{sys.executable}\" -m governance_ai.cli %*\r\n")
        shim.write_text(text, encoding="utf-8", newline="")
    else:
        shim = _shim_path()
        if shim.is_symlink() or (shim.exists() and not shim.is_file()):
            raise RuntimeError(f"shim no es un fichero regular: {shim}")
        shim.write_text(_runtime_shim(current), encoding="utf-8", newline="\n")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    paths.append(str(shim))
    # Shims can live outside install_root; track their hash separately.
    owned[f"@external:{shim}"] = {"sha256": _hash(shim), "component": "shared"}
    return paths


def _require_windows_tzdata() -> None:
    """Refuse a Windows install whose host cannot resolve IANA zones."""
    if not is_windows():
        return
    from importlib.metadata import PackageNotFoundError, version
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        version("tzdata")
        ZoneInfo("Europe/Madrid")
        ZoneInfo("America/Los_Angeles")
    except (PackageNotFoundError, OSError, ValueError, ZoneInfoNotFoundError) as exc:
        raise RuntimeError(
            "Windows requiere la dependencia tzdata>=2024.1 y zonas IANA "
            "resolubles antes de instalar el runtime"
        ) from exc


@contextmanager
def _operation_lock():
    # Sibling files survive removal of runtime/state directories. Guard both
    # identities: overrides may share either the runtime or the manifest.
    paths = sorted({directory.parent / f".{directory.name}.install.lock"
                    for directory in (install_root().resolve(), state_dir().resolve())})
    with ExitStack() as locks:
        try:
            for path in paths:
                locks.enter_context(InterProcessLock(path, timeout=0))
        except LockTimeout as exc:
            raise RuntimeError(t_default("lifecycle.busy")) from exc
        except OSError as exc:
            raise RuntimeError(t_default("lifecycle.lock_failed")) from exc
        yield [path.with_suffix(".transaction.json") for path in paths]


def _reservations(paths):
    records = []
    try:
        for path in paths:
            if not path.exists():
                records.append(None)
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            token = record.get("token") if isinstance(record, dict) else None
            if (not isinstance(token, str) or len(token) != 64
                    or any(char not in "0123456789abcdef" for char in token)):
                raise ValueError("invalid transaction record")
            records.append(token)
    except (OSError, ValueError) as exc:
        raise RuntimeError(t_default("lifecycle.transaction_invalid")) from exc
    return records


def _serialized(operation):
    @wraps(operation)
    def guarded(*args, **kwargs):
        with _operation_lock() as paths:
            records = _reservations(paths)
            token = os.environ.get("GOVAI_INSTALL_TRANSACTION")
            if any(records) or token is not None:
                if not token or any(record != token for record in records):
                    raise RuntimeError(t_default("lifecycle.transaction_busy"))
            return operation(*args, **kwargs)
    return guarded


def begin_transaction() -> dict:
    with _operation_lock() as paths:
        if any(_reservations(paths)):
            raise RuntimeError(t_default("lifecycle.transaction_busy"))
        token = secrets.token_hex(32)
        try:
            for path in paths:
                write_json(path, {"token": token})
        except OSError as exc:
            # Do not silently drop a partially written reservation. Explicit
            # recovery is safer than allowing another installer into that gap.
            raise RuntimeError(t_default("lifecycle.transaction_invalid")) from exc
        return {"transaction": token}


def release_transaction(*, confirm: str | None = None, token: str | None = None) -> dict:
    with _operation_lock() as paths:
        if confirm != "RELEASE":
            records = _reservations(paths)
            token = token if token is not None else os.environ.get("GOVAI_INSTALL_TRANSACTION")
            if any(records) and (not token or any(record not in (None, token) for record in records)):
                raise RuntimeError(t_default("lifecycle.transaction_busy"))
        try:
            for path in paths:
                path.unlink(missing_ok=True)
        except OSError as exc:
            raise RuntimeError(t_default("lifecycle.transaction_invalid")) from exc
        return {"released": True}


@_serialized
def check_transaction() -> dict:
    if not os.environ.get("GOVAI_INSTALL_TRANSACTION"):
        raise RuntimeError(t_default("lifecycle.transaction_busy"))
    return {"valid": True}


def transaction_session() -> int:
    token = begin_transaction()["transaction"]
    print(json.dumps({"transaction": token}), flush=True)
    if sys.stdin.readline().rstrip("\r\n") != "RELEASE":
        print(t_default("lifecycle.transaction_invalid"), file=sys.stderr)
        return 130
    release_transaction(token=token)
    print(json.dumps({"released": True}), flush=True)
    return 0


def run_transaction(command: list[str]) -> int:
    owned = "GOVAI_INSTALL_TRANSACTION" not in os.environ
    if owned:
        token = begin_transaction()["transaction"]
    else:
        check_transaction()
        token = os.environ["GOVAI_INSTALL_TRANSACTION"]
    child_env = dict(os.environ, GOVAI_INSTALL_TRANSACTION=token)
    try:
        result = subprocess.run(command, env=child_env, check=False)
    except KeyboardInterrupt:
        # Do not release an interrupted transaction: descendants may still be
        # finishing native operations. Recovery requires stopping them first.
        print(t_default("lifecycle.transaction_invalid"), file=sys.stderr)
        return 130
    except OSError as exc:
        raise RuntimeError(t_default("lifecycle.transaction_invalid")) from exc
    if result.returncode < 0:
        # El hijo pudo dejar descendientes activos al morir por una señal.
        print(t_default("lifecycle.transaction_invalid"), file=sys.stderr)
        return 128 - result.returncode
    if owned:
        # Modules are already loaded even if the child uninstalled this runtime.
        release_transaction(token=token)
    return result.returncode


def _source_root(value: str | None) -> pathlib.Path:
    if value:
        root = pathlib.Path(value).expanduser().resolve()
    else:
        root = pathlib.Path(__file__).resolve().parents[2]
    if not (root / "src/governance_ai").is_dir() or not (root / "apps").is_dir():
        raise RuntimeError(f"fuente incompleta: {root}")
    return root


@_serialized
def install(components: Iterable[str], source: str | None = None, *, defer_commit: bool = False) -> dict:
    _require_windows_tzdata()
    requested = tuple(dict.fromkeys(components))
    unknown = sorted(set(requested) - set(COMPONENTS))
    if not requested or unknown:
        raise RuntimeError(f"componentes inválidos: {unknown or requested}")
    # Installation is additive. Asking for Server on a developer workstation
    # must not silently erase Agent/UI before their native services are removed.
    existing = load_manifest().get("components", [])
    selected = tuple(dict.fromkeys([*existing, *requested]))
    source_root = _source_root(source)
    root = install_root()
    root.mkdir(parents=True, exist_ok=True)
    current = root / "current"
    staging = pathlib.Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
    backup_dir = pathlib.Path(tempfile.mkdtemp(prefix=".install-backup-", dir=root))
    previous = root / "previous"
    old_manifest = manifest_path()
    old_previous_manifest = previous_manifest_path()
    had_manifest = old_manifest.is_file()
    had_previous = previous.exists()
    had_previous_manifest = old_previous_manifest.is_file()
    current_renamed = False
    current_promoted = False
    shim_existed = False
    shim_touched = False
    owned: dict[str, dict[str, str]] = {}
    try:
        shim = _shim_path()
        if shim.is_symlink() or (shim.exists() and not shim.is_file()):
            raise RuntimeError(f"shim no es un fichero regular: {shim}")
        shim_existed = shim.is_file()
        if shim_existed:
            shutil.copy2(shim, backup_dir / "shim")
        if had_manifest:
            shutil.copy2(old_manifest, backup_dir / "manifest")
        if had_previous_manifest:
            shutil.copy2(old_previous_manifest, backup_dir / "previous-manifest")
        if had_previous:
            previous.rename(backup_dir / "previous")

        package = source_root / "src/governance_ai"
        for name in ("__init__.py", "cli.py", "lifecycle.py", "diagnostics.py",
                     "config_sync.py"):
            _copy_file(package / name, staging / "src/governance_ai" / name,
                       "shared", owned, staging)
        # `governance` es dominio compartido: sin él, `core` y `reporting` no
        # importan y el runtime instalado arranca roto.
        for name in ("core", "governance", "langfuse", "reporting", "providers", "web"):
            _copy_tree(package / name, staging / "src/governance_ai" / name,
                       "shared", owned, staging)
        _copy_file(source_root / "apps/__init__.py", staging / "apps/__init__.py",
                   "shared", owned, staging)
        # Keep native uninstall/status front doors with the installed runtime.
        # This makes an installation independent from the checkout it came from.
        _copy_tree(source_root / "installers", staging / "installers",
                   "shared", owned, staging)
        if (source_root / "docs").is_dir():
            _copy_tree(source_root / "docs", staging / "docs",
                       "shared", owned, staging)
        if "agent" in selected:
            _copy_tree(package / "agent", staging / "src/governance_ai/agent",
                       "agent", owned, staging)
            _copy_tree(source_root / "apps/agent", staging / "apps/agent",
                       "agent", owned, staging)
        if "ui" in selected:
            _copy_tree(source_root / "apps/local_ui", staging / "apps/local_ui",
                       "ui", owned, staging)
        if "server" in selected:
            _copy_tree(source_root / "apps/server", staging / "apps/server",
                       "server", owned, staging)

        env = dict(os.environ, PYTHONPATH=str(staging / "src"),
                   PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, "-c", "import governance_ai; from governance_ai.cli import main"],
            cwd=staging, env=env, capture_output=True, text=True, check=False)
        if result.returncode:
            raise RuntimeError(f"runtime instalado no importable: {result.stderr}")

        if previous.exists():
            shutil.rmtree(_safe_target(previous))
        if current.exists():
            if old_manifest.is_file():
                shutil.copy2(old_manifest, previous_manifest_path())
            current.rename(previous)
            current_renamed = True
        staging.rename(current)
        current_promoted = True

        # Hashes were relative to staging and remain valid after atomic rename.
        shim_touched = True
        shims = _install_shims(current, owned, root)
        state = {
            "schema": 1,
            "version": __version__,
            "installed_at": int(time.time()),
            "source": str(source_root),
            "install_root": str(root),
            "current": str(current),
            "components": list(selected),
            "files": owned,
            "shims": shims,
            "pending_commit": bool(previous.exists() and defer_commit),
        }
        path = manifest_path()
        write_json(path, state)
        set_private_permissions(path)
        if previous.exists() and not defer_commit:
            shutil.rmtree(_safe_target(previous))
            previous_manifest_path().unlink(missing_ok=True)
        shutil.rmtree(_safe_target(backup_dir), ignore_errors=True)
        return state
    except Exception:
        if staging.exists():
            shutil.rmtree(_safe_target(staging), ignore_errors=True)
        if shim_touched:
            try:
                if shim_existed and (backup_dir / "shim").is_file():
                    shutil.copy2(backup_dir / "shim", _shim_path())
                elif not shim_existed:
                    _shim_path().unlink(missing_ok=True)
            except OSError as recovery_error:
                # Stop compensation before deleting either runtime or its backups.
                raise RuntimeError(t_default("lifecycle.install_recovery_failed").format(
                    path=backup_dir)) from recovery_error
        if current_promoted and current.exists():
            shutil.rmtree(_safe_target(current), ignore_errors=True)
        if current_renamed and previous.exists():
            previous.rename(current)
        if had_manifest and (backup_dir / "manifest").exists():
            shutil.copy2(backup_dir / "manifest", old_manifest)
        else:
            old_manifest.unlink(missing_ok=True)
        if had_previous_manifest and (backup_dir / "previous-manifest").exists():
            shutil.copy2(backup_dir / "previous-manifest", old_previous_manifest)
        else:
            old_previous_manifest.unlink(missing_ok=True)
        if had_previous and (backup_dir / "previous").exists():
            if previous.exists():
                shutil.rmtree(_safe_target(previous), ignore_errors=True)
            (backup_dir / "previous").rename(previous)
        shutil.rmtree(_safe_target(backup_dir), ignore_errors=True)
        raise


def load_manifest() -> dict:
    value = read_json(manifest_path(), {})
    return value if isinstance(value, dict) else {}


def status() -> dict:
    state = load_manifest()
    root = install_root()
    current_value = state.get("current") if state else None
    installed = False
    if isinstance(current_value, str) and current_value:
        try:
            current = pathlib.Path(current_value)
            installed = (current.is_dir()
                         and current.resolve() == (root / "current").resolve())
        except (OSError, RuntimeError, TypeError, ValueError):
            installed = False
    try:
        rollback_available = _safe_target(root / "previous").is_dir()
    except (OSError, RuntimeError, TypeError, ValueError):
        rollback_available = False
    return {
        "installed": installed,
        "version": state.get("version"),
        "components": state.get("components", []),
        "install_root": state.get("install_root"),
        "manifest": str(manifest_path()),
        "rollback_available": rollback_available,
    }


@_serialized
def commit() -> dict:
    previous = install_root() / "previous"
    if previous.exists():
        shutil.rmtree(_safe_target(previous))
    previous_manifest_path().unlink(missing_ok=True)
    state = load_manifest()
    if state:
        state["pending_commit"] = False
        write_json(manifest_path(), state)
    return {"committed": True, "components": state.get("components", [])}


@_serialized
def rollback() -> dict:
    root = install_root()
    current = root / "current"
    previous = root / "previous"
    if not previous.is_dir() or previous.is_symlink():
        raise RuntimeError("no rollback available: previous runtime is not a directory")
    try:
        _safe_target(previous)
    except RuntimeError as exc:
        raise RuntimeError("no rollback available: previous runtime is outside the installation") from exc
    if current.is_symlink():
        raise RuntimeError("rollback refused: current runtime is a symlink")
    recovery = pathlib.Path(tempfile.mkdtemp(prefix=".rollback-", dir=root))
    saved_current = recovery / "current"
    moved_current = promoted_previous = False
    backup = previous_manifest_path()
    try:
        if current.exists():
            current.rename(saved_current)
            moved_current = True
        previous.rename(current)
        promoted_previous = True
        if backup.is_file():
            manifest_path().parent.mkdir(parents=True, exist_ok=True)
            os.replace(backup, manifest_path())
        else:
            manifest_path().unlink(missing_ok=True)
    except OSError as exc:
        try:
            if promoted_previous:
                current.rename(previous)
            if moved_current:
                saved_current.rename(current)
        except OSError as recovery_error:
            raise RuntimeError(t_default("lifecycle.rollback_recovery_failed").format(
                path=recovery)) from recovery_error
        shutil.rmtree(recovery, ignore_errors=True)
        raise RuntimeError(t_default("lifecycle.rollback_failed")) from exc
    shutil.rmtree(recovery, ignore_errors=True)
    state = load_manifest()
    return {"rolled_back": True, "to": state.get("version"),
            "components": state.get("components", [])}


def _purge_config() -> None:
    target = config_dir().resolve()
    # Config is intentionally outside the install root; require exact app dir.
    if target.name != "governance-ai":
        raise RuntimeError(f"ruta de configuración inesperada: {target}")
    try:
        shutil.rmtree(target)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and exc.filename == str(target):
            return
        raise RuntimeError(t_default("lifecycle.purge_failed").format(path=target)) from exc


@_serialized
def uninstall(components: Iterable[str] | None = None, *, purge_config: bool = False) -> dict:
    state = load_manifest()
    if not state:
        if purge_config:
            _purge_config()
        return {"removed": [], "preserved": [], "components": []}
    selected = set(components or state.get("components", []))
    current_value = state.get("current")
    if not isinstance(current_value, str) or not current_value:
        raise RuntimeError("manifiesto inválido: falta el runtime current")
    current = _safe_target(pathlib.Path(current_value))
    if current != (install_root() / "current").resolve():
        raise RuntimeError("manifiesto inválido: current no es el runtime activo")
    removed: list[str] = []
    preserved: list[str] = []
    raw_files = state.get("files", {})
    shims = state.get("shims", [])
    if not isinstance(raw_files, dict) or not isinstance(shims, list):
        raise RuntimeError("manifiesto inválido: files/shims")
    files = dict(raw_files)
    targets = {}
    # Validar todo antes del primer unlink: un manifiesto dañado no debe dejar
    # una desinstalación parcial ni convertir rutas relativas en borrados ajenos.
    for relative, metadata in files.items():
        if not isinstance(relative, str) or not isinstance(metadata, dict):
            raise RuntimeError("manifiesto inválido: entrada de archivo")
        if relative.startswith("@external:"):
            raw_target = relative.removeprefix("@external:")
            target = pathlib.Path(raw_target)
            if (raw_target not in shims or not target.is_absolute()
                    or target.name not in {"govai", "govai.cmd"}
                    or target.is_symlink()):
                raise RuntimeError("manifiesto inválido: shim externo")
        else:
            path = pathlib.PurePosixPath(relative)
            if (not relative or "\\" in relative or path.is_absolute()
                    or pathlib.PureWindowsPath(relative).drive
                    or ".." in path.parts):
                raise RuntimeError("manifiesto inválido: ruta de archivo")
            target = current / relative
            try:
                target.resolve().relative_to(current)
            except (ValueError, RuntimeError) as exc:
                raise RuntimeError("manifiesto inválido: archivo fuera del runtime") from exc
        targets[relative] = target
    remaining_components = set(state.get("components", [])) - selected
    remove_shared = not remaining_components
    for relative, metadata in list(files.items()):
        owner = metadata.get("component")
        if owner not in selected and not (owner == "shared" and remove_shared):
            continue
        target = targets[relative]
        if not target.is_file():
            files.pop(relative, None)
            continue
        if _hash(target) != metadata.get("sha256"):
            preserved.append(str(target))
            continue
        target.unlink()
        files.pop(relative, None)
        removed.append(str(target))
    if current.exists():
        # Python may create cache files after installation.  They are derived
        # from owned source files, never user content, and otherwise prevent a
        # failed fresh install/uninstall from removing its runtime directory.
        for generated in current.rglob("*"):
            if (generated.is_file()
                    and (generated.suffix in {".pyc", ".pyo"}
                         or "__pycache__" in generated.parts)):
                generated.unlink(missing_ok=True)
        for directory in sorted((p for p in current.rglob("*") if p.is_dir()),
                                key=lambda p: len(p.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
        try:
            current.rmdir()
        except OSError:
            pass
    state["components"] = sorted(remaining_components)
    state["files"] = files
    if remaining_components or preserved:
        write_json(manifest_path(), state)
    else:
        manifest_path().unlink(missing_ok=True)
        try:
            install_root().rmdir()
        except OSError:
            pass
    if purge_config:
        _purge_config()
    return {"removed": removed, "preserved": preserved,
            "components": sorted(remaining_components)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="govai-lifecycle")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("install")
    add.add_argument("--component", action="append", choices=COMPONENTS, required=True)
    add.add_argument("--source")
    add.add_argument("--defer-commit", action="store_true")
    remove = sub.add_parser("uninstall")
    remove.add_argument("--component", action="append", choices=COMPONENTS)
    remove.add_argument("--purge-config", action="store_true")
    sub.add_parser("status")
    sub.add_parser("commit")
    sub.add_parser("rollback")
    sub.add_parser("transaction-begin")
    sub.add_parser("transaction-check")
    sub.add_parser("transaction-session")
    run = sub.add_parser("transaction-run")
    run.add_argument("command", nargs=argparse.REMAINDER)
    release = sub.add_parser("transaction-release")
    release.add_argument("--confirm", choices=("RELEASE",))
    args = parser.parse_args(argv)
    try:
        if args.action == "transaction-session":
            return transaction_session()
        if args.action == "transaction-run":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not command:
                parser.error(t_default("lifecycle.command_required"))
            return run_transaction(command)
        if args.action == "transaction-check":
            result = check_transaction()
        elif args.action == "install":
            result = install(args.component, args.source, defer_commit=args.defer_commit)
        elif args.action == "uninstall":
            result = uninstall(args.component, purge_config=args.purge_config)
        elif args.action == "status":
            result = status()
        elif args.action == "commit":
            result = commit()
        elif args.action == "rollback":
            result = rollback()
        elif args.action == "transaction-begin":
            result = begin_transaction()
        else:
            result = release_transaction(confirm=args.confirm)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
