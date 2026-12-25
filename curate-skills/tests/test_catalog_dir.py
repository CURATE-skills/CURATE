"""Which catalog folder is used (catalog_store.resolve_catalog_dir) and the reuse query (catalog_reuse.node_query):
moved from catalog.py in step 13, commit 11a; these tests moved with them from test_catalog.py in 11b."""
import json

import pytest

import catalog_reuse
import catalog_store
from curate_models import FunctionSpec, IOSpec


@pytest.fixture(autouse=True)
def no_env_catalog(monkeypatch):
    monkeypatch.delenv("CURATE_CATALOG_DIR", raising=False)


def test_resolution_order(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    (run / "state.json").write_text(json.dumps({"catalog_dir": str(tmp_path / "pinned")}))
    monkeypatch.setenv("CURATE_CATALOG_DIR", str(tmp_path / "env"))

    r = catalog_store.resolve_catalog_dir
    assert r(str(tmp_path / "flag"), str(run), str(tmp_path / "cfg")) == (tmp_path / "flag", "--catalog-dir")
    assert r(None, str(run), str(tmp_path / "cfg")) == (tmp_path / "pinned", "run state")
    assert r(None, None, str(tmp_path / "cfg")) == (tmp_path / "env", "CURATE_CATALOG_DIR")
    monkeypatch.delenv("CURATE_CATALOG_DIR")
    assert r(None, None, str(tmp_path / "cfg")) == (tmp_path / "cfg", "plugin setting")
    assert r(None, None, None) == (catalog_store.DEFAULT_CATALOG_DIR, "default")


def test_unset_plugin_setting_is_ignored():
    for v in ("", "  "):
        assert catalog_store.resolve_catalog_dir(None, None, v)[1] == "default"
    assert catalog_store.resolve_catalog_dir(None, None, "${user_config.catalog_dir}")[1] == \
        "default (plugin setting not filled in)"


def test_node_query_matches_original_format():
    f = FunctionSpec(name="map_words", description="count words", inputs=[IOSpec(name="a.txt")],
                     outputs=[IOSpec(name="b.json")])
    assert catalog_reuse.node_query(f) == "map words count words a.txt b.json"
