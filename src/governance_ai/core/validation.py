"""Validación pequeña y compartida para argumentos de entrada."""
from __future__ import annotations

import argparse
import datetime
from decimal import Decimal
import math
import os
import secrets
from pathlib import Path
import tomllib
from typing import Any, Mapping

from governance_ai.core.i18n import detect as _detect, t as _t


class InvalidConfiguration(ValueError):
    """Entrada de configuración que no puede usarse de forma segura."""


def tokens_match(supplied: str, expected: str) -> bool:
    """Compara tokens ASCII no vacíos; una entrada inválida nunca autentica."""
    return (isinstance(supplied, str) and isinstance(expected, str)
            and bool(supplied) and bool(expected)
            and supplied.isascii() and expected.isascii()
            and secrets.compare_digest(supplied, expected))


TRUE_WORDS = frozenset({"true", "1", "yes", "on", "si", "sí"})
FALSE_WORDS = frozenset({"false", "0", "no", "off"})


def parse_boolean(val: Any, default: bool = False) -> bool:
    """Parsea de forma segura valores booleanos desde texto, enteros o flags."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    text = str(val).strip().lower()
    if text in TRUE_WORDS:
        return True
    if text in FALSE_WORDS:
        return False
    return default


def boolean_env(name: str, default: bool | str = False) -> bool:
    """Solo una variable ausente usa el default; una errata falla explícitamente."""
    raw = os.environ.get(name)
    if raw is None:
        if isinstance(default, bool):
            return default
        raw = default
    if raw.strip().lower() not in TRUE_WORDS | FALSE_WORDS:
        raise ValueError(f"{name} must be a boolean")
    return parse_boolean(raw)


def positive_int(value: str) -> int:
    """Argument-parser type for values that must be at least one."""
    message = _t("cli.invalid_positive_days", _detect(""))
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError(message)
    return parsed


def validate_port(
    raw: object,
    name: str = "port",
    *,
    default: int | None = None,
    allow_zero: bool = False,
) -> int:
    """Valida un puerto TCP según el rango permitido sin conversiones ambiguas.

    Permite 0..65535 si allow_zero=True (servidores locales/efímeros de prueba),
    o 1..65535 si allow_zero=False (proxy y servicios direccionables).
    Ausencia (raw is None) usa `default` si se especificó; texto, fracciones,
    booleanos, negativos o valores fuera de rango fallan de forma controlada
    con InvalidConfiguration.
    """
    min_port = 0 if allow_zero else 1
    if raw is None:
        if default is None:
            raise InvalidConfiguration(f"{name} es obligatorio")
        raw = default
    if isinstance(raw, bool):
        raise InvalidConfiguration(f"{name} debe ser un puerto entero entre {min_port} y 65535")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise InvalidConfiguration(f"{name} debe ser un puerto entero entre {min_port} y 65535")
        try:
            value = int(text)
        except (TypeError, ValueError) as exc:
            raise InvalidConfiguration(f"{name} debe ser un puerto entero entre {min_port} y 65535") from exc
    else:
        raise InvalidConfiguration(f"{name} debe ser un puerto entero entre {min_port} y 65535")

    if not (min_port <= value <= 65535):
        raise InvalidConfiguration(f"{name} debe ser un puerto entero entre {min_port} y 65535")
    return value


def port_from_env(name: str, default: int, *, allow_zero: bool = False) -> int:
    """Lee y valida un puerto de entorno con un error de arranque controlado."""
    try:
        return validate_port(os.environ.get(name), name, default=default,
                             allow_zero=allow_zero)
    except InvalidConfiguration as exc:
        # Los entrypoints importan sus constantes antes de poder entrar en main().
        # SystemExit evita un traceback de importación y deja un diagnóstico útil.
        raise SystemExit(f"configuración inválida: {exc}") from None


def validate_mapping_toml(raw: object, section: str) -> None:
    """Validate the exact string-to-string shape of an identity/team map."""
    if not isinstance(raw, str):
        raise InvalidConfiguration("TOML must be text")
    if not raw.strip():
        return
    try:
        document = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise InvalidConfiguration("invalid TOML") from exc
    mapping = document.get(section)
    if not isinstance(mapping, dict):
        raise InvalidConfiguration(f"[{section}] must be a table")
    if any(name != section for name in document):
        raise InvalidConfiguration(f"only [{section}] is supported")
    if any(not isinstance(key, str) or not key.strip()
           or not isinstance(value, str) or not value.strip()
           for key, value in mapping.items()):
        raise InvalidConfiguration(f"[{section}] must contain non-empty strings")


def parse_mapping_toml(raw: str, section: str) -> dict[str, str]:
    """Valida y extrae un mapa clave-valor de un documento TOML."""
    if not raw or not raw.strip():
        return {}
    validate_mapping_toml(raw, section)
    return {
        str(k).strip(): str(v).strip()
        for k, v in tomllib.loads(raw).get(section, {}).items()
        if str(k).strip() and str(v).strip()
    }


def load_mapping_file(env_var: str, default_filename: str, section: str) -> dict[str, str]:
    """Carga un fichero de mapeo TOML desde el entorno o el directorio de configuración."""
    from governance_ai.core.platform import config_dir, set_private_permissions

    path = Path(os.environ.get(env_var, str(config_dir() / default_filename)))
    try:
        if path.exists():
            set_private_permissions(path)
            if path.parent.exists():
                set_private_permissions(path.parent, is_dir=True)
        with open(path, "rb") as f:
            raw = f.read().decode("utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise InvalidConfiguration(f"{path.name or default_filename}: no se puede leer") from exc
    return parse_mapping_toml(raw, section)


def positive_int_env(
    name: str,
    default: int,
    maximum: int | None = None,
    *,
    strict: bool = True,
    env: Mapping[str, str] | None = None,
) -> int:
    """Lee y valida una variable de entorno como un entero positivo >= 1."""
    raw = (os.environ if env is None else env).get(name)
    if raw is None or (not strict and not str(raw).strip()):
        val = default
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            if not strict:
                return default
            raise ValueError(f"{name} must be a positive integer") from exc
        if val < 1:
            if not strict:
                return default
            raise ValueError(f"{name} must be a positive integer")
    if maximum is not None and val > maximum:
        if not strict:
            return maximum
        raise ValueError(f"{name} must not exceed {maximum}")
    return val


def positive_float_env(
    name: str,
    default: float,
    *,
    allow_zero: bool = False,
    strict: bool = True,
    env: Mapping[str, str] | None = None,
) -> float:
    """Lee y valida una variable de entorno como un flotante finito > 0 (o >= 0 si allow_zero)."""
    raw = (os.environ if env is None else env).get(name)
    if raw is None or (not strict and not str(raw).strip()):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        if not strict:
            return default
        raise ValueError(f"{name} must be a finite positive number") from exc
    if not math.isfinite(value):
        if not strict:
            return default
        raise ValueError(f"{name} must be a finite positive number")
    if value < 0 or (value == 0 and not allow_zero):
        if not strict:
            return default
        raise ValueError(f"{name} must be a finite positive number")
    return value


def required_env(name: str, hint: str = "ver cabecera de este script") -> str:
    """Obtiene una variable de entorno requerida o termina el proceso con error descriptivo."""
    val = os.environ.get(name)
    if not val:
        raise SystemExit(f"falta {name} en el entorno ({hint})")
    return val


def parse_iso_datetime(val: Any) -> datetime.datetime | None:
    """Parsea una fecha/hora en formato ISO, timestamp numérico o sufijo Z."""
    if not val:
        return None
    if isinstance(val, datetime.datetime):
        return val if val.tzinfo is not None and val.utcoffset() is not None else None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        try:
            seconds = float(val)
            if abs(seconds) >= 100_000_000_000:
                seconds /= 1000.0
            return datetime.datetime.fromtimestamp(seconds, tz=datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if len(s) > 5 and (s[-5] == "+" or s[-5] == "-") and ":" not in s[-5:]:
        s = s[:-2] + ":" + s[-2:]
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        return dt
    except Exception:
        return None


def parse_positive_decimal(val: Any) -> Decimal | None:
    """Parsea un número Decimal no negativo y finito, o None."""
    if val is None or val == "":
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() and d >= Decimal("0") else None
    except Exception:
        return None


def safe_decimal(val: Any, default: Decimal = Decimal(0)) -> Decimal:
    """Parsea un número Decimal exacto y finito; devuelve default ante valores nulos o inválidos."""
    if val is None or val == "":
        return default
    try:
        parsed = Decimal(str(val))
        return parsed if parsed.is_finite() else default
    except Exception:
        return default


def redact_secrets(text: str, *secrets: str | None) -> str:
    """Oculta credenciales en cadenas de texto."""
    res = text
    for sec in secrets:
        if sec and len(sec) >= 3:
            res = res.replace(sec, "***")
    return res


def credential_state(
    keys: tuple[str, ...] | list[str],
    env: dict[str, str] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Devuelve (completo, faltantes), distinguiendo ausente de parcial."""
    environ = os.environ if env is None else env
    values = {key: environ.get(key) for key in keys}
    if not any(value not in (None, "") for value in values.values()):
        return False, ()
    missing = tuple(key for key, value in values.items()
                    if not isinstance(value, str) or not value.strip())
    return not missing, missing


def provider_arg_parser(
    *,
    prefixes_help: str | None = None,
) -> argparse.ArgumentParser:
    """Parser estándar para comandos de sincronización de proveedores."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=positive_int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--force", action="store_true",
        help="reescribir aunque el coste no haya cambiado desde el último sync",
    )
    if prefixes_help is not None:
        parser.add_argument("--prefixes", help=prefixes_help)
    return parser
