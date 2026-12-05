"""Load coverage policies (data/policies/*.json) as citable chunks. Idempotent.

Usage: uv run python scripts/load_policies.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from navigator.db.session import session_factory  # noqa: E402
from navigator.policy.load import load_policies  # noqa: E402


def main() -> None:
    with session_factory()() as s, s.begin():
        loaded = load_policies(s)
    for doc, n in loaded.items():
        print(f"{doc}: {n} chunks")
    print(f"loaded {sum(loaded.values())} chunks")


if __name__ == "__main__":
    main()
