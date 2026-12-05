import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from navigator.fhir.canonical import canonical_json, content_hash

json_scalars = st.none() | st.booleans() | st.integers() | st.text() | st.floats(allow_nan=False, allow_infinity=False)
json_values = st.recursive(json_scalars, lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(), c, max_size=4),
                           max_leaves=20)


@given(st.dictionaries(st.text(), json_values, max_size=8))
def test_hash_is_independent_of_key_order(d: dict) -> None:
    reversed_d = dict(reversed(list(d.items())))
    assert content_hash(d) == content_hash(reversed_d)


def test_hash_changes_when_content_changes() -> None:
    assert content_hash({"a": 1}) != content_hash({"a": 2})


def test_canonical_form_is_compact_utf8() -> None:
    assert canonical_json({"b": "é", "a": [1, 2]}) == '{"a":[1,2],"b":"é"}'.encode()


def test_nan_is_rejected() -> None:
    with pytest.raises(ValueError):
        canonical_json({"x": math.nan})
