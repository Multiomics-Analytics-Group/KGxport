"""Node and edge attributes declared by a data model: units, numeric bounds and KGX columns."""

from __future__ import annotations

import pytest

from kgxport import BiolinkValidator, build_kgx, load_data_model
from kgxport.biolink import BiolinkProfile
from kgxport.datamodel import DataModel, DataModelError
from kgxport.kgx.io import read_columns, read_records

from ..conftest import FIXTURES

MODEL = FIXTURES / "ferm-model.yaml"


@pytest.fixture(scope="module")
def ferm() -> BiolinkProfile:
    return load_data_model(MODEL)


def test_unit_and_bounds_are_read_and_compiled(ferm):
    spec = ferm.edge_properties["ferments"]["days"]
    assert (spec.type, spec.unit, spec.minimum, spec.maximum) == ("integer", "days", 0.0, 365.0)
    mw = ferm.node_properties["Metabolite"]["molecular_weight"]   # written as min: 0
    assert (mw.minimum, mw.maximum, mw.unit) == (0.0, None, "g/mol")


def test_bounds_survive_a_profile_round_trip(ferm, tmp_path):
    again = BiolinkProfile.load_file(ferm.save(tmp_path / "p.json.gz"))
    assert again.node_properties["Metabolite"]["molecular_weight"].minimum == 0.0  # 0 is kept
    assert again.edge_properties["ferments"]["days"] == ferm.edge_properties["ferments"]["days"]


def test_unknown_spec_fields_are_ignored_when_loading(ferm):
    data = ferm.to_dict()
    data["edge_properties"]["ferments"]["days"]["from_a_newer_kgxport"] = 1
    assert BiolinkProfile.from_dict(data).edge_properties["ferments"]["days"].maximum == 365.0


@pytest.mark.parametrize("days,expected", [
    (3, []), ("3", []), (0, []), (365, []),
    (400, ["out_of_range"]), ("-1", ["out_of_range"]),
    ("3.5", ["invalid_type"]),                     # type is checked first
])
def test_out_of_range_is_a_warning(ferm, days, expected):
    v = BiolinkValidator(ferm)
    rec = v.annotate_edge({"subject": "S", "predicate": "ferm:ferments", "object": "O",
                           "days": days}, ("ferm:Microorganism",), ("ferm:Food",))
    assert rec["data_model_violations"] == expected
    assert rec["data_model_valid"] is True


def test_property_codes_checks_only_attributes(ferm):
    v = BiolinkValidator(ferm)
    assert v.property_codes({"days": 999}, predicate="ferments") == ["out_of_range"]
    assert v.property_codes({}, predicate="ferm:produces") == ["missing_required"]
    assert v.property_codes({"molecular_weight": -2}, categories=["ferm:Acid"]) == [
        "out_of_range"]                                           # inherited from Metabolite
    assert v.property_codes({"x": 1}, categories=["ferm:Gizmo"]) == []   # unknown type
    off = BiolinkValidator(ferm, check_properties=False)
    assert off.property_codes({"days": 999}, predicate="ferments") == []


def test_invalid_bound_is_rejected():
    with pytest.raises(DataModelError, match="minimum must be a number"):
        DataModel.from_dict({"node_types": {"A": {"properties": {"x": {"min": "low"}}}}})


def test_lint_reports_unusable_bounds():
    model = DataModel.from_dict({"node_types": {"A": {"id_prefixes": ["A"], "properties": {
        "name": {"type": "string", "min": 1},
        "age": {"type": "integer", "min": 10, "max": 5}}}}})
    warnings = model.lint()
    assert any("'name': minimum/maximum are only checked" in w for w in warnings)
    assert any("'age': minimum 10 > maximum 5" in w for w in warnings)


def test_declared_attributes_always_get_a_tsv_column(ferm, tmp_path):
    """An attribute missing from the first records is still written (not dropped)."""
    nodes = [{"id": "NCBITaxon:1", "category": "Microorganism"},
             {"id": "FOODON:1", "category": "Food"}]
    edges = [{"subject": "NCBITaxon:1", "predicate": "ferments", "object": "FOODON:1"},
             {"subject": "NCBITaxon:1", "predicate": "ferments", "object": "FOODON:1",
              "days": 3, "id": "e2"}]
    g = build_kgx(nodes, edges, tmp_path, validator=BiolinkValidator(ferm), column_sample=1)
    cols = read_columns(g.edges_path, "tsv")
    assert {"days", "yield_g_per_l", "evidence"} <= set(cols)
    assert cols.index("days") < cols.index("data_model_valid")
    assert {"gram_stain", "molecular_weight"} <= set(read_columns(g.nodes_path, "tsv"))
    assert [e.get("days") for e in read_records(g.edges_path)] == [None, "3"]
