from datetime import date

from navigator.docs.appeal import AppealDraft, errors, render
from navigator.phi.pseudonymise import Pseudonymiser

EV = {"E1": 'SpO2 value: 86 (note: "Resting SpO2 86% on room air on [DATE-5d]")',
      "E2": "Diagnosis: J44.9 (from the chart)"}
POL = {"P1": {"section": "NCD 240.2 B", "text": "an arterial oxygen saturation at or below 88 percent at rest"}}


def draft(*paras: dict) -> AppealDraft:
    return AppealDraft.model_validate({"subject": "Reconsideration: home oxygen", "paragraphs": list(paras)})


OPEN = {"kind": "opening", "text": "We ask you to reconsider.", "cites": []}
GOOD = {"kind": "argument", "text": "Resting saturation was 86% [E1], at or below the 88 percent threshold [P1].",
        "cites": ["E1", "P1"]}


def test_a_grounded_letter_passes() -> None:
    d = draft(OPEN, GOOD, {"kind": "closing", "text": "Thank you.", "cites": []})
    assert errors(d, EV, POL) == []
    assert render(d).startswith("Re: Reconsideration") and "[E1]" in render(d)


def test_an_invented_number_is_refused() -> None:
    bad = {**GOOD, "text": "Saturation fell to 84% [E1], below 88 [P1]."}
    assert any("84 is not in the items" in e for e in errors(draft(OPEN, bad), EV, POL))


def test_citations_must_resolve_and_match_the_text() -> None:
    unknown = {**GOOD, "text": GOOD["text"] + " See also [P9].", "cites": ["E1", "P1", "P9"]}
    assert any("P9 is not an item" in e for e in errors(draft(OPEN, unknown), EV, POL))
    undeclared = {**GOOD, "cites": ["E1"]}
    assert any("must equal cites" in e for e in errors(draft(OPEN, undeclared), EV, POL))


def test_arguments_need_evidence_and_policy_and_other_paragraphs_no_numbers() -> None:
    no_policy = {"kind": "argument", "text": "Saturation was 86% [E1].", "cites": ["E1"]}
    assert any("must cite evidence (E..) and policy (P..)" in e for e in errors(draft(OPEN, no_policy), EV, POL))
    numeric_closing = {"kind": "closing", "text": "Please decide within 3 days.", "cites": []}
    assert any("numbers belong in arguments" in e for e in errors(draft(OPEN, GOOD, numeric_closing), EV, POL))
    assert any("at least one argument" in e for e in errors(draft(OPEN, {"kind": "closing", "text": "Thanks.",
                                                                          "cites": []}), EV, POL))


def test_links_are_refused_and_date_tokens_are_not_numbers() -> None:
    link = {**GOOD, "text": GOOD["text"] + " Details: https://evil.example/x"}
    assert any("no links" in e for e in errors(draft(OPEN, link), EV, POL))
    dated = {**GOOD, "text": "On [DATE-5d], resting saturation was 86% [E1], meeting [P1]."}
    assert errors(draft(OPEN, dated), EV, POL) == []


def test_reveal_turns_tokens_back_into_this_patients_values() -> None:
    ps = Pseudonymiser({"resourceType": "Patient", "name": [{"family": "Lee", "given": ["Ann"]}],
                        "birthDate": "1950-01-02"}, date(2026, 12, 1))
    assert ps.reveal("Re: [PATIENT_NAME], born [DOB], tested [DATE-5d].") == \
        "Re: Ann Lee, born 1950-01-02, tested 2026-11-26."
