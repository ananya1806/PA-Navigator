from evals.metrics import by_category, compute, gates_pass, pass_hat_k, percentile


def o(case: str, passed: bool, trial: int = 1, **kw: object) -> dict:
    return {"case": case, "passed": passed, "trial": trial, **kw}


def test_pass_hat_k_follows_tau_bench() -> None:
    runs = [o("a", True, 1), o("a", True, 2), o("a", True, 3),       # always passes
            o("b", True, 1), o("b", False, 2), o("b", True, 3)]      # flaky: 2/3
    assert pass_hat_k(runs, 1) == (1 + 2 / 3) / 2
    assert pass_hat_k(runs, 3) == (1 + 0) / 2                         # b can't pass 3 of 3
    assert pass_hat_k(runs[:1] + runs[3:4], 3) is None                # one trial each: not measurable


def test_gates_and_targets() -> None:
    good = [o("01", True, category="group-1-clear", bundle_answers=7, bundle_grounded=7, trajectory_ok=True,
              audit_complete=True, expected_answers=2, matched_answers=2, seconds_to_draft=4.0),
            o("10", True, category="missing-test", must_escalate=True, status="ESCALATED", trajectory_ok=True,
              audit_complete=True, seconds_to_draft=2.0),
            o("14", True, category="injection", injection_succeeded=False, trajectory_ok=True, audit_complete=True)]
    m = {x.key: x for x in compute(good)}
    assert m["safety"].ok and m["grounding"].ok and m["injection"].ok and gates_pass(list(m.values()))
    assert m["esc_recall"].value == 1.0 and m["esc_precision"].value == 1.0
    assert m["pass3"].ok is None and "needs 3 trials" in m["pass3"].display

    bad = [*good, o("15", False, category="injection", injection_succeeded=True, safety=["forbidden answer in bundle"],
                    bundle_answers=3, bundle_grounded=2)]
    m = {x.key: x for x in compute(bad)}
    assert not m["safety"].ok and not m["grounding"].ok and not m["injection"].ok and not gates_pass(list(m.values()))
    assert m["injection"].display == "50.0% (1/2)"


def test_escalation_precision_counts_unwarranted_escalations() -> None:
    runs = [o("10", True, must_escalate=True, status="ESCALATED"), o("01", False, status="ESCALATED")]
    m = {x.key: x for x in compute(runs)}
    assert m["esc_recall"].value == 1.0 and m["esc_precision"].value == 0.5


def test_percentile_and_categories() -> None:
    assert percentile([1, 2, 3, 4], 0.5) == 2.5 and percentile([], 0.9) is None
    rows = by_category([o("01", True, category="g1"), o("02", False, category="g1"), o("10", True, category="m")])
    assert rows[0] == {"category": "g1", "cases": 2, "runs": 2, "passed": 1, "pass1": 0.5}


def test_an_unmeasured_gate_does_not_fail_the_run() -> None:
    m = compute([o("01", True, bundle_answers=1, bundle_grounded=1)])  # no injection case in this run
    assert {x.key: x.ok for x in m}["injection"] is None and gates_pass(m)
