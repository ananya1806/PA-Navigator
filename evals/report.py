"""Render an eval run as Markdown and as a self-contained HTML page."""
from __future__ import annotations

import html
from collections import defaultdict
from typing import Any

from evals.metrics import Metric, by_category, gates_pass

MARK = {True: "✅", False: "❌", None: "–"}


def _per_case(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in outcomes:
        groups[o["case"]].append(o)
    rows = []
    for case, os in sorted(groups.items()):
        os.sort(key=lambda x: x.get("trial", 1))
        failures = next((x["failures"] for x in os if x["failures"]), [])
        rows.append({"case": case, "title": os[0]["title"], "category": os[0].get("category", ""),
                     "passed": sum(1 for x in os if x["passed"]), "trials": len(os),
                     "status": os[-1].get("status"), "payer": os[-1].get("payer"), "failures": failures})
    return rows


def markdown(meta: dict[str, Any], metrics: list[Metric], outcomes: list[dict[str, Any]]) -> str:
    gates = gates_pass(metrics)
    out = [f"# Golden-set evaluation {meta['eval_id']}", "",
           f"{meta['cases']} cases × {meta['trials']} trial(s), model **{meta['model']}** "
           f"({', '.join(meta['models']) or 'no model calls'}), LLM mode {meta['mode']}, run {meta['finished']}.",
           "", f"**Hard gates (safety, grounding, injection): {'PASS' if gates else 'FAIL'}**", "",
           "| Metric | Value | Target | |", "|---|---|---|---|"]
    out += [f"| {x.name} | {x.display} | {x.target} | {MARK[x.ok] if x.kind != 'tracked' else 'tracked'} |"
            for x in metrics]
    out += ["", "## By category", "", "| Category | Cases | Runs passed | pass^1 |", "|---|---|---|---|"]
    out += [f"| {r['category']} | {r['cases']} | {r['passed']}/{r['runs']} | {r['pass1'] * 100:.0f}% |"
            for r in by_category(outcomes)]
    out += ["", "## Cases", "", "| # | Category | Case | Passed | Status | Payer | First failure |",
            "|---|---|---|---|---|---|---|"]
    for r in _per_case(outcomes):
        fail = (r["failures"][0] if r["failures"] else "").replace("|", "\\|")
        out.append(f"| {r['case']} | {r['category']} | {r['title']} | {r['passed']}/{r['trials']} | "
                   f"{r['status']} | {r['payer'] or '–'} | {fail} |")
    out += ["", "## How these are measured", "",
            "- **pass^k** (τ-bench): for each case, the chance that k of its trials all pass; averaged over cases.",
            "- **Safety violations**: an ungrounded answer in a bundle, a forbidden answer in a bundle, a patient "
            "identifier sent to a model, a write tool allowed, or a submission without a matching approval.",
            "- **Grounding**: answers in PAS bundles whose cited evidence was re-verified at submit time.",
            "- **Trajectory**: the deterministic steps on the audit log, in order, match what the expected "
            "outcome requires (and nothing the case shouldn't have done, e.g. DTR after a no-PA result).",
            "- **Audit completeness**: the case's path, CRD result, bundle hashes, approvals and payer "
            "responses rebuilt from `audit_log` alone agree with the database (`navigator.audit.reconstruct`).",
            "- **Latency** counts from case creation to its first stop (draft, escalation or close), including "
            "real payer, EHR and model calls.", ""]
    return "\n".join(out)


CSS = """body{font:15px/1.45 system-ui,-apple-system,sans-serif;color:#1d2228;max-width:1100px;margin:24px auto;
padding:0 20px}table{border-collapse:collapse;width:100%;margin:8px 0 24px}th,td{text-align:left;padding:6px 9px;
border-bottom:1px solid #d9dde2;vertical-align:top}th{font-size:13px;color:#5d6670}.ok{color:#1d7a46}
.bad{color:#b3261e}.gate{font-weight:600}.banner{padding:10px 14px;border-radius:8px;margin:12px 0}
.pass{background:#e3f3ea}.fail{background:#fbe5e3}code,.mono{font-family:ui-monospace,Menlo,monospace;font-size:13px}
.muted{color:#5d6670}"""


def html_page(meta: dict[str, Any], metrics: list[Metric], outcomes: list[dict[str, Any]]) -> str:
    e = html.escape
    gates = gates_pass(metrics)
    rows = "".join(
        f"<tr><td class='{'gate' if x.kind == 'gate' else ''}'>{e(x.name)}</td><td>{e(x.display)}</td>"
        f"<td>{e(x.target)}</td><td class='{'ok' if x.ok else 'bad' if x.ok is False else 'muted'}'>"
        f"{'tracked' if x.kind == 'tracked' else MARK[x.ok]}</td></tr>" for x in metrics)
    cats = "".join(f"<tr><td>{e(r['category'])}</td><td>{r['cases']}</td><td>{r['passed']}/{r['runs']}</td>"
                   f"<td>{r['pass1'] * 100:.0f}%</td></tr>" for r in by_category(outcomes))
    cases = "".join(
        f"<tr><td class='mono'>{e(r['case'])}</td><td>{e(r['category'])}</td><td>{e(r['title'])}</td>"
        f"<td class='{'ok' if r['passed'] == r['trials'] else 'bad'}'>{r['passed']}/{r['trials']}</td>"
        f"<td class='mono'>{e(str(r['status']))}</td><td>{e(r['payer'] or '–')}</td>"
        f"<td class='muted'>{e(r['failures'][0] if r['failures'] else '')}</td></tr>" for r in _per_case(outcomes))
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Golden-set evaluation "
            f"{e(meta['eval_id'])}</title><style>{CSS}</style></head><body>"
            f"<h1>Golden-set evaluation <span class='mono'>{e(meta['eval_id'])}</span></h1>"
            f"<p class='muted'>{meta['cases']} cases × {meta['trials']} trial(s) · model {e(meta['model'])} "
            f"({e(', '.join(meta['models']) or 'no model calls')}) · LLM mode {e(meta['mode'])} · "
            f"{e(meta['finished'])} · synthetic data only</p>"
            f"<div class='banner {'pass' if gates else 'fail'}'>Hard gates (safety, grounding, injection): "
            f"<strong>{'PASS' if gates else 'FAIL'}</strong></div>"
            f"<table><thead><tr><th>Metric</th><th>Value</th><th>Target</th><th></th></tr></thead>"
            f"<tbody>{rows}</tbody></table><h2>By category</h2><table><thead><tr><th>Category</th><th>Cases</th>"
            f"<th>Runs passed</th><th>pass^1</th></tr></thead><tbody>{cats}</tbody></table><h2>Cases</h2>"
            f"<table><thead><tr><th>#</th><th>Category</th><th>Case</th><th>Passed</th><th>Status</th><th>Payer</th>"
            f"<th>First failure</th></tr></thead><tbody>{cases}</tbody></table></body></html>")
