"""Download the allowlisted Agent configuration bundle from Organization Server.

El bundle se aplica **entero o nada**: los ficheros se preparan en un directorio de
staging dentro del propio `config_dir()` y solo entonces se publican con `os.replace`.
Si la publicación falla a medias se restaura la copia previa y se retiran los ficheros
que no existían antes, de modo que la configuración queda exactamente como estaba y el
mensaje lo dice ("no se aplicó ninguna configuración"). Antes de sobrescribir nada se
guarda copia en `config_dir()/backups/<fecha>-pre-pull/`.
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
import pathlib
import shutil
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request

from governance_ai.core.i18n import t_default
from governance_ai.core.config_bundle import (
    BundleRecoveryError, begin_publication, finish_publication, publication,
)
from governance_ai.core.file_lock import LockTimeout
from governance_ai.core.http_redirect import open_authenticated
from governance_ai.core.remote_config import (
    remote_configuration_removals,
    remote_environment_updates,
    render_private_env,
)
from governance_ai.core.platform import (
    bearer_auth_header, config_dir, ensure_private_directory,
    set_private_permissions, timestamp_tag, write_private_text, merged_environment,
)
from governance_ai.core import governance_config
from governance_ai.core.validation import positive_float_env, positive_int_env

ALLOWED = frozenset({"identities", "teams", "budgets", "policy", "providers", "outcomes"})
# `/agent-config` may carry this explicit, non-TOML device envelope.  These
# fields are consumed by the launcher/setup flow and are never written as
# `*.toml`; rejecting every non-TOML key would break device-token pulls.
AGENT_METADATA = frozenset({
    "otlp_endpoint", "device_id", "user_id", "device_name", "scopes",
    "expires_at",
})
MAX_RESPONSE_SIZE = 5 * 1024 * 1024  # un bundle real ronda los pocos KB
MAX_BACKUPS = 5
DEFAULT_PULL_TIMEOUT = 10.0
PULL_SETTINGS = {
    "GOVAI_CONFIG_PULL_TIMEOUT": (DEFAULT_PULL_TIMEOUT, positive_float_env, {}),
    "GOVAI_CONFIG_PULL_BACKUPS": (MAX_BACKUPS, positive_int_env, {"maximum": 1000}),
}


def pull_settings(env=None) -> dict[str, int | float]:
    effective = merged_environment(strict=True) if env is None else env
    return {name: validator(name, default, env=effective, **options)
            for name, (default, validator, options) in PULL_SETTINGS.items()}


_open = open_authenticated


def _message(key: str, **values: object) -> str:
    return t_default(key).format(**values)


def _split_server(value: str, explicit_token: str = "") -> tuple[str, str, bool]:
    """Devuelve (servidor, token, es_http).

    Precedencia del token: `--token` > `GOVAI_AGENT_TOKEN` > fragmento de la URL.
    """
    server, fragment = urllib.parse.urldefrag(value)
    token = explicit_token or os.environ.get("GOVAI_AGENT_TOKEN", "") or fragment

    parsed = urllib.parse.urlsplit(server)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(_message("cfg.invalid_url"))
    if not token:
        raise ValueError(_message("cfg.missing_token"))

    return server.rstrip("/"), token, parsed.scheme == "http"


def _write_private(path: pathlib.Path, value: str) -> None:
    write_private_text(path, value)


def _backup(destination: pathlib.Path, files: list[pathlib.Path], *,
            retention: int = MAX_BACKUPS) -> pathlib.Path | None:
    """Copia lo que se va a sobrescribir y poda copias antiguas sin tocar la última."""
    if not files:
        return None

    backups_dir = ensure_private_directory(destination / "backups")
    stamp = timestamp_tag(micro=True)
    backup_path = ensure_private_directory(backups_dir / f"{stamp}-pre-pull")
    for source in files:
        if not source.is_file():
            raise OSError(f"no se pudo copiar {source.name} antes de publicar")
        target = backup_path / source.name
        shutil.copy2(source, target)
        set_private_permissions(target)

    existing = sorted(
        (d for d in backups_dir.iterdir()
         if d != backup_path and d.is_dir() and d.name.endswith("-pre-pull")),
        key=lambda path: path.name,
    )
    # La copia de esta operación se conserva incluso si el reloj retrocedió.
    for old in existing[:max(0, len(existing) - retention + 1)]:
        shutil.rmtree(old)
    return backup_path


def _fetch(endpoint: str, secret: str, *, timeout: float = DEFAULT_PULL_TIMEOUT) -> object:
    """Descarga el bundle. Ningún mensaje de error puede contener el token."""
    request = urllib.request.Request(endpoint, headers=bearer_auth_header(secret))
    try:
        with _open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_SIZE + 1)
            if len(raw) > MAX_RESPONSE_SIZE:
                raise ValueError("respuesta demasiado grande")
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_message("cfg.http_error", code=exc.code)) from None
    except (urllib.error.URLError, OSError):
        raise RuntimeError(_message("cfg.connection_error")) from None
    except (json.JSONDecodeError, UnicodeError, ValueError):
        raise RuntimeError(_message("cfg.invalid_response")) from None


def _validate_semantic_toml(name: str, value: str) -> None:
    governance_config.validate_bundle_section(name, value)


def _plan(bundle: object) -> tuple[dict[str, str], list[str]]:
    """Traduce el bundle a (escrituras, borrados) validando antes de tocar el disco."""
    if not isinstance(bundle, dict) or any(
        name not in ALLOWED and name not in AGENT_METADATA for name in bundle
    ):
        raise RuntimeError(_message("cfg.invalid_response"))
    for name in AGENT_METADATA.intersection(bundle):
        value = bundle[name]
        if name == "expires_at" and value is None:
            continue
        if not isinstance(value, str) or len(value) > 512:
            raise RuntimeError(_message("cfg.invalid_response"))
        if name == "otlp_endpoint":
            parsed = urllib.parse.urlsplit(value)
            if (
                parsed.scheme != "https" or not parsed.netloc
                or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None
            ):
                raise RuntimeError(_message("cfg.invalid_response"))
            try:
                if not parsed.hostname or (
                    parsed.port is None and ":" in parsed.netloc
                ):
                    raise ValueError
            except ValueError:
                raise RuntimeError(_message("cfg.invalid_response")) from None

    to_write: dict[str, str] = {}
    to_delete: list[str] = []
    for name in sorted(ALLOWED):
        if name not in bundle:
            continue  # clave ausente: el fichero local no se toca
        value = bundle[name]
        if not isinstance(value, str):
            raise RuntimeError(_message("cfg.invalid_response"))
        if not value.strip():
            to_delete.append(name)  # cadena vacía: borrado explícito
            continue
        try:
            tomllib.loads(value)
        except tomllib.TOMLDecodeError:
            raise RuntimeError(_message("cfg.invalid_response")) from None
        try:
            _validate_semantic_toml(name, value)
        except (ValueError, TypeError):
            raise RuntimeError(_message("cfg.invalid_response")) from None
        to_write[name] = value
    return to_write, to_delete


def _restore(
    backup_path: pathlib.Path | None,
    previous: list[pathlib.Path],
    created: list[pathlib.Path],
) -> None:
    """Deja la configuración como estaba antes de la fase de publicación."""
    if previous and backup_path is None:
        raise OSError("falta la copia previa para restaurar el bundle")
    for target in previous:
        source = backup_path / target.name
        if not source.is_file():
            raise OSError(f"falta la copia previa de {target.name}")
        shutil.copy2(source, target)
    for target in created:
        if target.exists():
            if target.is_dir():
                raise OSError(f"el destino nuevo {target.name} es un directorio")
            target.unlink()


def _verify_restored(backup_path: pathlib.Path | None,
                     previous: list[pathlib.Path], created: list[pathlib.Path]) -> None:
    if previous and backup_path is None:
        raise OSError("falta la copia previa para verificar el bundle")
    for target in previous:
        source = backup_path / target.name
        if (not source.is_file() or not target.is_file()
                or not filecmp.cmp(source, target, shallow=False)):
            raise OSError(f"no se restauró {target.name}")
    for target in created:
        if target.exists():
            raise OSError(f"no se retiró {target.name}")


def pull(server_value: str, *, token: str = "") -> list[pathlib.Path]:
    settings = pull_settings()
    server, secret, is_http = _split_server(server_value, token)
    if is_http:
        # Se admite para red local, pero jamás en silencio: el token viaja en claro.
        print(_message("cfg.http_warning"), file=sys.stderr)

    bundle = _fetch(f"{server}/agent-config", secret, timeout=settings["GOVAI_CONFIG_PULL_TIMEOUT"])
    to_write, to_delete = _plan(bundle)

    destination = ensure_private_directory(config_dir())
    try:
        remote_updates = remote_environment_updates(bundle, secret)
    except ValueError:
        raise RuntimeError(_message("cfg.invalid_response")) from None
    remote_removals = remote_configuration_removals(bundle)
    remote_target = (
        destination / "env"
        if remote_updates or (remote_removals and (destination / "env").exists())
        else None
    )

    try:
        with publication(destination):
            try:
                remote_text = (
                    render_private_env(
                        remote_target, remote_updates, removals=remote_removals
                    )
                    if remote_target is not None else None
                )
            except (OSError, UnicodeError):
                raise RuntimeError(_message("cfg.invalid_response")) from None
            touched = [destination / f"{name}.toml" for name in [*to_write, *to_delete]]
            if remote_target is not None:
                touched.append(remote_target)
            previous = [path for path in touched if path.is_file()]
            created = [path for path in touched if not path.is_file()]

            staging = pathlib.Path(tempfile.mkdtemp(prefix=".staging-", dir=destination))
            try:
                for name, value in to_write.items():
                    _write_private(staging / f"{name}.toml", value)
                if remote_text is not None:
                    _write_private(staging / "env", remote_text)

                backup_path = _backup(destination, previous, retention=settings["GOVAI_CONFIG_PULL_BACKUPS"])
                begin_publication(
                    destination,
                    [path.stem for path in previous],
                    [path.stem for path in created],
                    backup_path,
                )

                written: list[pathlib.Path] = []
                try:
                    for name in to_write:
                        target = destination / f"{name}.toml"
                        os.replace(staging / f"{name}.toml", target)
                        written.append(target)
                    for name in to_delete:
                        (destination / f"{name}.toml").unlink(missing_ok=True)
                    if remote_text is not None and remote_target is not None:
                        os.replace(staging / "env", remote_target)
                        written.append(remote_target)
                except OSError as exc:
                    try:
                        _restore(backup_path, previous, created)
                        _verify_restored(backup_path, previous, created)
                        finish_publication(destination)
                    except Exception as recovery_error:  # noqa: BLE001
                        raise RuntimeError(_message(
                            "cfg.partial", error=str(recovery_error))) from None
                    raise RuntimeError(_message("cfg.not_applied", error=str(exc))) from None
                try:
                    finish_publication(destination)
                except OSError as exc:
                    raise RuntimeError(_message("cfg.partial", error=str(exc))) from None
                if backup_path is not None:
                    print(_message("cfg.backup_created", path=str(backup_path)))
                return written
            finally:
                shutil.rmtree(staging, ignore_errors=True)
    except LockTimeout:
        raise RuntimeError(_message("cfg.lock_timeout")) from None
    except BundleRecoveryError as exc:
        raise RuntimeError(str(exc)) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="govai config pull")
    parser.add_argument("server")
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    try:
        written = pull(args.server, token=args.token)
    except (ValueError, RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for path in written:
        print(_message("cfg.synced", name=path.name))
    print(_message("cfg.applied", count=len(written)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
