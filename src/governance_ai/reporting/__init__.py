"""Cost, budget and pilot reporting services."""
import argparse

from governance_ai.core.validation import positive_int
from governance_ai.reporting.capture import _CAPTURE_LOCK, capture_output, capture_run


def add_reporting_args(
    parser: argparse.ArgumentParser,
    *,
    days: bool = True,
    default_days: int = 30,
    json_flag: bool = True,
    json_help: str | None = None,
) -> None:
    """Añade argumentos comunes de informes (--days, --json) a un parser."""
    if days:
        parser.add_argument("--days", type=positive_int, default=default_days)
    if json_flag:
        if json_help is not None:
            parser.add_argument("--json", action="store_true", help=json_help)
        else:
            parser.add_argument("--json", action="store_true")


__all__ = ["_CAPTURE_LOCK", "add_reporting_args", "capture_output", "capture_run"]
