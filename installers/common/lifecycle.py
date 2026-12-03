#!/usr/bin/env python3
"""Source-checkout front door for the canonical lifecycle module."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from governance_ai.lifecycle import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
