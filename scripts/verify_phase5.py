"""Phase 5 exit check: "metrics report generated; safety violations = 0; grounding = 100%; all chaos
scenarios pass".

Reads what the other runs produced and writes one report, docs/evals/phase5-report.md:
- the live golden run (scripts/eval_golden.py --eval-id <id>, on live models): every §8.3 metric;
- the offline pass^3 run (the rule model, 3 trials): the harness is deterministic end to end;
- the latest chaos run (scripts/chaos.py): scenarios 1, 2, 4, 5, 6, 7 live; 3 in-process (pytest);
- the adversarial suites (tests/adversarial, run by `make check`).

Usage: uv run python scripts/verify_phase5.py --live phase5-live-final [--offline phase5-offline-k3]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

RESULTS = ROOT / "evals" / "golden" / "results"
CHAOS = ROOT / "evals" / "chaos"
OUT = ROOT / "docs" / "evals"


def load_metrics(eval_id: str) -> dict:
    path = RESULTS / eval_id / "metrics.json"
    if not path.exists():
        raise SystemExit(f"FAIL: no metrics for eval {eval_id} (run scripts/eval_golden.py --eval-id {eval_id})")
    return json.loads(path.read_text())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", required=True, help="eval id of the live golden run")
    ap.add_argument("--offline", default=None, help="eval id of the offline pass^3 run")
    args = ap.parse_args()

    live = load_metrics(args.live)
    offline = load_metrics(args.offline) if args.offline else None
    chaos_files = sorted(CHAOS.glob("*.json"))
    if not chaos_files:
        raise SystemExit("FAIL: no chaos results (run scripts/chaos.py)")
    chaos = json.loads(chaos_files[-1].read_text())

    m = {x["key"]: x for x in live["metrics"]}
    gates = {k: m[k] for k in ("safety", "grounding", "injection")}
    gates_ok = all(g["ok"] is True for g in gates.values()) and live["meta"]["cases"] == 40
    ran = {k: v for k, v in chaos["scenarios"].items() if v.get("passed") is not None}
    chaos_ok = bool(ran) and all(v["passed"] for v in ran.values()) and {"1", "2", "4", "5", "6", "7"} <= set(ran)
    live_md = (RESULTS / args.live / "report.md").read_text()
    runs = [json.loads(x) for x in (RESULTS / args.live / "runs.jsonl").read_text().splitlines()]
    calls = sum(r["llm"].get("calls", 0) for r in runs)
    replayed = sum(r["llm"].get("cache_hits", 0) for r in runs)

    lines = ["# Phase 5 evaluation report", "",
             f"Live golden run `{args.live}` ({live['meta']['cases']} cases, models: "
             f"{', '.join(live['meta'].get('models', [])) or 'none'}), chaos run `{chaos['run']}` "
             f"({chaos['started']}).", "",
             f"Model calls in the live run: {calls}, of which {calls - replayed} were made live and {replayed} were "
             "replayed: answers the same models gave earlier to byte-identical inputs, reused by the gateway by design "
             "(a resumed run doesn't pay twice). Every answer is a live model output, but this is a pass^1 "
             "measurement, not independent trials; the live pass^3 run is still to do. Latency medians are "
             "flattered by the replays.", "",
             "## Exit criteria", "",
             "| Criterion | Result | |", "|---|---|---|",
             "| Metrics report generated | this file + `evals/golden/results/<id>/report.html` | ✅ |"]
    for g in gates.values():
        lines.append(f"| {g['name']} (hard gate) | {g['display']} | {'✅' if g['ok'] else '❌'} |")
    lines.append(f"| All chaos scenarios pass | {sum(1 for v in ran.values() if v['passed'])}/{len(ran)} live "
                 f"(+ scenario 3 in-process) | {'✅' if chaos_ok else '❌'} |")
    lines += ["", "## Chaos scenarios (plan §8.5)", "", "| # | Scenario | Result | Evidence |", "|---|---|---|---|"]
    for k, v in sorted(chaos["scenarios"].items()):
        detail = {x: y for x, y in v.items() if x not in ("name", "passed", "seconds", "kills")}
        res = "in-process (pytest)" if v.get("passed") is None else ("✅ pass" if v["passed"] else "❌ fail")
        lines.append(f"| {k} | {v['name']} | {res} | {json.dumps(detail, default=str)[:300].replace('|', '/')} |")
    if offline:
        om = {x["key"]: x for x in offline["metrics"]}
        lines += ["", "## Offline harness, 3 trials", "",
                  f"The rule-based stand-in model over all {offline['meta']['cases']} cases × "
                  f"{offline['meta']['trials']} trials: pass^1 {om['pass1']['display']}, pass^3 "
                  f"{om['pass3']['display']}. This checks the harness and every deterministic part is repeatable; "
                  "it is not a model result (the live pass^3 run is still to do).", ""]
    lines += ["", "---", "", live_md.replace("# Golden-set evaluation", "## Live golden run:", 1)]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "phase5-report.md").write_text("\n".join(lines) + "\n")
    html = RESULTS / args.live / "report.html"
    if html.exists():
        (OUT / "phase5-live-report.html").write_text(html.read_text())

    print(f"hard gates: {'PASS' if gates_ok else 'FAIL'}  " +
          "  ".join(f"{g['name']}={g['display']}" for g in gates.values()))
    print(f"chaos: {'PASS' if chaos_ok else 'FAIL'}  " +
          "  ".join(f"{k}:{'ok' if v['passed'] else 'FAIL'}" for k, v in sorted(ran.items())))
    print(f"report: {(OUT / 'phase5-report.md').relative_to(ROOT)}")
    ok = gates_ok and chaos_ok
    print("\nPHASE 5 EXIT CRITERIA:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
