"""Biolink profile compilation, subsumption and version resolution."""

from __future__ import annotations

import os
import time

import pytest

from kgxport.biolink import profile as profile_mod
from kgxport.biolink.profile import (BiolinkProfile, BiolinkProfileError, bundled_profile,
                                     compile_yaml, load_profile, profile_summary)
from kgxport.config import Settings

from ..conftest import FIXTURES


def test_compile_classes_predicates_and_flags(mini_profile):
    p = mini_profile
    assert p.version == "9.9.9"
    assert p.meta["sha256"] and p.meta["ref"] == "test"
    assert p.classes["ChemicalEntity"].parents == ("NamedThing", "ChemicalOrDrugOrTreatment")
    assert p.classes["Drug"].id_prefixes == ("CHEBI", "DRUGBANK")
    assert p.classes["OldThing"].deprecated and p.classes["AbstractThing"].abstract
    t = p.predicates["treats"]
    assert t.domain == ("ChemicalOrDrugOrTreatment",) and t.range == ("DiseaseOrPhenotypicFeature",)
    assert t.curie == "biolink:treats" and t.mixin and t.canonical
    assert p.predicates["causes"].domain == ("NamedThing",)   # inherited along is_a
    assert p.predicates["related_to_at_instance_level"].abstract
    assert p.predicates["old_predicate"].deprecated            # 'true' string flag
    assert p.predicates["affects"].inverse == "affected_by"    # made symmetric
    assert "species_context_qualifier" in p.qualifiers and "qualifier" not in p.qualifiers
    assert p.slot_enums["knowledge_level"] == "KnowledgeLevelEnum"
    assert p.enums["KnowledgeLevelEnum"] == {"knowledge_assertion", "prediction"}
    assert "negated" in p.slot_types and "treats" not in p.slot_types


def test_subsumption_with_mixins_and_unions(mini_profile):
    p = mini_profile
    assert p.satisfies(["biolink:Drug"], ["ChemicalOrDrugOrTreatment"])  # via mixin
    assert p.satisfies(["Disease"], ["GeneOrDisease"])                    # via union_of
    assert not p.satisfies(["PhenotypicFeature"], ["GeneOrDisease"])
    assert p.satisfies(["Gizmo"], []) and not p.satisfies(["Gizmo"], ["NamedThing"])
    assert p.is_subclass_of("Drug", "NamedThing")
    assert p.ancestors("drug")[:2] == ["ChemicalEntity", "ChemicalOrDrugOrTreatment"]
    assert p.ancestors("Gizmo") == []
    assert p.categories_mask(["Gizmo"]) == 0


def test_normalization_spellings(mini_profile):
    p = mini_profile
    assert p.normalize_class("chemical entity") == "ChemicalEntity"
    assert p.normalize_class("biolink:Drug") == "Drug"
    assert p.normalize_class("SIO:Drug") is None
    assert p.normalize_predicate("gene associated with condition") == "gene_associated_with_condition"
    assert p.normalize_predicate("RO:0002434") is None
    assert p.predicate("nope") is None


def test_save_load_round_trip(tmp_path, mini_profile):
    for name in ("p.json", "p.json.gz"):
        path = mini_profile.save(tmp_path / name)
        again = BiolinkProfile.load_file(path)
        assert again.to_dict() == mini_profile.to_dict()
        assert again.satisfies(["Drug"], ["ChemicalOrDrugOrTreatment"])


def test_load_file_errors(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text("{nope")
    with pytest.raises(BiolinkProfileError):
        BiolinkProfile.load_file(bad)
    with pytest.raises(BiolinkProfileError):
        compile_yaml("just: text")
    future = tmp_path / "f.json"
    future.write_text('{"meta": {"format": 999}}')
    with pytest.raises(BiolinkProfileError):
        BiolinkProfile.load_file(future)


def test_from_tables():
    p = BiolinkProfile.from_tables(
        {"Drug": ["ChemicalEntity"], "ChemicalEntity": ["NamedThing"], "Disease": ["NamedThing"]},
        [{"predicate": "biolink:treats", "domain": "ChemicalEntity", "range": ["Disease"]},
         {"predicate": "related_to"}],
        id_prefixes={"Drug": ["CHEBI"]}, meta={"biolink_version": "4.2.6"})
    assert p.version == "4.2.6" and p.meta["source"] == "tables"
    assert p.predicates["treats"].domain == ("ChemicalEntity",)
    assert p.satisfies(["Drug"], ["ChemicalEntity"])
    assert p.predicates["related_to"].domain == ()


def test_bundled_profile_is_real_biolink():
    p = bundled_profile()
    assert p.version.count(".") == 2 and len(p.predicates) > 100
    assert p.satisfies(["biolink:SmallMolecule"], p.predicates["treats"].domain)
    assert summary_keys() <= set(profile_summary(p))


def summary_keys():
    return {"biolink_version", "ref", "source", "sha256", "n_classes", "n_predicates"}


# ---------------------------------------------------------------------- resolution
def _settings(tmp_path, **kw):
    s = Settings()
    s.cache_dir = tmp_path
    s.biolink_url = "https://example.invalid/{ref}/biolink-model.yaml"
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_resolve_bundled_and_path(tmp_path):
    assert load_profile("bundled", settings=_settings(tmp_path)).version == bundled_profile().version
    yaml_path = str(FIXTURES / "mini-biolink.yaml")
    assert load_profile(yaml_path, settings=_settings(tmp_path)).version == "9.9.9"


def test_resolve_downloads_compiles_and_caches(tmp_path, monkeypatch):
    calls = []
    text = (FIXTURES / "mini-biolink.yaml").read_text()

    def fake_download(url, timeout=60.0):
        calls.append(url)
        return text

    monkeypatch.setattr(profile_mod, "_download", fake_download)
    s = _settings(tmp_path)
    p = load_profile("master", settings=s)
    assert p.version == "9.9.9" and p.meta["ref"] == "master"
    assert calls == ["https://example.invalid/master/biolink-model.yaml"]
    profile_mod.clear_profile_cache()
    load_profile("master", settings=s)          # fresh disk cache: no download
    assert len(calls) == 1
    cache = next((tmp_path / "biolink").glob("*.json.gz"))
    old = time.time() - 48 * 3600
    os.utime(cache, (old, old))
    profile_mod.clear_profile_cache()
    load_profile("master", settings=s)          # expired TTL: re-download
    assert len(calls) == 2
    load_profile("1.2.3", settings=s)           # pinned tag tries v-prefixed ref first
    assert calls[-1].endswith("/v1.2.3/biolink-model.yaml")


def test_resolve_master_falls_back_when_offline(tmp_path, monkeypatch, caplog):
    def boom(url, timeout=60.0):
        raise OSError("offline")

    monkeypatch.setattr(profile_mod, "_download", boom)
    p = load_profile("master", settings=_settings(tmp_path))
    assert p.version == bundled_profile().version
    assert "falling back" in caplog.text


def test_resolve_pinned_tag_raises_offline_unless_bundled(tmp_path, monkeypatch):
    def boom(url, timeout=60.0):
        raise OSError("offline")

    monkeypatch.setattr(profile_mod, "_download", boom)
    with pytest.raises(BiolinkProfileError):
        load_profile("1.0.0", settings=_settings(tmp_path))
    snap = bundled_profile().version
    assert load_profile(snap, settings=_settings(tmp_path)).version == snap
    assert load_profile("1.0.0", settings=_settings(tmp_path),
                        allow_fallback=True).version == snap


def test_env_default_version(tmp_path, monkeypatch):
    monkeypatch.setenv("KGXPORT_BIOLINK_VERSION", "bundled")
    assert Settings().biolink_version == "bundled"
    monkeypatch.setenv("KGXPORT_BIOLINK_TTL_HOURS", "oops")
    assert Settings().biolink_ttl_hours == 24.0
