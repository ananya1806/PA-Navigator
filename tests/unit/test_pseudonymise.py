from __future__ import annotations

from datetime import date

from navigator.phi.pseudonymise import Pseudonymiser, contains_identifier

PATIENT = {"resourceType": "Patient", "id": "p1", "name": [{"family": "Okafor", "given": ["Grace", "Ada"]}],
           "identifier": [{"system": "urn:example:mrn", "value": "778812"}],
           "telecom": [{"system": "phone", "value": "555-201-7788"}], "birthDate": "1948-03-09",
           "address": [{"line": ["14 Birch Lane"], "city": "Dayton", "postalCode": "45402"}]}
ANCHOR = date(2026, 12, 1)
TEXT = ("Grace Okafor (MRN 778812), DOB 1948-03-09, seen 11/26/2026 with Dr. Patel. "
        "Lives at 14 Birch Lane, Dayton. Call 555-201-7788 or grace.o@example.com. "
        "Resting SpO2 86% on room air. Okafor reports dyspnea.")


def test_patient_identifiers_and_patterns_are_replaced() -> None:
    p = Pseudonymiser(PATIENT, ANCHOR).apply(TEXT)
    for leaked in ("Grace", "Okafor", "778812", "1948-03-09", "Patel", "Birch", "Dayton", "555-201-7788",
                   "example.com"):
        assert leaked not in p.text, leaked
    assert "[PATIENT_NAME]" in p.text and "[DOB]" in p.text and "[DATE-5d]" in p.text
    assert "Resting SpO2 86% on room air." in p.text  # clinical content untouched


def test_offsets_map_back_to_the_original() -> None:
    p = Pseudonymiser(PATIENT, ANCHOR).apply(TEXT)
    q = "Resting SpO2 86% on room air"
    a, b = p.to_original_span(p.text.index(q), p.text.index(q) + len(q))
    assert TEXT[a:b] == q
    tok = "[PATIENT_NAME]"
    a, b = p.to_original_span(p.text.index(tok), p.text.index(tok) + len(tok))
    assert TEXT[a:b] == "Grace Okafor"
    assert p.reveal(p.text) == TEXT


def test_leak_check_finds_identifiers_word_bounded() -> None:
    ids = Pseudonymiser(PATIENT, ANCHOR).identifiers()
    assert contains_identifier("note for okafor", ids) == "Okafor"
    assert contains_identifier("annual graceful review", ids) is None
    assert contains_identifier(Pseudonymiser(PATIENT, ANCHOR).apply(TEXT).text, ids) is None


def test_very_old_ages_are_generalised() -> None:
    p = Pseudonymiser(PATIENT, ANCHOR).apply("A 93 year old with COPD; 71 yo spouse.")
    assert "[AGE>89]" in p.text and "93" not in p.text and "71 yo" in p.text
