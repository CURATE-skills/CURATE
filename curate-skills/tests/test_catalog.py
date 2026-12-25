import json
import uuid
from pathlib import Path

import pytest

import catalog
import catalog_reuse
import catalog_store
from curate_models import CatalogEntry, FunctionSpec, IOSpec, WorkflowSpec


@pytest.fixture(autouse=True)
def no_env_catalog(monkeypatch):
    monkeypatch.delenv("CURATE_CATALOG_DIR", raising=False)


def fn(name, desc, ins=(), outs=(), code=None, source="new"):
    return FunctionSpec(name=name, description=desc,
                        inputs=[IOSpec(name=i) for i in ins],
                        outputs=[IOSpec(name=o) for o in outs],
                        code=code if code is not None else
                        f"def main(inputs, outputs, params):\n    pass  # {name}\n",
                        source=source)


def seeded(root: Path) -> catalog.Catalog:
    cat = catalog.Catalog(root)
    specs = [
        fn("split_words", "split a text file into word chunks", ["words.txt"], ["chunk_{rank}.txt"]),
        fn("map_words", "count words in one chunk", ["chunk_{rank}.txt"], ["counts_{rank}.json"]),
        fn("shuffle_counts", "group partial counts by word", ["counts_{rank}.json"], ["groups.json"]),
        fn("reduce_counts", "sum grouped counts into totals", ["groups.json"], ["totals.json"]),
        fn("plot_histogram", "draw a bar chart histogram", ["totals.json"], ["hist.png"]),
        fn("train_svm", "train a support vector machine classifier", ["train.csv"], ["svm.json"]),
    ]
    for s in specs:
        cat.save_function(CatalogEntry(function_spec=s, keywords=s.name.split("_")))
    return cat


# ── catalog dir resolution ──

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


# ── the search query ──

def test_node_query_matches_original_format():
    q = catalog_reuse.node_query(fn("map_words", "count words", ["a.txt"], ["b.json"]))
    assert q == "map words count words a.txt b.json"


# ── save rules (orchestrator._do_save) ──

def _spec():
    return WorkflowSpec(name="wc", nodes=[
        fn("split_words", "Split the input text into chunks for mapping"),
        fn("no_code_yet", "x", code=""),
        fn("reused_one", "from catalog", source="catalog"),
        fn("map_words", "count words"),
    ])


def test_save_functions_rules_and_metadata(tmp_path):
    cat = catalog.Catalog(tmp_path)
    spec = _spec()
    res = catalog.save_functions(cat, spec, {}, only_verified=False)
    assert [s["name"] for s in res["stored"]] == ["split_words", "map_words"]
    reasons = {s["name"]: s["reason"] for s in res["skipped"]}
    assert reasons == {"no_code_yet": "no code", "reused_one": "reused from the catalog: not copied into the older layout"}

    stored_id = res["stored"][0]["id"]
    on_disk = json.loads((tmp_path / "functions" / f"{stored_id}.json").read_text())
    assert on_disk["keywords"] == ["split", "words", "split", "the", "input", "text", "into"]
    assert on_disk["provenance"] == "workflow:wc"
    assert on_disk["usage_count"] == 0
    assert not set(catalog.CATALOG_EXCLUDED_SPEC_FIELDS) & set(on_disk["function_spec"])

    again = catalog.save_functions(catalog.Catalog(tmp_path), spec, {}, only_verified=False)
    assert again["stored"] == []  # identical code is never stored twice


def test_save_only_verified(tmp_path):
    state = {"mga": {"split_words": {"status": "passed"}, "map_words": {"status": "failed"}}}
    res = catalog.save_functions(catalog.Catalog(tmp_path), _spec(), state, only_verified=True)
    assert [s["name"] for s in res["stored"]] == ["split_words"]
    assert {"name": "map_words", "reason": "not verified"} in res["skipped"]


def test_only_verified_requires_run(tmp_path, capsys):
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(_spec().model_dump_json())
    assert catalog.main(["save-functions", "--spec", str(spec_file), "--only-verified",
                         "--catalog-dir", str(tmp_path / "c")]) == 2


def _e2():
    import json as _json
    from curate_models import WorkflowSpec
    return WorkflowSpec.model_validate(_json.loads(
        (Path(__file__).parent / "fixtures" / "e2-stages" / "spec-with-code.json").read_text()))


def test_save_workflow_stores_the_published_version_never_its_own(tmp_path):
    cat = catalog.Catalog(tmp_path)
    e2 = _e2()
    assert catalog.save_workflow(cat, e2)["ok"] is False  # no published version: nothing is numbered here
    first = catalog.save_workflow(cat, e2, workflow_id="mapreduce-word-count-v1")
    assert first["ok"] and first["stored"] and first["version"] == 1
    assert (tmp_path / "workflows" / "mapreduce-word-count-v1.json").is_file()
    wf = cat.workflows[first["id"]]
    wf.usage_count = 4
    cat.save_workflow(wf)
    again = catalog.save_workflow(catalog.Catalog(tmp_path), e2, workflow_id="mapreduce-word-count-v1")
    assert again["ok"] and again["stored"] is False and again["already_in_catalog"]
    changed = e2.model_copy(deep=True)
    changed.nodes[2].code += "\n# changed\n"
    clash = catalog.save_workflow(catalog.Catalog(tmp_path), changed, workflow_id="mapreduce-word-count-v1")
    assert clash["ok"] is False and "never updated" in clash["error"]
    second = catalog.save_workflow(catalog.Catalog(tmp_path), e2, workflow_id="mapreduce-word-count-v2")
    assert second["stored"] and second["duplicates"] == ["mapreduce-word-count-v1"]
    reloaded = catalog.Catalog(tmp_path)
    assert reloaded.workflows[first["id"]].usage_count == 4
    assert reloaded.workflow_by_name(e2.name).workflow_id == "mapreduce-word-count-v2"


def _approved_run(tmp_path, name, spec, on_duplicate=None, new_version_of=None, catalog_dir=None):
    """A session at Gate 4 with a draft, approved through spec.publish_version (what Gate 4
    approval does); returns the run folder with state.json written."""
    import emit
    import spec as S
    project = tmp_path / "project"
    run = project / ".curate" / "runs" / name
    run.mkdir(parents=True)
    s = {"run_id": name, "project_dir": str(project), "catalog_dir": str(catalog_dir or tmp_path / "cat"),
         "spec": json.loads(spec.model_dump_json()), "draft_dir": emit.write_draft(spec, run)["dir"]}
    if new_version_of:  # what spec.py set-name NAME --new-version records
        s.update(workflow_name=new_version_of, workflow_lineage={"new_version_of": new_version_of})
    s.update(S.publish_version(s, run, on_duplicate))
    (run / "state.json").write_text(json.dumps(s))
    return run, s


def test_publishing_then_saving_gives_the_same_versions(tmp_path, capsys):
    """The catalog entry and the version folder always carry the same workflow ID and version, also
    when the user drops a duplicate at Gate 4 (the existing version is used and saved, not a new one)."""
    import spec as S
    cat_dir = tmp_path / "cat"
    run1, s1 = _approved_run(tmp_path, "r1", _e2())
    assert s1["workflow_id"] == "mapreduce-word-count-v1" and Path(s1["version_dir"]).is_dir()
    assert catalog.main(["save-workflow", "--session", str(run1), "--catalog-dir", str(cat_dir)]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert (saved["workflow_id"], saved["version"]) == (s1["workflow_id"], s1["workflow_version"])
    # an identical generation: Gate 4 asks; dropping it reuses v1, and saving stores nothing new
    with pytest.raises(S.InputError, match="already used"):  # a taken name with no lineage: ask first
        _approved_run(tmp_path, "r2a", _e2())
    with pytest.raises(S.InputError, match="identical to mapreduce-word-count-v1"):
        _approved_run(tmp_path, "r2", _e2(), new_version_of="mapreduce-word-count")
    run3, s3 = _approved_run(tmp_path, "r3", _e2(), on_duplicate="drop", new_version_of="mapreduce-word-count")
    assert s3["workflow_id"] == "mapreduce-word-count-v1" and s3["version_reused"]
    assert not (Path(s1["version_dir"]).parent / "mapreduce-word-count-v2").exists()
    assert catalog.main(["save-workflow", "--session", str(run3), "--catalog-dir", str(cat_dir)]) == 0
    dropped = json.loads(capsys.readouterr().out)
    assert dropped["workflow_id"] == "mapreduce-word-count-v1" and dropped["stored"] is False
    # keeping it makes v2, in the project and then in the catalog
    run4, s4 = _approved_run(tmp_path, "r4", _e2(), on_duplicate="keep", new_version_of="mapreduce-word-count")
    assert s4["workflow_id"] == "mapreduce-word-count-v2"
    assert catalog.main(["save-workflow", "--session", str(run4), "--catalog-dir", str(cat_dir)]) == 0
    kept = json.loads(capsys.readouterr().out)
    assert (kept["workflow_id"], kept["version"], kept["stored"]) == ("mapreduce-word-count-v2", 2, True)
    # a version already in the catalog counts when numbering the next one (also from another project)
    other = tmp_path / "other"
    other.mkdir()
    changed = _e2()
    changed.nodes[2].code += "\n# changed\n"
    run5, s5 = _approved_run(other, "r5", changed)
    assert s5["workflow_id"] == "mapreduce-word-count-v1"  # its own catalog is empty
    import ids
    plan = ids.plan_publish(ids.draft_dir(run5), "mapreduce-word-count", other / "project",
                            catalog=catalog.Catalog(cat_dir))
    assert plan["workflow_id"] == "mapreduce-word-count-v3"


def test_dry_run_writes_nothing(tmp_path):
    cat = catalog.Catalog(tmp_path / "c")
    res = catalog.save_functions(cat, _spec(), {}, only_verified=False, dry_run=True)
    assert res["dry_run"] and [s["name"] for s in res["stored"]] == ["split_words", "map_words"]
    assert all(s["id"] is None for s in res["stored"]) and not (tmp_path / "c").exists()
    wf = catalog.save_workflow(cat, _spec(), dry_run=True)
    assert wf["ok"] and wf["dry_run"] and wf["workflow_id"] is None  # nothing published, nothing numbered
    assert not (tmp_path / "c").exists()


SEED = Path(__file__).parent / "fixtures" / "catalog-e2-mapreduce"


def test_e2_seed_catalog_is_complete():
    cat = catalog.Catalog(SEED)
    names = sorted(e.function_spec.name for e in cat.functions.values())
    assert names == ["generate_text", "map", "reduce", "shuffle", "split"]
    assert all(e.function_spec.code and e.provenance == "workflow:mapreduce_word_count"
               for e in cat.functions.values())
    assert [w.workflow_spec.name for w in cat.workflows.values()] == ["mapreduce_word_count"]
    from plain_contract import is_plain  # the seed catalog is migrated: plain code only
    assert all(is_plain(e.function_spec.code) for e in cat.functions.values())
    assert all(is_plain(n.code) for w in cat.workflows.values() for n in w.workflow_spec.nodes)


def test_only_plain_code_is_saved(tmp_path):
    cat = catalog.Catalog(tmp_path / "cat")
    old = fn("split_words", "split", code="def split_words(folder, output1):\n    faasr_log('x')\n")
    spec = WorkflowSpec(name="wc", nodes=[old, fn("map_words", "map")])
    res = catalog.save_functions(cat, spec, {}, only_verified=False)
    assert [s["name"] for s in res["stored"]] == ["map_words"]
    assert res["skipped"][0]["name"] == "split_words" and "not a plain function" in res["skipped"][0]["reason"]
    res = catalog.save_workflow(cat, spec)
    assert res["ok"] is False and "split_words are not plain functions" in res["error"]
    assert catalog.Catalog(tmp_path / "cat").workflows == {}


def _in_the_new_catalog(s1: dict, cat_dir: Path) -> None:
    """Save an approved run's version, with its functions, in the new catalog layout (what Gate 5's
    Save workflow does)."""
    import catalog_store
    import catalog_workflow as W
    import function_hash
    from curate_models import WorkflowSpec
    store = catalog_store.Store(cat_dir)
    saved = {}
    for n in WorkflowSpec.model_validate(s1["spec"]).nodes:
        got = store.save_function(n)
        saved[n.name] = {"name": n.name, "version": got["version"], "code_hash": function_hash.code_hash(n.code),
                         "spec_hash": function_hash.spec_hash(n)}
    pub = W.published(s1)
    store.save_workflow(pub["name"], pub["version"],
                        W.files_to_store(pub, W.uses(pub, saved), s1["project_dir"], s1["run_id"]))


def test_dropping_a_duplicate_only_in_the_catalog_copies_that_version(tmp_path, capsys):
    """Gate 4's "drop the new one" when the identical version is only in the global catalog: that
    version, rebuilt from the catalog (workflow.yml, inputs.yml, functions/ from the function versions it
    uses, approved.json), is copied into this project with the same ID, read-only, checked against the
    content hash. The older layout's versions/ folders are not used (step 13, commit 7)."""
    import ids
    cat_dir = tmp_path / "cat"
    run1, s1 = _approved_run(tmp_path / "a", "r1", _e2(), catalog_dir=cat_dir)
    _in_the_new_catalog(s1, cat_dir)
    # another project, same global catalog: an identical generation, dropped
    other = tmp_path / "b"
    run2, s2 = _approved_run(other, "r2", _e2(), on_duplicate="drop", new_version_of="mapreduce-word-count",
                             catalog_dir=cat_dir)
    vdir = Path(s2["version_dir"])
    assert s2["workflow_id"] == "mapreduce-word-count-v1" and s2["version_reused"]
    assert vdir == other / "project" / "workflows" / "mapreduce-word-count-v1"
    assert sorted(p.name for p in vdir.iterdir()) == ["approved.json", "functions", "inputs.yml", "workflow.yml"]
    assert not (vdir / "functions" / "map.py").stat().st_mode & 0o222
    assert ids.draft_content_hash(vdir) == s1["workflow_content_hash"]
    assert s2["version_hash"] == ids.version_hash(vdir) == s1["version_hash"]
    assert (vdir / "approved.json").read_bytes() == (Path(s1["version_dir"]) / "approved.json").read_bytes()


def test_a_tampered_catalog_copy_is_not_used(tmp_path, capsys):
    import spec as S
    cat_dir = tmp_path / "cat"
    run1, s1 = _approved_run(tmp_path / "a", "r1", _e2(), catalog_dir=cat_dir)
    _in_the_new_catalog(s1, cat_dir)
    f = cat_dir / "functions" / "map" / "v1" / "main.py"
    f.chmod(0o644)
    f.write_text(f.read_text() + "\n# tampered\n")
    with pytest.raises(S.InputError, match="cannot be copied from the catalog .*map@v1 was changed after it was saved"):
        _approved_run(tmp_path / "b", "r2", _e2(), on_duplicate="drop", new_version_of="mapreduce-word-count",
                      catalog_dir=cat_dir)
    assert not (tmp_path / "b" / "project" / "workflows" / "mapreduce-word-count-v1").exists()
