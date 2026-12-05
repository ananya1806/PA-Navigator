"""Save payer responses from the latest live run against our payer module as test fixtures.

Run a live case first (e.g. `make eval-golden` or the Phase 3 exit check); this exports what the real
br-payer returned for it: the CRD response naming our questionnaire, the DTR package (questionnaire +
pre-population ELM), and one PAS response per review action seen. The in-process workflow tests
replay these, so they track the real module, not a hand-written imitation.

Usage: uv run python scripts/record_module_fixtures.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402

from navigator.db.session import session_factory  # noqa: E402

OUT = ROOT / "tests" / "fixtures" / "payer" / "home-o2-medicare"
Q = "http://pa-navigator.example/fhir/Questionnaire/home-o2-medicare"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with session_factory()() as s:
        crd = s.execute(text("SELECT response_json FROM crd_results WHERE parsed->'questionnaires' ? :q "
                             "ORDER BY id DESC LIMIT 1"), {"q": Q}).scalar()
        dtr = s.execute(text("SELECT bundle_json FROM dtr_packages WHERE questionnaire_url = :q "
                             "ORDER BY id DESC LIMIT 1"), {"q": Q}).scalar()
        pas = s.execute(text("SELECT DISTINCT ON (review_action) review_action, response_json FROM submissions "
                             "WHERE review_action IS NOT NULL ORDER BY review_action, created_at DESC")).all()
    if crd is None or dtr is None:
        raise SystemExit("no live run of the HomeOxygenMedicare module in the database yet")
    (OUT / "crd-order-sign.response.json").write_text(json.dumps(crd, indent=1) + "\n")
    (OUT / "dtr-canonical.response.json").write_text(json.dumps(dtr, indent=1) + "\n")
    for action, body in pas:
        (OUT / f"pas-{action}.response.json").write_text(json.dumps(body, indent=1) + "\n")
    print(f"wrote CRD, DTR and PAS ({', '.join(a for a, _ in pas)}) fixtures to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
