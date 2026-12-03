"""Provider dispatcher usable from the CLI, local UI and organization server.

Jira and Trello run in-process. External providers retain the intentionally small
``<name>-sync.py`` subprocess contract so adding one does not grant arbitrary import
access to the application process.
"""
from __future__ import annotations

import contextlib
import io
import math
import os
import pathlib
import signal
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Callable

from governance_ai.core.i18n import t
from governance_ai.core.platform import (
    config_dir, parse_csv_list, set_private_permissions,
)
from governance_ai.core.validation import positive_float_env, provider_arg_parser
from governance_ai.governance.models import require_positive_int
from governance_ai.providers import jira, trello, writeback_pagination

BUILTINS = {"jira": jira, "trello": trello}
DEFAULT_PROVIDER_TIMEOUT = 30.0
_RUN_LOCK = threading.RLock()


def external_provider_commands() -> dict[str, pathlib.Path]:
    configured = os.environ.get("GOVAI_PROVIDER_DIR")
    if not configured:
        return {}
    directory = pathlib.Path(configured)
    return {
        path.name.removesuffix("-sync.py"): path
        for path in directory.glob("*-sync.py")
        if path.name != "ticket-sync.py" and path.is_file()
    }


def available_providers() -> set[str]:
    return set(BUILTINS) | set(external_provider_commands())


def _validated_providers(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("la sección [providers] debe ser una tabla")
    result: dict[str, str] = {}
    for prefix, provider in value.items():
        if (not isinstance(prefix, str) or not prefix.strip()
                or prefix != prefix.strip()
                or not isinstance(provider, str) or not provider.strip()
                or provider != provider.strip()):
            raise ValueError("cada prefijo y proveedor debe ser texto no vacío")
        result[prefix] = provider
    return result


def _parse_provider_document(document: object) -> dict[str, str]:
    if not isinstance(document, dict):
        raise ValueError("providers.toml must contain a table")
    if not document:
        return {}
    if set(document) != {"providers"}:
        raise ValueError("providers.toml must contain only [providers]")
    return _validated_providers(document["providers"])


def _parse_provider_text(text: object) -> dict[str, str]:
    if not isinstance(text, str):
        raise ValueError("providers.toml debe ser texto")
    if not text.strip():
        return {}
    try:
        import tomllib
        document = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, UnicodeError) as exc:
        raise ValueError("providers.toml no es TOML válido") from exc
    return _parse_provider_document(document)


def load_providers() -> dict[str, str]:
    if "GOVAI_PROVIDERS_TOML" in os.environ:
        return _parse_provider_text(os.environ["GOVAI_PROVIDERS_TOML"])
    path = pathlib.Path(os.environ.get(
        "GOVAI_PROVIDERS", str(config_dir() / "providers.toml")))
    if path.exists() and not path.is_file():
        raise ValueError("providers.toml no es un archivo válido")
    if path.is_file():
        set_private_permissions(path)
        set_private_permissions(path.parent, is_dir=True)
    try:
        import tomllib
        with path.open("rb") as stream:
            return _parse_provider_document(tomllib.load(stream))
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, UnicodeError) as exc:
        raise ValueError("providers.toml no es TOML válido") from exc
    except OSError as exc:
        raise ValueError("no se pudo leer providers.toml") from exc


def parse_providers(text: object) -> dict[str, str]:
    return _parse_provider_text(text)


def validate_known_providers(providers: dict[str, str]) -> None:
    external = external_provider_commands()
    known = set(BUILTINS) | set(external)
    for prefix, target in providers.items():
        if (not isinstance(target, str) or not target.strip()
                or target not in known):
            raise ValueError(t("providers.unknown_provider", prefix=prefix, provider=target, known=sorted(known)))


def has_providers_config() -> bool:
    if "GOVAI_PROVIDERS_TOML" in os.environ:
        return True
    path = pathlib.Path(os.environ.get(
        "GOVAI_PROVIDERS", str(config_dir() / "providers.toml")))
    if path.exists() and not path.is_file():
        raise ValueError("providers.toml no es un archivo válido")
    return path.is_file()


def prefixes_for_provider(provider_name: str) -> set[str] | None:
    """Devuelve los prefijos configurados para un proveedor o None si no hay providers.toml."""
    if not has_providers_config():
        return None
    try:
        providers = load_providers()
    except ValueError as exc:
        raise ValueError(f"providers.toml inválido: {exc}") from exc
    external = external_provider_commands()
    known = set(BUILTINS) | set(external)
    for prefix, target in providers.items():
        if (not isinstance(prefix, str) or not prefix.strip()
                or not isinstance(target, str) or not target.strip()
                or target not in known):
            raise ValueError(f"{prefix}: proveedor desconocido '{target}' (conocidos: {sorted(known)})")
    return {prefix for prefix, target in providers.items() if target == provider_name}


def resolve_effective_prefixes(
    provider_name: str,
    cli_prefixes: str | None = None,
    *,
    allow_env: bool = True,
) -> set[str]:
    """Resuelve el conjunto efectivo de prefijos para un proveedor.

    Reglas de precedencia:
    1. Si `cli_prefixes` no es None: usa la selección explícita de CLI (vacío = set()).
    2. Si `cli_prefixes` es None y `allow_env` y 'GOVAI_PREFIXES' en os.environ:
       usa la selección explícita del entorno (vacío = set()).
    3. Si no hay selección explícita: carga providers.toml efectivo.
       - Si no existe archivo ni configuración inline: devuelve set().
       - Si es inválido: eleva ValueError.
       - Si existe: devuelve los prefijos asignados a `provider_name`.
    """
    if cli_prefixes is not None:
        return set(parse_csv_list(cli_prefixes))
    if allow_env and "GOVAI_PREFIXES" in os.environ:
        return set(parse_csv_list(os.environ.get("GOVAI_PREFIXES")))
    if not has_providers_config():
        return set()
    providers = load_providers()
    external = external_provider_commands()
    known = set(BUILTINS) | set(external)
    for prefix, target in providers.items():
        if (not isinstance(prefix, str) or not prefix.strip()
                or not isinstance(target, str) or not target.strip()
                or target not in known):
            raise ValueError(f"{prefix}: proveedor desconocido '{target}' (conocidos: {sorted(known)})")
    return {prefix for prefix, target in providers.items() if target == provider_name}


def _builtin(provider: str, prefixes: list[str], argv: list[str], service=None,
             http_timeout: float | None = None, page_size: int | None = None,
             max_pages: int | None = None) -> tuple[int, str]:
    # Los built-in reciben sus prefijos como argumento. Mutar `GOVAI_PREFIXES`
    # en el proceso padre para hablar con una función del mismo proceso hacía
    # que dos superficies concurrentes (UI y Server comparten runtime) pudieran
    # leer el reparto de la otra. El entorno queda solo para el subproceso
    # externo, donde sí es una frontera real.
    module = BUILTINS[provider]
    call_args = [*argv, "--prefixes", ",".join(prefixes)]
    stream = io.StringIO()
    try:
        with contextlib.redirect_stdout(stream), \
                contextlib.redirect_stderr(stream):
            options = {}
            if service is not None:
                options["service"] = service
            if http_timeout is not None:
                options["http_timeout"] = http_timeout
            if page_size is not None:
                options["page_size"] = page_size
            if max_pages is not None:
                options["max_pages"] = max_pages
            rc = module.main(call_args, **options)
    except SystemExit as exc:
        rc = int(exc.code or 0) if isinstance(exc.code, (int, type(None))) else 1
    except Exception as exc:  # noqa: BLE001
        stream.write(f"{type(exc).__name__}: {exc}\n")
        rc = 1
    return int(rc or 0), stream.getvalue().strip()


def require_positive_number(value: object, *, name: str = "timeout") -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} debe ser finito y positivo")
    return float(value)


def load_provider_timeout(timeout: float | None = None) -> float:
    if timeout is not None:
        return require_positive_number(timeout, name="timeout")
    return positive_float_env("GOVAI_PROVIDER_TIMEOUT", DEFAULT_PROVIDER_TIMEOUT)


def _terminate_external_process_tree(process: subprocess.Popen[str]) -> None:
    """Terminate an external provider and descendants after a timeout."""
    if os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return

    # ``Popen.kill`` only terminates the direct child on Windows.  A provider
    # may have spawned a helper that keeps stdout/stderr open, so use the
    # native process-tree termination command at the trust boundary.
    try:
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        pass
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


def _external(path: pathlib.Path, prefixes: list[str], argv: list[str],
              *, timeout: float) -> tuple[int, str]:
    child_env = dict(os.environ, GOVAI_PREFIXES=",".join(prefixes),
                     PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    popen_options = {}
    if os.name != "nt":
        # Un proveedor es un límite de confianza: si crea un hijo, el timeout
        # debe terminar el árbol y no dejar un descendiente reteniendo los pipes.
        popen_options["start_new_session"] = True
    else:
        # Keep the child in its own group as an additional boundary for native
        # Windows tools; taskkill /T below is what guarantees tree termination.
        popen_options["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            [sys.executable, str(path), *argv], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
            env=child_env, encoding="utf-8", errors="replace",
            **popen_options,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
            return process.returncode, (stdout or stderr).strip()
        except subprocess.TimeoutExpired as exc:
            _terminate_external_process_tree(process)
            stdout, stderr = process.communicate()
            stdout = stdout or exc.stdout or ""
            stderr = stderr or exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            captured = (stdout or stderr).strip()
            msg = f"ERROR: el proveedor '{path.name}' excedió el timeout de {timeout:g}s"
            return 1, f"{captured}\n{msg}".strip() if captured else msg
    except OSError as exc:
        return 1, f"ERROR: no se pudo ejecutar el proveedor '{path.name}': {exc}"


def run(*, days: int = 30, dry_run: bool = False, force: bool = False,
        timeout: float | None = None,
        http_timeout: float | None = None,
        page_size: int | None = None, max_pages: int | None = None,
        providers: dict[str, str] | None = None,
        emit: Callable[[str], None] | None = print,
        service=None) -> tuple[int, str]:
    """Run configured providers and return ``(exit_code, complete_output)``."""
    days = require_positive_int(days, name="days")
    if timeout is not None:
        timeout = require_positive_number(timeout, name="timeout")
    if http_timeout is not None:
        http_timeout = require_positive_number(http_timeout, name="http_timeout")
    if page_size is not None or max_pages is not None:
        writeback_pagination(page_size, max_pages)
    with _RUN_LOCK:
        return _run_unlocked(days=days, dry_run=dry_run, force=force,
                             timeout=timeout, http_timeout=http_timeout,
                             page_size=page_size, max_pages=max_pages,
                             providers=providers, emit=emit, service=service)


def _run_unlocked(*, days: int, dry_run: bool, force: bool,
                  timeout: float | None,
                  http_timeout: float | None,
                  page_size: int | None, max_pages: int | None,
                  providers: dict[str, str] | None,
                  emit: Callable[[str], None] | None, service=None) -> tuple[int, str]:
    lines: list[str] = []

    def write(value: str) -> None:
        lines.append(value)
        if emit is not None:
            emit(value)

    try:
        providers = load_providers() if providers is None else providers
    except ValueError as exc:
        write(f"providers.toml inválido: {exc}")
        return 1, "\n".join(lines)

    try:
        effective_timeout = load_provider_timeout(timeout)
    except ValueError as exc:
        write(t("providers.invalid_timeout", error=exc))
        return 1, "\n".join(lines)

    if not providers:
        write(t("providers.empty"))
        return 0, "\n".join(lines)

    external = external_provider_commands()
    known = set(BUILTINS) | set(external)
    by_provider: dict[str, list[str]] = defaultdict(list)
    for prefix, provider in providers.items():
        if (not isinstance(prefix, str) or not prefix.strip()
                or not isinstance(provider, str) or not provider.strip()
                or provider not in known):
            write(t("providers.unknown_provider", prefix=prefix, provider=provider, known=sorted(known)))
            return 1, "\n".join(lines)
        by_provider[provider].append(prefix)

    argv = ["--days", str(days)]
    if dry_run:
        argv.append("--dry-run")
    if force:
        argv.append("--force")
    rc = 0
    for provider, prefixes in sorted(by_provider.items()):
        write(f"== {provider} ({','.join(prefixes)}) ==")
        result_rc, output = (_builtin(provider, prefixes, argv, service=service, http_timeout=http_timeout,
                                     page_size=page_size, max_pages=max_pages)
                             if provider in BUILTINS
                             else _external(external[provider], prefixes, argv,
                                            timeout=effective_timeout))
        if output:
            write(output)
        rc |= result_rc
    return rc, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = provider_arg_parser()
    args = parser.parse_args(argv)
    return run(days=args.days, dry_run=args.dry_run, force=args.force)[0]


if __name__ == "__main__":
    raise SystemExit(main())
