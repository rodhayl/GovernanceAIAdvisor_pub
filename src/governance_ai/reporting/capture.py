"""Thread-safe stdout/stderr capture utilities for in-process CLI/report execution."""
from __future__ import annotations

import contextlib
import io
import threading
from typing import Any, Callable

_CAPTURE_LOCK = threading.RLock()


@contextlib.contextmanager
def capture_output(stream: io.StringIO | None = None):
    """Thread-safely redirects stdout and stderr to a StringIO stream."""
    if stream is None:
        stream = io.StringIO()
    with _CAPTURE_LOCK, contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        yield stream


def capture_run(
    fn: Callable[..., Any],
    *args: Any,
    on_error: Callable[[Exception], int | None] | str | None = None,
    empty_fallback: str = "",
    **kwargs: Any,
) -> tuple[int, str]:
    """Execute a callable in-process while capturing stdout and stderr thread-safely.

    Handles SystemExit gracefully, catches exceptions with an optional on_error
    callback (or prints exception name/message), and returns (exit_code, output_text).
    """
    stream = io.StringIO()
    rc = 0
    with capture_output(stream):
        try:
            res = fn(*args, **kwargs)
            rc = int(res or 0) if isinstance(res, (int, type(None))) else 0
        except SystemExit as exc:
            if isinstance(exc.code, str) and exc.code:
                print(exc.code)
            rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        except Exception as exc:  # noqa: BLE001
            if callable(on_error):
                err_rc = on_error(exc)
                rc = int(err_rc) if isinstance(err_rc, int) else 1
            elif on_error is not None:
                print(str(on_error))
                rc = 1
            else:
                print(f"{type(exc).__name__}: {exc}")
                rc = 1
    output = stream.getvalue().strip()
    if not output and empty_fallback:
        output = empty_fallback
    return int(rc or 0), output


def make_report_error_handler(t_fn: Callable[..., str] | None = None) -> Callable[[Exception], int]:
    """Generates a standard error handler for reporting CLI capture runs."""
    def _on_error(exc: Exception) -> int:
        if isinstance(exc, (OSError, TimeoutError, ValueError)):
            if t_fn is not None:
                print(t_fn("cli.report_unavailable", error=str(exc)))
            else:
                from governance_ai.core.i18n import t_default
                print(t_default("cli.report_unavailable", error=str(exc)))
            return 1
        raise exc
    return _on_error

