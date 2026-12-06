"""Generate this machine's SMART Backend Services key for authenticating to a payer. Idempotent.

Writes infra/payer-auth/ (git-ignored): smart-key.pem (private, chmod 600, never leaves this machine),
smart-key.kid, and smart-jwks.json (public: what you register with the payer). Prints the JWKS.

  uv run python scripts/smart_keys.py [--rotate]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from navigator.payer.smart import load_key, new_key, private_pem, public_jwks  # noqa: E402

DIR = ROOT / "infra" / "payer-auth"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rotate", action="store_true", help="replace an existing key")
    args = ap.parse_args()
    pem, kid_file, jwks_file = DIR / "smart-key.pem", DIR / "smart-key.kid", DIR / "smart-jwks.json"
    if pem.exists() and not args.rotate:
        key, kid = load_key(pem)
    else:
        DIR.mkdir(parents=True, exist_ok=True)
        key, kid = new_key(), str(uuid.uuid4())
        fd = os.open(pem, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(private_pem(key))
        kid_file.write_text(kid + "\n")
    jwks = public_jwks(key, kid)
    jwks_file.write_text(json.dumps(jwks, indent=1) + "\n")
    print(json.dumps(jwks))


if __name__ == "__main__":
    main()
