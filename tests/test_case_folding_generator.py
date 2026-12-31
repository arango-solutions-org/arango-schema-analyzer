"""The case-folding table generator reads only CaseFolding.txt (issue #70, U8 Option A).

A synthetic excerpt in the file's real format: the generated table must not depend on
the interpreter, so neither does this test.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "generate_case_folding", Path(__file__).resolve().parents[1] / "scripts" / "generate_case_folding.py"
)
assert _SPEC is not None and _SPEC.loader is not None
gen = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gen)

EXCERPT = b"""# CaseFolding-16.0.0.txt
# Date: 2024-04-30
#
0041; C; 0061; # LATIN CAPITAL LETTER A
0049; C; 0069; # LATIN CAPITAL LETTER I
0049; T; 0131; # LATIN CAPITAL LETTER I
00DF; F; 0073 0073; # LATIN SMALL LETTER SHARP S
1E9E; F; 0073 0073; # LATIN CAPITAL LETTER SHARP S
1E9E; S; 00DF; # LATIN CAPITAL LETTER SHARP S
FB01; F; 0066 0069; # LATIN SMALL LIGATURE FI
"""


def test_the_table_is_full_folding_with_its_unicode_version_and_source_hash():
    table = json.loads(gen.build(EXCERPT))
    assert table["unicodeVersion"] == "16.0.0"
    assert table["sourceSha256"] == hashlib.sha256(EXCERPT).hexdigest()
    assert table["statuses"] == ["C", "F"]
    assert table["fold"] == {"0041": "a", "0049": "i", "00DF": "ss", "1E9E": "ss", "FB01": "fi"}


def test_simple_and_turkic_foldings_are_left_out():
    fold = json.loads(gen.build(EXCERPT))["fold"]
    assert fold["0049"] == "i"  # C, not T's dotless i
    assert fold["1E9E"] == "ss"  # F, not S's single sharp s


def test_the_same_file_gives_the_same_bytes():
    assert gen.build(EXCERPT) == gen.build(EXCERPT)
    assert gen.build(EXCERPT).isascii()


@pytest.mark.parametrize(
    "raw",
    [b"0041; C; 0061; # no header\n", EXCERPT + b"0041; F; 0062; # a second folding\n"],
    ids=["no-version", "two-foldings"],
)
def test_a_file_that_is_not_one_casefolding_txt_is_refused(raw):
    with pytest.raises(ValueError):
        gen.build(raw)
