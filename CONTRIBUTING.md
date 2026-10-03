# Contributing to kgxport

1. `pip install -e ".[dev]"` and run `pytest` (offline) and `ruff check src tests`.
2. Keep the core dependency-free beyond PyYAML. Database clients and `kgx` stay optional
   extras, imported lazily inside the functions that need them.
3. Every public function or class gets a Google-style docstring (Args/Returns/Raises).
4. Violation codes (`kgxport.biolink.codes.Violation`) are part of the public contract: add new
   codes, never rename or remove them.
5. The canonical property-graph shape (labels, relationship types, property names) is shared
   by all backends. Change it for all of them together, and update `tests/unit/test_loaders.py`
   and `tests/integration/test_backends.py`.
6. Performance-sensitive paths (writer, validator) should not regress. Run
   `python scripts/benchmark.py` before and after.
7. To refresh the bundled Biolink snapshot:
   `kgxport profile --biolink-version vX.Y.Z --save src/kgxport/data/biolink/biolink-model.json.gz`,
   then update the CHANGELOG.
