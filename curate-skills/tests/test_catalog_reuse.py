"""Reuse reads the new catalog by name@version, and Gate 5 links what it reused unchanged (step 13, commit 5)."""
import json
import shutil
from argparse import Namespace
from pathlib import Path

import pytest

import catalog_reuse as R
import catalog_save as V
import catalog_store as CS
import settings
import spec as S
from conftest import call, ok
from curate_models import FunctionSpec, IOSpec, WorkflowSpec
from test_catalog_store import tree
from test_spec import RESOLVED, SKELETON, approved_run, state, write

PLUGIN = Path(__file__).resolve().parents[1]
E2 = PLUGIN / "tests" / "fixtures" / "catalog-e2-mapreduce"
CODE = "def main(inputs, outputs, params):\n    pass\n"
UUID = "6b447849-0000-4000-8000-000000000000"


def fn(name="split", **kw) -> FunctionSpec:
    return FunctionSpec(**{"name": name, "description": f"The {name} step.", "code": CODE + f"# {name}\n",
                           "inputs": [IOSpec(name="a.txt", type="text")], "outputs": [IOSpec(name=f"{name}.csv")], **kw})


def cat(tmp_path) -> CS.Store:
    return CS.Store(tmp_path / "catalog")  # the catalog make_run gives a session


def context(run, capsys, code=0) -> dict:
    got, out = call(S, ["prompt-context", "--session", str(run), "--stage", "reuse"], capsys)
    assert got == code, out
    return out


def apply(run, capsys, cands, code=0) -> dict:
    got, out = call(S, ["apply-candidates", "--session", str(run), "--json", write(run, "candidates.json", cands)], capsys)
    assert got == code, out
    return out


def skeleton_run(make_run, *nodes, **kw):
    return make_run(spec=WorkflowSpec(name="w", entry=nodes[0].name, nodes=list(nodes)), **kw)


# ── 1. what reuse reads ──────────────────────────────────────────────────────

def test_a_folder_with_only_old_files_has_no_reusable_functions(make_run, capsys, tmp_path):
    shutil.copytree(E2, tmp_path / "catalog")
    before = tree(tmp_path / "catalog")
    run = skeleton_run(make_run, FunctionSpec(name="map", description="count words in parallel"))
    out = context(run, capsys)
    assert out["nodes"][0]["catalog_matches"] == [] and out["catalog_warnings"] == []
    assert out["catalog_note"] == (f"{tmp_path / 'catalog'} has only entries of the older catalog layout (5 functions "
                                   "and 1 workflow). This version of CURATE does not read them: reuse finds nothing "
                                   "here, and they are not listed. They are left as they are.")
    # a decision naming an old entry: the step is new, with a note; the old files are not touched
    old_id = sorted(p.stem for p in (tmp_path / "catalog" / "functions").glob("*.json"))[0]
    out = apply(run, capsys, [{"node": "map", "decision": "reuse", "catalog_id": old_id}])
    assert out["candidates"][0]["source"] == "new"
    assert any("not a catalog function name@version (an entry of the older catalog layout" in n for n in out["notes"])
    assert tree(tmp_path / "catalog") == before and state(run)["catalog_sources"] == {}


def test_an_unfinished_session_with_uuid_origins_resumes_through_reuse(make_run, capsys, tmp_path):
    """Step 13, commit 11b: a session saved before the redesign (its steps adapted from entries of the older layout,
    by uuid) goes back to reuse, reads the context and replays its earlier decisions: each step becomes new with a
    note, and the older layout's files are not read or changed."""
    shutil.copytree(E2, tmp_path / "catalog")
    before = tree(tmp_path / "catalog")
    old_ids = sorted(p.stem for p in (tmp_path / "catalog" / "functions").glob("*.json"))[:2]
    run = skeleton_run(make_run, fn("download", catalog_id=old_ids[0], source="adapt"),
                       fn("plot", catalog_id=old_ids[1], source="adapt"), stage="reuse")
    out = context(run, capsys)
    assert [n["catalog_matches"] for n in out["nodes"]] == [[], []] and "older catalog layout" in out["catalog_note"]
    out = apply(run, capsys, [{"node": "download", "decision": "adapt", "catalog_id": old_ids[0]},
                              {"node": "plot", "decision": "adapt", "catalog_id": old_ids[1]}])
    assert [(c["name"], c["source"], c["catalog_id"]) for c in out["candidates"]] == [("download", "new", None),
                                                                                       ("plot", "new", None)]
    assert sum("an entry of the older catalog layout, which reuse no longer reads" in n for n in out["notes"]) == 2
    assert tree(tmp_path / "catalog") == before and state(run)["catalog_sources"] == {}


def test_no_catalog_folder_at_all(make_run, capsys, tmp_path):
    run = skeleton_run(make_run, FunctionSpec(name="map"))
    assert context(run, capsys)["catalog_note"] == f"No reusable functions in {tmp_path / 'catalog'}."
    assert not (tmp_path / "catalog").exists()


def test_a_newer_catalog_format_stops_the_stage(make_run, capsys, tmp_path):
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / CS.MARKER).write_text('{"format": 3}')
    run = skeleton_run(make_run, FunctionSpec(name="map"))
    assert "format 3" in context(run, capsys, code=2)["error"]
    assert "format 3" in apply(run, capsys, [{"node": "map", "decision": "new"}], code=2)["error"]


def test_reuse_writes_nothing_to_the_catalog(make_run, capsys, tmp_path):
    cat(tmp_path).save_function(fn())
    before = tree(tmp_path / "catalog")
    (tmp_path / "catalog" / CS.LOCK).unlink()
    run = skeleton_run(make_run, FunctionSpec(name="split_words", description="split the text"))
    context(run, capsys)
    apply(run, capsys, [{"node": "split_words", "decision": "reuse", "catalog_id": "split"}])
    assert not (tmp_path / "catalog" / CS.LOCK).exists()  # no lock taken
    assert tree(tmp_path / "catalog") == {k: v for k, v in before.items() if k != CS.LOCK}


# ── 2. search mode ───────────────────────────────────────────────────────────

def _init(make_run, monkeypatch, env=None, *args):
    if env is None:
        monkeypatch.delenv("CURATE_REUSE_SEARCH", raising=False)
    else:
        monkeypatch.setenv("CURATE_REUSE_SEARCH", env)
    return make_run(extra_args=list(args))


@pytest.mark.parametrize("env, args, expected", [
    (None, [], ("wide", "default")),
    (None, ["--config-reuse-search", "keywords"], ("keywords", "plugin setting")),
    ("wide", ["--config-reuse-search", "keywords"], ("wide", "CURATE_REUSE_SEARCH")),
    ("wide", ["--reuse-search", "keywords", "--config-reuse-search", "wide"], ("keywords", "flag")),
    (None, ["--config-reuse-search", "${user_config.reuse_search}"], ("wide", settings.NOT_FILLED)),
    (None, ["--config-reuse-search", "reuse_search"], ("wide", settings.NOT_FILLED)),
])
def test_the_search_mode_setting(make_run, monkeypatch, capsys, env, args, expected):
    run = _init(make_run, monkeypatch, env, *args)
    assert state(run)["reuse_search"] == expected[0]


def test_the_mode_is_shown_at_init(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CURATE_REUSE_SEARCH", raising=False)
    (tmp_path / "r.txt").write_text("count words")
    out = ok(S, ["init", "--request-file", str(tmp_path / "r.txt"), "--project-dir", str(tmp_path),
                 "--catalog-dir", str(tmp_path / "c"), "--reuse-search", "keywords"], capsys)
    assert out["settings"]["reuse_search"] == {"value": "keywords", "source": "flag"}


def test_a_bad_mode_is_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CURATE_REUSE_SEARCH", raising=False)
    (tmp_path / "r.txt").write_text("count words")
    code, out = call(S, ["init", "--request-file", str(tmp_path / "r.txt"), "--project-dir", str(tmp_path),
                         "--config-reuse-search", "narrow"], capsys)
    assert code == 2 and "plugin setting" in out["error"] and "wide, keywords" in out["error"]


def test_a_resumed_session_keeps_its_mode(make_run, monkeypatch, capsys, tmp_path):
    # split_text is found by its name and description (wide), not by its keyword (keywords)
    s = CS.Store(tmp_path / "catalog")
    with s.lock():
        pass
    s.save_function(fn("split_text", description="split text into chunks"), keywords=["partition"])
    nodes = [FunctionSpec(name="split_words", description="split text")]
    spec = WorkflowSpec(name="w", entry="split_words", nodes=nodes)
    run = _init(make_run, monkeypatch, "keywords")
    s_ = state(run)
    s_["spec"] = json.loads(spec.model_dump_json())
    (run / "state.json").write_text(json.dumps(s_))
    monkeypatch.setenv("CURATE_REUSE_SEARCH", "wide")  # changed after the session started
    out = context(run, capsys)
    assert out["reuse_search"] == "keywords" and out["nodes"][0]["catalog_matches"] == []
    del s_["reuse_search"]  # a session from before the setting
    (run / "state.json").write_text(json.dumps(s_))
    out = context(run, capsys)
    assert out["reuse_search"] == "wide" and out["nodes"][0]["catalog_matches"][0].startswith("[split_text@v1]")
    assert ok(S, ["status", "--session", str(run)], capsys)["reuse_search"] == "wide"


def test_damaged_versions_are_left_out_with_a_warning(make_run, capsys, tmp_path):
    s = cat(tmp_path)
    s.save_function(fn())
    main = tmp_path / "catalog/functions/split/v1/main.py"
    main.chmod(0o644)
    main.write_text(CODE + "# edited by hand\n")
    run = skeleton_run(make_run, FunctionSpec(name="split_words", description="split step"))
    out = context(run, capsys)
    assert out["nodes"][0]["catalog_matches"] == []
    assert len(out["catalog_warnings"]) == 1 and "split@v1 was changed after it was saved" in out["catalog_warnings"][0]
    # named in a decision anyway: new, with the reason; an import (--strict) is refused
    out = apply(run, capsys, [{"node": "split_words", "decision": "reuse", "catalog_id": "split@v1"}])
    assert out["candidates"][0]["source"] == "new" and any("changed after it was saved" in n for n in out["notes"])
    with pytest.raises(S.InputError, match="not in this session's catalog"):
        S.cmd_apply_candidates(Namespace(session=str(run), json=str(run / "work/candidates.json"), strict=True))


def test_word_count_targets_are_found_first_in_wide_mode(make_run, capsys, tmp_path):
    words = {"generate_text": "generate random text words sample synthetic test input vocabulary",
             "split": "split divide text file chunks batches shards partition",
             "map": "map count counts word words occurrences frequency parallel",
             "shuffle": "shuffle group regroup key keys partition sort",
             "reduce": "reduce sum total totals combine merge aggregate"}
    import e2seed
    for f in e2seed.nodes():
        cat(tmp_path).save_function(f, keywords=words[f.name].split())
    run = skeleton_run(make_run,
                       FunctionSpec(name="count_words", description="Count words in each chunk in parallel"),
                       FunctionSpec(name="group_counts", description="Group partial counts by key before reducing"),
                       FunctionSpec(name="sum_counts", description="Add up the counts into totals"))
    out = context(run, capsys)
    first = {n["name"]: n["catalog_matches"][0].split("]")[0] for n in out["nodes"]}
    assert first == {"count_words": "[map@v1", "group_counts": "[shuffle@v1", "sum_counts": "[reduce@v1"}
    assert out["nodes"][0]["catalog_matches"][0].endswith("| versions: 1")


# ── 3. candidate identity ────────────────────────────────────────────────────

def test_a_bare_name_is_the_latest_version_and_an_older_one_can_be_named(make_run, capsys, tmp_path):
    s = cat(tmp_path)
    s.save_function(fn("split_text", description="first"))
    s.save_function(fn("split_text", code=CODE + "# v2\n"))
    run = skeleton_run(make_run, FunctionSpec(name="a"), FunctionSpec(name="b"))
    out = apply(run, capsys, [{"node": "a", "decision": "reuse", "catalog_id": "split_text"},
                              {"node": "b", "decision": "adapt", "catalog_id": "split_text@v1", "adaptation_notes": "x"}])
    by = {c["name"]: c for c in out["candidates"]}
    assert by["split_text"]["catalog_id"] == "split_text@v2" and by["b"]["catalog_id"] == "split_text@v1"
    enriched = {n["name"]: n for n in state(run)["enriched_spec"]["nodes"]}
    assert enriched["split_text"]["code"].endswith("# v2\n") and enriched["b"]["code"].endswith("# split_text\n")
    assert state(run)["catalog_sources"] == {"split_text": R.record(s.get_function("split_text", 2)),
                                             "b": R.record(s.get_function("split_text", 1))}


def test_versions_are_listed_in_the_match_line(make_run, capsys, tmp_path):
    s = cat(tmp_path)
    s.save_function(fn("split_text", description="split text into chunks"))
    s.save_function(fn("split_text", description="split text into chunks", code=CODE + "# v2\n"))
    run = skeleton_run(make_run, FunctionSpec(name="split_words", description="split text"))
    (line,) = context(run, capsys)["nodes"][0]["catalog_matches"]
    assert line == ("[split_text@v2] split_text: split text into chunks | inputs=['a.txt'] | outputs=['split_text.csv'] "
                    "| versions: 1, 2")


def test_a_function_deleted_before_the_decisions_are_applied(make_run, capsys, tmp_path):
    cat(tmp_path).save_function(fn())
    run = skeleton_run(make_run, FunctionSpec(name="split_words", description="split step"))
    assert context(run, capsys)["nodes"][0]["catalog_matches"]
    shutil.rmtree(tmp_path / "catalog/functions/split")
    out = apply(run, capsys, [{"node": "split_words", "decision": "reuse", "catalog_id": "split@v1"}])
    assert out["candidates"][0]["source"] == "new"
    assert any("'split@v1' is not in the catalog" in n and n.endswith("→ new") for n in out["notes"])


def test_the_origin_survives_a_second_revision(make_run, capsys, tmp_path):
    s = cat(tmp_path)
    s.save_function(fn("split_text"))
    prior = WorkflowSpec(name="old", nodes=[
        fn("split_words", source="adapt", catalog_id="split_text@v1", origin_kind="catalog", origin_name="split_text"),
        FunctionSpec(name="old_style", source="adapt", catalog_id="split_text@v1", origin_kind="catalog",
                     origin_name="split_text", code="def old_style(folder, input1):\n    faasr_log('x')\n")])
    rec = R.record(s.get_function("split_text", 1))
    run = skeleton_run(make_run, FunctionSpec(name="split_words"), FunctionSpec(name="old_style"),
                       prior_spec=json.loads(prior.model_dump_json()),
                       catalog_sources={"split_words": rec, "old_style": rec})  # from the round before
    out = apply(run, capsys, [{"node": "split_words", "decision": "adapt", "adapt_from": "cached", "adaptation_notes": "y"},
                              {"node": "old_style", "decision": "cached"}])
    got = {c["name"]: (c["source"], c["origin_kind"], c["catalog_id"]) for c in out["candidates"]}
    assert got == {"split_words": ("adapt", "cache", "split_text@v1"), "old_style": ("adapt", "cache", "split_text@v1")}
    assert state(run)["catalog_sources"] == {"split_words": rec, "old_style": rec}
    # the version is gone in a later round: the record it had is kept
    shutil.rmtree(tmp_path / "catalog/functions/split_text")
    s_ = state(run)
    s_["prior_spec"] = s_["enriched_spec"]
    (run / "state.json").write_text(json.dumps(s_))
    apply(run, capsys, [{"node": "split_words", "decision": "cached"}, {"node": "old_style", "decision": "new"}])
    assert state(run)["catalog_sources"] == {"split_words": rec}


# ── 4. Gate 5: linked or changed ─────────────────────────────────────────────

def finished(make_run, tmp_path, node, status="reused", stored=None, sources=True, workflow_id="genome-v1"):
    """A finished session with one step reused from split@v1 (stored: what the catalog has)."""
    s = cat(tmp_path)
    s.save_function(stored or fn(), workflow="word-count-v1")
    rec = R.record(s.get_function("split", 1))
    spec = WorkflowSpec(name="w", entry=node.name, nodes=[node])
    return make_run(spec=spec, stage="finalize", workflow_id=workflow_id, mga={node.name: {"status": status}},
                    validation={"ok": True}, **({"catalog_sources": {node.name: rec}} if sources else {}))


def reused(**kw) -> FunctionSpec:
    return fn(**{"source": "catalog", "catalog_id": "split@v1", "origin_kind": "catalog", "origin_name": "split", **kw})


def adapted(name="split", **kw) -> FunctionSpec:
    return fn(name, **{"source": "adapt", "catalog_id": "split@v1", "origin_kind": "catalog", "origin_name": "split",
                       "code": CODE + "# adapted\n", **kw})


def plan_lines(run, capsys) -> list[str]:
    return ok(V, ["plan", "--session", str(run)], capsys)["lines"][1:]  # without the counts


def save(run, capsys) -> dict:
    p = ok(V, ["plan", "--session", str(run)], capsys)
    return ok(V, ["save", "--session", str(run), "--plan", p["plan"]], capsys)


LINKED = "- linked, reused unchanged (nothing to write): `split@v1`"


@pytest.mark.parametrize("node, stored", [
    (reused(), None),
    (reused(rank=5), fn(rank=3)),  # only the number of ranks: the interface is the same
    (reused(description="An adaptation note."), None),
], ids=["unchanged", "rank-count", "description"])
def test_an_unchanged_reused_step_is_linked_and_nothing_is_written(make_run, capsys, tmp_path, node, stored):
    run = finished(make_run, tmp_path, node, stored=stored)
    before = tree(tmp_path / "catalog")
    assert plan_lines(run, capsys) == [LINKED]
    out = save(run, capsys)
    assert out["saved"] == [{"step": "split", "name": "split", "version": 1, "created": False,
                             "labels_changed": False, "linked": True}]
    assert tree(tmp_path / "catalog") == before  # not even the labels (description)
    assert state(run)["catalog_functions"]["split"] == state(run)["catalog_sources"]["split"]


def test_linked_also_when_a_newer_version_exists(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused())
    cat(tmp_path).save_function(fn(code=CODE + "# v2\n"))
    assert plan_lines(run, capsys) == [LINKED]


@pytest.mark.parametrize("node, stored, line", [
    (reused(rank=3), None, "- `split` → new version `split@v2` (from split@v1; changed: now ranked)"),
    (reused(secrets=["API_KEY"]), None, "- `split` → new version `split@v2` (from split@v1; changed: secrets + API_KEY)"),
    (reused(dependencies=["pandas"]), None,
     "- `split` → new version `split@v2` (from split@v1; changed: packages + pandas)"),
    (adapted(), None, "- `split` → new version `split@v2` (adapted from split@v1; changed: code)"),
    (adapted("cut"), None, "- `cut` → new `cut@v1` (adapted from split@v1; changed: code) · keywords: cut "
                           "(made from its name and packages: none were proposed)"),
], ids=["ranked", "secret", "package", "adapted", "adapted-other-name"])
def test_a_changed_reused_step_follows_the_save_rules(make_run, capsys, tmp_path, node, stored, line):
    run = finished(make_run, tmp_path, node, stored=stored)
    assert plan_lines(run, capsys)[0] == line
    out = save(run, capsys)
    assert out["saved"][0]["created"] and "linked" not in out["saved"][0]


def test_a_reused_step_that_failed_its_stub_test_is_skipped(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused(), status="reused_failed")
    assert plan_lines(run, capsys) == ["- skipped: `split` (not verified (stub test: reused_failed))"]


def test_a_version_deleted_since_is_saved_again(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused())
    shutil.rmtree(tmp_path / "catalog/functions/split/v1")
    assert plan_lines(run, capsys)[0].startswith("- `split` → new `split@v1` (from split@v1) · keywords:")


def test_a_version_damaged_since_is_refused(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused())
    main = tmp_path / "catalog/functions/split/v1/main.py"
    main.chmod(0o644)
    main.write_text("edited")
    (line,) = plan_lines(run, capsys)
    assert line.startswith("- `split` → **cannot be saved:** the version it came from cannot be used: function "
                           "split@v1 was changed after it was saved")


def test_a_step_reused_from_an_old_entry_is_saved_by_the_usual_rules(make_run, capsys, tmp_path):
    """Q2: a uuid origin is not the catalog function with this name: another `split` is a question."""
    node = reused(catalog_id=UUID, code=CODE + "# old catalog\n")
    run = finished(make_run, tmp_path, node, sources=False)
    p = ok(V, ["plan", "--session", str(run)], capsys)
    assert [q["step"] for q in p["questions"]] == ["split"]
    run2 = finished(make_run, tmp_path / "other", node.model_copy(update={"name": "fresh"}), sources=False)
    s = json.loads((run2 / "state.json").read_text())
    s["catalog_dir"] = str(tmp_path / "empty")
    (run2 / "state.json").write_text(json.dumps(s))
    p = ok(V, ["plan", "--session", str(run2)], capsys)
    assert p["lines"][1].startswith("- `fresh` → new `fresh@v1` (from a function in the older catalog layout, which is no "
                                    "longer read) · keywords:") and UUID not in "\n".join(p["lines"])
    assert p["detail_lines"][1].startswith(f"- `fresh` → new `fresh@v1` (from {UUID} (older catalog layout, not read))")


# ── packages: a reused step keeps those stored with it ───────────────────────

def through_resolve(make_run, capsys, tmp_path, stored_packages, resolve_packages):
    cat(tmp_path).save_function(FunctionSpec(
        name="split_text", description="split text into chunks", inputs=[IOSpec(name="words.txt")],
        outputs=[IOSpec(name="chunk_{rank}.txt")], dependencies=stored_packages,
        code="def main(inputs, outputs, params):\n    pass  # split_text\n"), workflow="word-count-v1")
    sk = json.loads(json.dumps(SKELETON))
    sk["nodes"].append({"name": "plot", "description": "plot"})
    sk["edges"].append({"from_node": "reduce_counts", "to_node": "plot"})
    run = make_run()
    ok(S, ["skeleton", "--session", str(run), "--json", write(run, "skeleton.json", sk)], capsys)
    ok(S, ["approve", "--session", str(run), "--gate", "1"], capsys)
    out = apply(run, capsys, [{"node": "split_words", "decision": "reuse", "catalog_id": "split_text"},
                              {"node": "map_words", "decision": "new"}, {"node": "reduce_counts", "decision": "new"},
                              {"node": "plot", "decision": "new"}])
    enriched = {n["name"]: n for n in state(run)["enriched_spec"]["nodes"]}
    assert enriched["split_text"]["dependencies"] == stored_packages  # it starts with the stored packages
    resolved = json.loads(json.dumps(RESOLVED))
    resolved["edges"] = resolved["edges"][:2]
    resolved["nodes"][0]["dependencies"] = resolve_packages
    ok(S, ["merge-resolved", "--session", str(run), "--json", write(run, "resolved.json", resolved)], capsys)
    s = state(run)
    s.update(stage="finalize", workflow_id="word-count-v2", validation={"ok": True},
             mga={n["name"]: {"status": "reused" if n["code"] else "pending"} for n in s["spec"]["nodes"]})
    (run / "state.json").write_text(json.dumps(s))
    return run


def test_resolve_cannot_change_the_packages_stored_with_a_reused_function(make_run, capsys, tmp_path):
    run = through_resolve(make_run, capsys, tmp_path, ["numpy"], ["pandas"])
    node = next(n for n in state(run)["spec"]["nodes"] if n["name"] == "split_text")
    assert node["dependencies"] == ["numpy"]
    assert plan_lines(run, capsys)[0] == "- linked, reused unchanged (nothing to write): `split_text@v1`"


def test_packages_resolve_adds_to_a_function_stored_without_any_are_a_new_version(make_run, capsys, tmp_path):
    """Q1 (b): the workflow needs them and the stored version does not declare them."""
    run = through_resolve(make_run, capsys, tmp_path, [], ["pandas"])
    assert plan_lines(run, capsys)[0] == \
        "- `split_text` → new version `split_text@v2` (from split_text@v1; changed: packages + pandas)"
    preview = "\n".join(S.save_preview(state(run)))  # Gate 5's "What would be saved"
    assert "- `split_text` → new version `split_text@v2` (from split_text@v1; changed: packages + pandas)" in preview


def test_nothing_added_at_resolve_keeps_it_linked(make_run, capsys, tmp_path):
    run = through_resolve(make_run, capsys, tmp_path, [], [])
    assert plan_lines(run, capsys)[0] == "- linked, reused unchanged (nothing to write): `split_text@v1`"
