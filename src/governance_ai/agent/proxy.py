"""Load native user configuration and start the OTLP proxy."""
from __future__ import annotations

from governance_ai.core.platform import apply_env_file


def main() -> int:
    apply_env_file()
    # Import after loading env: proxy constants intentionally bind at import time.
    from governance_ai.agent import proxy_runtime
    return proxy_runtime.serve()


if __name__ == "__main__":
    raise SystemExit(main())

