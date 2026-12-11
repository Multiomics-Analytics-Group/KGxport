"""KGX value encoding and property typing."""

from __future__ import annotations

import math

import pytest

from kgxport.kgx.encode import (biolink_category, biolink_predicate, class_label_to_name,
                                class_name_to_label, is_missing, local_name, parse_bool,
                                slot_label_to_name, to_list, tsv_cell)
from kgxport.kgx.schema import PropertySchema


@pytest.mark.parametrize("raw,expected", [
    ("Drug", "biolink:Drug"), ("biolink:Drug", "biolink:Drug"), ("", "biolink:NamedThing"),
    (None, "biolink:NamedThing"), ("MONDO:0000001", "MONDO:0000001"), (" Gene ", "biolink:Gene"),
])
def test_biolink_category(raw, expected):
    assert biolink_category(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("treats", "biolink:treats"), ("biolink:treats", "biolink:treats"),
    ("gene associated with condition", "biolink:gene_associated_with_condition"),
    ("", "biolink:related_to"), ("RO:0002434", "RO:0002434"),
])
def test_biolink_predicate(raw, expected):
    assert biolink_predicate(raw) == expected


def test_names_round_trip():
    assert class_label_to_name("gene or gene product") == "GeneOrGeneProduct"
    assert class_label_to_name("RNA product") == "RNAProduct"
    assert class_label_to_name("Drug") == "Drug"
    assert class_name_to_label("ChemicalEntity") == "chemical entity"
    assert slot_label_to_name("biolink:gene associated with condition") == \
        "gene_associated_with_condition"
    assert local_name("biolink:treats") == "treats"


@pytest.mark.parametrize("raw,expected", [
    (None, []), ("", []), ("a|b||c", ["a", "b", "c"]), (["a", None, ""], ["a"]),
    (("x",), ["x"]), ('["a","b"]', ["a", "b"]), (float("nan"), []), ("[not json", ["[not json"]),
])
def test_to_list(raw, expected):
    assert to_list(raw) == expected


def test_tsv_cell_escapes_and_lowercases_booleans():
    assert tsv_cell(True) == "true"
    assert tsv_cell([True, False]) == "true|false"
    assert tsv_cell("a\tb\nc\rd") == "a b c d"
    assert tsv_cell(None) == ""
    assert tsv_cell(float("nan")) == ""
    assert tsv_cell({"b": 1, "a": 2}) == '{"a": 2, "b": 1}'


def test_parse_bool_and_missing():
    assert parse_bool("TRUE") is True and parse_bool("0") is False
    assert parse_bool("maybe") is None and parse_bool("") is None
    assert is_missing([]) and is_missing("  ") and is_missing(math.nan) and not is_missing(0)


def test_schema_defaults_cast_kgx_lists_and_booleans():
    s = PropertySchema()
    assert s.cast("category", "biolink:Drug|biolink:ChemicalEntity") == [
        "biolink:Drug", "biolink:ChemicalEntity"]
    assert s.cast("negated", "False") is False
    assert s.cast("data_model_violations", "") == []
    assert s.cast("unknown", 3) == "3"


def test_schema_overrides_and_bad_type():
    s = PropertySchema({"score": "float", "n": "int", "tags": "int[]"})
    assert s.cast("score", "0.25") == 0.25
    assert s.cast("n", "4.0") == 4 and s.cast("n", "x") is None
    assert s.cast("tags", "1|2|x") == [1, 2]
    assert s.cast("score", ["0.5", "0.7"]) == 0.5
    assert s.is_list("tags") and not s.is_list("score")
    with pytest.raises(ValueError):
        PropertySchema({"x": "complex"})


def test_schema_infer_widens_and_detects_lists():
    s = PropertySchema()
    s.infer([{"a": "1", "b": 1, "c": [1, 2], "d": "true", "e": ""},
             {"a": "x", "b": 2.5, "c": [3], "d": "false", "e": None}])
    assert s.type_of("a") == "str"
    assert s.type_of("b") == "float"
    assert s.type_of("c") == "int[]"
    assert s.type_of("d") == "bool"
    assert s.type_of("e") == "str"
    assert s.copy().types == s.types


def test_schema_from_profile_types_slots(mini_profile):
    s = PropertySchema(profile=mini_profile)
    assert s.type_of("negated") == "bool"
    assert s.type_of("score") == "float"   # typeof chain score type -> float type -> float
    assert s.type_of("count") == "int"
    assert s.type_of("publications") == "str[]"
    assert s.knows("knowledge_level")
