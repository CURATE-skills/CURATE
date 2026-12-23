"""Export and import of the new catalog (step 13, commit 9b)."""
import getpass
import hashlib
import io
import json
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest

import catalog_cmd as K
import catalog_reuse as R
import catalog_store as CS
import catalog_transfer as T
import catalog_workflow as W
import ids
import spec as S
from curate_models import FunctionSpec, WorkflowSpec
from test_catalog_reuse import CODE, E2, apply, fn, skeleton_run
from test_catalog_workflow import WEATHER, WORDCOUNT, identity, published_session, save


def run(argv, capsys, code=0) -> dict:
    got = K.main(argv)
    out = json.loads(capsys.readouterr().out)
    assert got == code, out
    return out


def lines(out) -> str:
    return "\n".join(out.get("lines") or [])


def sums(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            for p in sorted(root.rglob("*"))} if root.exists() else {}


def at(store) -> list[str]:
    return ["--catalog-dir", str(store.root)]


def export(store, out, *args) -> Path:
    T.export(store, out, *args)
    return out


def plan(store, exp, capsys, choices=None, tmp=None) -> dict:
    argv = ["import", str(exp), *at(store)]
    if choices:
        (tmp / "choices.txt").write_text(choices)
        argv += ["--choices", str(tmp / "choices.txt")]
    return run(argv, capsys)


def confirm(store, exp, capsys, choices=None, tmp=None, code=0) -> dict:
    p = plan(store, exp, capsys, choices, tmp)
    argv = ["import", str(exp), *at(store), "--confirm", p["plan"]]
    if choices:
        argv += ["--choices", str(tmp / "choices.txt")]
    return run(argv, capsys, code=code)


def code_of(store, name, version) -> str:
    return store.get_function(name, version)["code"]


@pytest.fixture
def theirs(make_run, capsys, tmp_path) -> CS.Store:
    """Their catalog: word count v1 saved, as Gate 5 saves it (functions split, map, ... and the workflow)."""
    save(published_session(make_run, tmp_path, WORDCOUNT, project="theirs", catalog=tmp_path / "their-catalog"), capsys)
    return CS.Store(tmp_path / "their-catalog")


@pytest.fixture
def mine(tmp_path) -> CS.Store:
    return CS.Store(tmp_path / "my-catalog")


def own_split(store, versions=2):
    for i in range(versions):
        store.save_function(fn("split", code=CODE + f"# my split {i + 1}\n", description=f"My split {i + 1}."), workflow="mine-v1")


# ── 1. three steps: plan, completed plan, write ──────────────────────────────

def test_planning_writes_nothing_and_needs_the_id_to_write(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    own_split(mine)
    before = sums(mine.root)
    first = plan(mine, exp, capsys)
    assert first["questions"] and "**a choice is needed**" in lines(first) and "--confirm" not in lines(first)
    assert "Workflows (`mapreduce-wordcount-v1`) are planned once every function has its place." in lines(first)
    second = plan(mine, exp, capsys, "split: name split_words\n", tmp_path)
    assert not second["questions"] and f"Nothing is written until you confirm this plan: --confirm {second['plan']}" in lines(second)
    assert sums(mine.root) == before and not (mine.root / CS.TMP).exists()  # planning: nothing, not even .tmp/
    out = run(["import", str(exp), *at(mine), "--choices", str(tmp_path / "choices.txt"), "--confirm", second["plan"]], capsys)
    assert "functions/split_words/v1" in out["written"] and "workflows/mapreduce-wordcount/v1" in out["written"]
    # without the choices, the ID is another plan's
    again = run(["import", str(exp), *at(mine), "--confirm", second["plan"]], capsys, code=1)
    assert "nothing was written" in again["error"]


def test_with_no_conflict_the_first_plan_can_be_confirmed(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    p = plan(mine, exp, capsys)
    assert not p["questions"] and not mine.root.exists()
    out = run(["import", str(exp), *at(mine), "--confirm", p["plan"]], capsys)
    assert sorted(mine.function_names()) == sorted(theirs.function_names()) and out["record"]


def test_a_wrong_or_old_id_writes_nothing(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    p = plan(mine, exp, capsys)
    mine.save_function(fn("map", code=CODE + "# mine\n"))  # the catalog changes after the plan was shown
    before = sums(mine.root)
    out = run(["import", str(exp), *at(mine), "--confirm", p["plan"]], capsys, code=1)
    assert out["error"].startswith(f"the catalog or the export changed since plan {p['plan']} was shown; nothing was written")
    assert "Here is the plan now:" in out["error"] and sums(mine.root) == before


# ── 2. numbers ───────────────────────────────────────────────────────────────

def two_splits(store):
    store.save_function(fn("split"), workflow="w-v1")
    store.save_function(fn("split", code=CODE + "# v2\n"), workflow="w-v1")


def test_the_same_function_keeps_a_free_number_and_the_latest_stays(mine, capsys, tmp_path):
    other = CS.Store(tmp_path / "other")
    two_splits(other)
    exp = export(other, tmp_path / "exp")
    mine.save_function(fn("split", code=CODE + "# v2\n"), workflow="w-v1")  # only their v2, as v1 here
    assert mine.function_versions("split") == [1]
    # their v2 is identical to my v1; their v1 is new and number 1 is taken: the highest + 1
    p = plan(mine, exp, capsys)
    assert "`split@v2` is already here as `split@v1`" in lines(p) and "`split@v1` → new `split@v2`" in lines(p)
    assert "becomes split's latest" in lines(p)  # said, though no question was asked


def test_only_v2_here_then_v1_is_imported_as_v1_and_v2_stays_latest(mine, capsys, tmp_path):
    other = CS.Store(tmp_path / "other")
    two_splits(other)
    exp = export(other, tmp_path / "exp")
    CS.Store(tmp_path / "x").save_function(fn("split"), workflow="w-v1")
    with mine.lock():  # v2 only, with their v2's files
        mine.publish(mine.function_dir("split") / "v2", {f: (other.function_dir("split") / "v2" / f).read_bytes()
                                                         for f in T.FUNCTION_FILES})
    p = plan(mine, exp, capsys)
    assert "`split@v1` → new `split@v1`" in lines(p) and "`split@v2` is already here as `split@v2`" in lines(p)
    assert "latest" not in lines(p).split("Workflows")[0].replace("what reuse offers first", "")
    confirm(mine, exp, capsys)
    assert mine.function_versions("split") == [1, 2] and mine.function_labels("split")["latest"] == 2


def test_next_version_is_always_the_highest_plus_one(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    own_split(mine, versions=1)
    p = plan(mine, exp, capsys, "split: next\n", tmp_path)
    assert "`split@v1` → new `split@v2`" in lines(p) and "`split@v2` becomes split's latest" in lines(p)
    confirm(mine, exp, capsys, "split: next\n", tmp_path)
    uses = mine.get_workflow("mapreduce-wordcount", 1)["uses"]["steps"]
    assert {u["step"]: (u["name"], u["version"]) for u in uses}["split"] == ("split", 2)
    assert mine.function_labels("split")["description"] == "My split 1."  # labels: kept


# ── the worked example: both choices, each imported twice ────────────────────

@pytest.mark.parametrize("choice, at_", [("split: next\n", ("split", 3)), ("split: name split_words\n", ("split_words", 1))])
def test_the_split_example(theirs, mine, capsys, tmp_path, choice, at_):
    exp = export(theirs, tmp_path / "exp")
    own_split(mine)
    mine_split = {v: code_of(mine, "split", v) for v in (1, 2)}
    first = confirm(mine, exp, capsys, choice, tmp_path)
    assert f"functions/{at_[0]}/v{at_[1]}" in first["written"]
    assert code_of(mine, *at_) == code_of(theirs, "split", 1)
    assert {v: code_of(mine, "split", v) for v in (1, 2)} == mine_split  # mine: untouched
    steps = {u["step"]: (u["name"], u["version"]) for u in mine.get_workflow("mapreduce-wordcount", 1)["uses"]["steps"]}
    assert steps["split"] == at_
    before = sums(mine.root)
    second = plan(mine, exp, capsys)  # no choices: none is asked
    assert not second["questions"] and "Nothing to import: everything is already here." in lines(second)
    assert run(["import", str(exp), *at(mine), "--confirm", second["plan"]], capsys)["written"] == []
    assert sums(mine.root) == before  # not even an import record


def test_the_rebuilt_workflow_has_the_same_version_hash_after_a_rename(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    own_split(mine)
    confirm(mine, exp, capsys, "split: name split_words\n", tmp_path)
    name, version = ids.parse_workflow_id(identity(WORDCOUNT)["workflow_id"])
    dest = W.rebuild(mine, name, version, tmp_path / "rebuilt" / f"{name}-v{version}")
    assert ids.version_hash(dest) == identity(WORDCOUNT)["version_hash"]
    mine.check_uses(mine.get_workflow(name, version)["uses"]["steps"])


# ── 3. later exports follow an earlier rename ────────────────────────────────

def test_a_later_export_follows_the_rename_and_asks_again_if_it_no_longer_checks_out(theirs, mine, capsys, tmp_path):
    own_split(mine)
    confirm(mine, export(theirs, tmp_path / "exp1"), capsys, "split: name split_words\n", tmp_path)
    got = theirs.get_function("split", 1)
    theirs.save_function({**got["spec"], "name": "split", "code": got["code"] + "# their v2\n",
                          "description": "Their split, v2."}, workflow="mapreduce-wordcount-v2")
    exp2 = export(theirs, tmp_path / "exp2", ["split"])
    p = plan(mine, exp2, capsys)
    assert not p["questions"] and "under the name `split_words`" in lines(p) and "`split@v2` → new `split_words@v2`" in lines(p)
    # split_words changed (removed and saved again with other code): ask again
    shutil.rmtree(mine.function_dir("split_words"), onerror=lambda f, p_, e: (os.chmod(Path(p_).parent, 0o755), f(p_)))
    mine.save_function(fn("split_words", code=CODE + "# other\n"))
    p = plan(mine, exp2, capsys)
    assert p["questions"] and "an earlier import put their `split` under `split_words`, which was removed or changed" in lines(p)


# ── 4. derived_from ──────────────────────────────────────────────────────────

def test_derived_from_is_mapped_or_kept_as_derived_from_export(mine, capsys, tmp_path):
    other = CS.Store(tmp_path / "other")
    other.save_function(fn("cut"), workflow="w-v1")
    other.save_function(fn("trim"), workflow="w-v1")
    other.save_function(fn("split", code=CODE + "# a\n"), workflow="w-v1", derived_from="cut@v1")
    other.save_function(fn("chop", code=CODE + "# b\n"), workflow="w-v1", derived_from="trim@v1")
    other.save_function(fn("slice", code=CODE + "# c\n"), workflow="w-v1", derived_from="gone@v4")
    exp = export(other, tmp_path / "exp", ["split", "chop", "slice"])  # cut and trim are not in it
    manifest = json.loads((exp / "export.json").read_text())
    assert set(manifest["derived_from"]) == {"cut@v1", "trim@v1", "gone@v4"}
    assert manifest["derived_from"]["cut@v1"]["code_hash"] == other.get_function("cut", 1)["meta"]["code_hash"]
    assert manifest["derived_from"]["gone@v4"] == {"name": "gone", "version": 4, "code_hash": None, "spec_hash": None}
    mine.save_function(fn("cut"), workflow="x-v1")  # identical here
    mine.save_function(fn("trim", code=CODE + "# not theirs\n"), workflow="x-v1")  # a trim, not theirs
    confirm(mine, exp, capsys)
    assert mine.get_function("split", 1)["meta"]["derived_from"] == "cut@v1"
    chop = mine.get_function("chop", 1)["meta"]
    assert "derived_from" not in chop and chop["derived_from_export"] == manifest["derived_from"]["trim@v1"]
    assert mine.get_function("slice", 1)["meta"]["derived_from_export"]["name"] == "gone"
    # the round trip's one exception: a derived_from that could not be mapped comes back as derived_from_export
    empty = CS.Store(tmp_path / "empty")
    confirm(empty, exp, capsys)
    again = export(empty, tmp_path / "again", ["split", "chop", "slice"])
    differ = sorted(r for r in sums(exp) if r != "export.json" and sums(exp)[r] != sums(again).get(r))
    assert differ == ["functions/chop/v1/meta.json", "functions/slice/v1/meta.json", "functions/split/v1/meta.json"]
    for name, field in (("chop", "trim@v1"), ("slice", "gone@v4"), ("split", "cut@v1")):
        meta = json.loads((again / f"functions/{name}/v1/meta.json").read_text())
        assert "derived_from" not in meta and meta["derived_from_export"]["name"] == field.split("@")[0]


def test_derived_from_inside_the_export_follows_a_renumber(mine, capsys, tmp_path):
    other = CS.Store(tmp_path / "other")
    two_splits(other)
    other.save_function(fn("split", code=CODE + "# v3\n"), workflow="w-v1", derived_from="split@v1")
    exp = export(other, tmp_path / "exp")
    own_split(mine)
    confirm(mine, exp, capsys, "split: next\n", tmp_path)
    assert mine.get_function("split", 5)["meta"]["derived_from"] == "split@v3"  # their v1 is v3 here


# ── 5. catalog_id from elsewhere is not this catalog's ──────────────────────

def test_an_imported_catalog_id_never_links_to_an_unrelated_local_function(theirs, mine, make_run, capsys, tmp_path):
    own_split(mine, versions=1)  # my split@v1: unrelated to theirs
    confirm(mine, export(theirs, tmp_path / "exp"), capsys, "split: name split_words\n", tmp_path)
    # the imported workflow, revised here: its split step says it came from split@v1 (their catalog's)
    approved = json.loads(theirs.get_workflow("mapreduce-wordcount", 1)["files"]["approved.json"])
    node = next(n for n in WorkflowSpec.model_validate(approved["spec"]).nodes if n.name == "split")
    node = node.model_copy(update={"code": code_of(theirs, "split", 1), "source": "catalog", "catalog_id": "split@v1",
                                   "origin_kind": "catalog", "origin_name": "split"})
    prior = WorkflowSpec(name="w", entry="split", nodes=[node])
    run_ = skeleton_run(make_run, FunctionSpec(name="split", inputs=node.inputs, outputs=node.outputs),
                        prior_spec=json.loads(prior.model_dump_json()), catalog_dir=str(mine.root))
    out = apply(run_, capsys, [{"node": "split", "decision": "adapt", "adapt_from": "cached", "adaptation_notes": "x"}])
    assert json.loads((run_ / "state.json").read_text())["catalog_sources"] == {}
    assert any("its origin split@v1 is not shown to be this catalog's split@v1" in n for n in out["notes"])
    # Gate 5
    s = json.loads((run_ / "state.json").read_text())
    spec = WorkflowSpec.model_validate(s["enriched_spec"])
    spec = spec.model_copy(update={"nodes": [n.model_copy(update={"code": n.code + "# revised\n"}) for n in spec.nodes]})
    s.update(spec=json.loads(spec.model_dump_json()), stage="finalize", workflow_id="genome-v1",
             mga={"split": {"status": "passed"}}, validation={"ok": True})
    (run_ / "state.json").write_text(json.dumps(s))
    import catalog_save as V
    got = V.main(["plan", "--session", str(run_)])
    p = json.loads(capsys.readouterr().out)
    assert got == 0 and "split@v1" not in json.dumps(p["lines"]) and p["questions"]  # my split: a question, not a link
    assert all(not str(x.get("reason") or "").startswith(("from split@v1", "adapted from split@v1")) for x in p["steps"])


def test_a_local_origin_carried_from_before_still_counts(mine, make_run, capsys, tmp_path):
    mine.save_function(fn("split_text"), workflow="w-v1")
    adapted_code = CODE + "# adapted\n"
    mine.save_function(fn("split_words", code=adapted_code), workflow="w-v1", derived_from="split_text@v1")
    prior = WorkflowSpec(name="w", entry="split_words", nodes=[
        fn("split_words", code=adapted_code, source="adapt", catalog_id="split_text@v1", origin_kind="cache",
           origin_name="split_words")])
    run_ = skeleton_run(make_run, FunctionSpec(name="split_words"), prior_spec=json.loads(prior.model_dump_json()),
                        catalog_dir=str(mine.root))
    apply(run_, capsys, [{"node": "split_words", "decision": "cached"}])
    assert json.loads((run_ / "state.json").read_text())["catalog_sources"] == {
        "split_words": R.record(mine.get_function("split_text", 1))}


# ── 6. paths on export ───────────────────────────────────────────────────────

def test_the_home_path_refuses_the_export_listing_every_file(mine, capsys, tmp_path):
    home = str(Path.home())
    mine.save_function(fn("a", description=f"Reads {home}/data.csv."), workflow="w-v1")
    mine.save_function(fn("b", description=f"Writes {home}/out.csv."), workflow="w-v1")
    mine.save_function(fn("c"), workflow="w-v1")
    out = run(["export", str(tmp_path / "exp"), *at(mine)], capsys, code=2)
    assert "nothing was exported: these files hold your home folder's path" in out["error"]
    for f in ("functions/a/function.json", "functions/a/v1/spec.json", "functions/b/function.json", "functions/b/v1/spec.json"):
        assert f"- {f}" in out["error"]
    assert "--allow-home-path" in out["error"] and not (tmp_path / "exp").exists()
    out = run(["export", str(tmp_path / "exp"), *at(mine), "--allow-home-path"], capsys)
    assert any("holds your home folder's path (--allow-home-path)" in w for w in out["warnings"])


def test_the_user_name_alone_is_a_warning(mine, capsys, tmp_path):
    mine.save_function(fn("a", description=f"Written by {getpass.getuser()} for the lab."), workflow="w-v1")
    out = run(["export", str(tmp_path / "exp"), *at(mine)], capsys)
    assert out["warnings"] and f"holds your user name ({getpass.getuser()})" in out["warnings"][0]


def test_no_exported_file_holds_the_home_path_and_stored_from_is_short(theirs, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    for p in exp.rglob("*"):
        if p.is_file():
            assert str(Path.home()).encode() not in p.read_bytes(), p
            assert str(tmp_path).encode() not in p.read_bytes(), p
    approved = json.loads((exp / "workflows/mapreduce-wordcount/v1/approved.json").read_text())
    assert approved["stored_from"]["project"] == "theirs"


def test_export_import_export_is_the_same_and_reimporting_into_the_original_writes_nothing(theirs, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    before = sums(theirs.root)
    p = plan(theirs, exp, capsys)  # stored_from differs (shortened): still the same versions
    assert not p["writes"] and "Nothing to import: everything is already here." in lines(p)
    assert sums(theirs.root) == before
    empty = CS.Store(tmp_path / "empty")
    confirm(empty, exp, capsys)
    again = export(empty, tmp_path / "again")
    a, b = sums(exp), sums(again)
    assert {k for k in set(a) | set(b) if a.get(k) != b.get(k)} <= {"export.json"}  # its time, at most
    assert json.loads((exp / "export.json").read_text())["functions"] == json.loads((again / "export.json").read_text())["functions"]


# ── 7. workflows ─────────────────────────────────────────────────────────────

def test_a_workflow_name_with_only_reservations_here_is_refused(theirs, mine, capsys, tmp_path):
    folder = mine.workflow_dir("mapreduce-wordcount") / CS.RESERVED / "v4"
    folder.mkdir(parents=True)
    (folder / "reservation.json").write_text(json.dumps({"project": "/p", "session": "s1"}))
    p = plan(mine, export(theirs, tmp_path / "exp"), capsys)
    assert ("`mapreduce-wordcount-v1` **cannot be imported:** this catalog has another workflow named mapreduce-wordcount "
            "(only reservations; none is the same as theirs)") in lines(p)
    assert "save it under another name on the machine it came from, then export again" in lines(p)


def second_version(store):
    files = store.get_workflow("mapreduce-wordcount", 1)["files"]
    approved = json.loads(files["approved.json"])
    approved["workflow_id"] = "mapreduce-wordcount-v2"
    with store.lock():
        store.publish(store.workflow_dir("mapreduce-wordcount") / "v2",
                      {**files, "approved.json": W.approved_bytes(approved)})


def test_a_number_reserved_here_is_refused_and_only_that_workflow(theirs, mine, capsys, tmp_path):
    confirm(mine, export(theirs, tmp_path / "exp1"), capsys)  # v1: the same workflow here
    second_version(theirs)
    folder = mine.workflow_dir("mapreduce-wordcount") / CS.RESERVED / "v2"
    folder.mkdir(parents=True)
    (folder / "reservation.json").write_text(json.dumps({"project": "/mine", "session": "s9"}))
    p = plan(mine, export(theirs, tmp_path / "exp2"), capsys)
    assert "`mapreduce-wordcount-v1` is already here (nothing to write)" in lines(p)
    assert ("`mapreduce-wordcount-v2` **cannot be imported:** mapreduce-wordcount-v2 is reserved here for /mine (session s9); "
            "save it under another name on the machine it came from, then export again") in lines(p)


def test_an_unrelated_workflow_name_is_refused_and_its_functions_still_come(theirs, mine, make_run, capsys, tmp_path):
    save(published_session(make_run, tmp_path, WORDCOUNT, project="mine", catalog=mine.root), capsys)
    mine_wf = mine.get_workflow("mapreduce-wordcount", 1)
    with mine.lock():  # my v1 is another workflow: other workflow.yml
        shutil.rmtree(mine.workflow_dir("mapreduce-wordcount") / "v1", onerror=lambda f, p_, e: (os.chmod(Path(p_).parent, 0o755), f(p_)))
        mine.publish(mine.workflow_dir("mapreduce-wordcount") / "v1",
                     {**mine_wf["files"], "workflow.yml": mine_wf["files"]["workflow.yml"] + b"# mine\n"})
    second_version(theirs)
    shutil.rmtree(theirs.workflow_dir("mapreduce-wordcount") / "v1", onerror=lambda f, p_, e: (os.chmod(Path(p_).parent, 0o755), f(p_)))
    theirs.save_function(fn("extra"), workflow="x-v1")
    exp = export(theirs, tmp_path / "exp")
    p = plan(mine, exp, capsys)
    assert ("`mapreduce-wordcount-v2` **cannot be imported:** this catalog has another workflow named mapreduce-wordcount "
            "(versions 1; none is the same as theirs)") in lines(p)
    out = confirm(mine, exp, capsys)
    assert out["written"] == ["functions/extra/v1"] and mine.workflow_versions("mapreduce-wordcount") == [1]


def test_an_identical_workflow_is_linked_and_labels_are_never_overwritten(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    confirm(mine, exp, capsys)
    mine.relabel_workflow("mapreduce-wordcount", "My words.")
    mine.relabel("split", 1, ["mine"], "My split text.")
    before = sums(mine.root)
    p = plan(mine, exp, capsys)
    assert "`mapreduce-wordcount-v1` is already here (nothing to write)" in lines(p) and not p["writes"]
    assert sums(mine.root) == before


# ── untrusted exports ────────────────────────────────────────────────────────

def bad(exp, capsys, mine, error):
    out = run(["import", str(exp), *at(mine)], capsys, code=2)
    assert error in out["error"], out["error"]
    assert not mine.root.exists()


def test_links_unknown_files_and_oversized_files_are_refused(theirs, mine, capsys, tmp_path, monkeypatch):
    exp = export(theirs, tmp_path / "exp")
    os.symlink("/etc/passwd", exp / "functions/split/v1/notes.txt")
    (exp / "functions/split/extra.sh").write_text("rm -rf /")
    os.symlink(tmp_path, exp / "workflows/elsewhere")
    out = run(["import", str(exp), *at(mine)], capsys, code=2)
    assert "functions/split/v1/notes.txt: a link" in out["error"] and "workflows/elsewhere: a link" in out["error"]
    assert "functions/split/extra.sh: not part of an export" in out["error"] and not mine.root.exists()
    exp2 = export(theirs, tmp_path / "exp2")
    monkeypatch.setattr(T, "MAX_FILE", 10)
    bad(exp2, capsys, mine, "bytes, more than 10")


def test_a_damaged_export_or_one_with_missing_links_is_refused(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    main = exp / "functions/map/v1/main.py"
    main.write_text(main.read_text() + "\n# changed\n")
    bad(exp, capsys, mine, "function map@v1 was changed after it was saved (its code differs)")
    exp2 = export(theirs, tmp_path / "exp2")
    shutil.rmtree(exp2 / "functions/reduce")
    out = run(["import", str(exp2), *at(mine)], capsys, code=2)
    assert "step reduce uses reduce@v1, which the export does not hold" in out["error"]


def test_dot_dot_names_and_a_device_file_are_refused(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    (exp / "functions" / "..split").mkdir()
    (exp / "functions" / "..split" / "main.py").write_text("x")
    os.mkfifo(exp / "functions/split/v1/pipe")  # not a regular file (a device needs root; never opened either way)
    out = run(["import", str(exp), *at(mine)], capsys, code=2)
    assert "functions/..split/: not part of an export" in out["error"]
    assert "functions/split/v1/pipe: not a regular file" in out["error"] and not mine.root.exists()
    # a ".." inside a file: uses.json naming a function outside the catalog
    exp2 = export(theirs, tmp_path / "exp2")
    uses = exp2 / "workflows/mapreduce-wordcount/v1/uses.json"
    data = json.loads(uses.read_text())
    data["steps"][0]["name"] = "../../outside"
    uses.write_text(json.dumps(data))
    out = run(["import", str(exp2), *at(mine)], capsys, code=2)
    assert "uses ../../outside@v1, which the export does not hold" in out["error"] and not mine.root.exists()


def test_hashes_that_do_not_match_are_refused(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    spec = exp / "functions/split/v1/spec.json"
    data = json.loads(spec.read_text())
    data["inputs"][0]["type"] = "csv"
    spec.write_text(json.dumps(data))
    bad(exp, capsys, mine, "function split@v1 was changed after it was saved (its spec differs)")
    exp2 = export(theirs, tmp_path / "exp2")
    manifest = json.loads((exp2 / "export.json").read_text())
    manifest["functions"][0]["code_hash"] = "v1:sha256:" + "0" * 64
    (exp2 / "export.json").write_text(json.dumps(manifest))
    bad(exp2, capsys, mine, "export.json gives other hashes for")
    exp3 = export(theirs, tmp_path / "exp3")
    uses = exp3 / "workflows/mapreduce-wordcount/v1/uses.json"
    data = json.loads(uses.read_text())
    data["steps"][1]["spec_hash"] = "v1:sha256:" + "1" * 64
    uses.write_text(json.dumps(data))
    bad(exp3, capsys, mine, "which the export does not hold with those hashes")


def test_the_older_layout_is_refused(mine, capsys, tmp_path):
    bad(E2, capsys, mine, "holds entries of the older catalog layout (5 functions, 1 workflows). This version of CURATE "
                          "imports only folders made by `catalog export`; nothing was imported.")


def test_choices_that_are_not_choices(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    own_split(mine)
    for text, error in (("split - next", "not a choice"), ("split: name Split", "is not a function name"),
                        ("nope: next", "choices for functions the export does not hold: nope"),
                        ("map: next", "`map` is not a conflict here"),
                        ("split: next\nsplit: next", "split is chosen twice")):
        (tmp_path / "c.txt").write_text(text)
        out = run(["import", str(exp), *at(mine), "--choices", str(tmp_path / "c.txt")], capsys, code=2)
        assert error in out["error"], text
    mine.save_function(fn("other_split", code=CODE + "# x\n"))
    (tmp_path / "c.txt").write_text("split: name other_split")
    out = run(["import", str(exp), *at(mine), "--choices", str(tmp_path / "c.txt")], capsys, code=2)
    assert "`other_split` is another function here" in out["error"]


# ── killed, and two at once ──────────────────────────────────────────────────

def count_writes(theirs, mine_root, tmp_path, monkeypatch) -> int:
    """How many writes (publish and _replace) an import of word count into an empty catalog makes."""
    calls = []
    for method in ("publish", "_replace"):
        real = getattr(CS.Store, method)
        monkeypatch.setattr(CS.Store, method, lambda self, *a, _r=real, **k: (calls.append(1), _r(self, *a, **k))[1])
    store = CS.Store(mine_root)
    exp = T.read_export(export(theirs, tmp_path / "count-exp"))
    T.run_import(store, exp, {}, T.plan(store, exp)["id"])
    monkeypatch.undo()
    return len(calls)


def test_a_killed_import_at_every_write_point_leaves_whole_versions_and_a_rerun_finishes(theirs, capsys, tmp_path, monkeypatch):
    """Each write in turn (the import record, every version, every function.json and workflow.json, the
    record marked done): killed just before it, then run again."""
    total = count_writes(theirs, tmp_path / "counted", tmp_path, monkeypatch)
    assert total >= 13  # record, 5 functions + their labels, 1 workflow + its labels, record done
    exp = export(theirs, tmp_path / "exp")
    for kill_at in range(total):
        mine = CS.Store(tmp_path / f"mine-{kill_at}")
        n = []
        for method in ("publish", "_replace"):
            real = getattr(CS.Store, method)

            def write(self, *a, _r=real, **k):
                if len(n) == kill_at:
                    raise KeyboardInterrupt("killed")
                n.append(1)
                return _r(self, *a, **k)
            monkeypatch.setattr(CS.Store, method, write)
        p = T.plan(mine, T.read_export(exp))
        with pytest.raises(KeyboardInterrupt):
            T.run_import(mine, T.read_export(exp), {}, p["id"])
        monkeypatch.undo()
        for name in mine.function_names():  # every version there is whole
            for v in mine.function_versions(name):
                mine.get_function(name, v)
        assert not list((mine.root / "functions").glob("*/v*.partial*"))
        confirm(mine, exp, capsys)
        assert sorted(mine.function_names()) == sorted(theirs.function_names()), kill_at
        assert mine.workflow_versions("mapreduce-wordcount") == [1]
        assert sums(mine.root / "functions") == sums(tmp_path / "counted" / "functions"), kill_at
        assert not plan(mine, exp, capsys)["writes"], kill_at


def test_two_imports_at_once(theirs, mine, capsys, tmp_path):
    exp = export(theirs, tmp_path / "exp")
    p = T.plan(mine, T.read_export(exp))
    results = []

    def go():
        try:
            results.append(T.run_import(CS.Store(mine.root, lock_timeout=10), T.read_export(exp), {}, p["id"])["written"])
        except T.PlanChanged:
            results.append("changed")
    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(map(str, results)).count("changed") == 1 and any(isinstance(r, list) and r for r in results)


# ── g. where "imported" is shown ─────────────────────────────────────────────

def test_show_and_reuse_say_a_version_was_imported(theirs, mine, make_run, capsys, tmp_path):
    confirm(mine, export(theirs, tmp_path / "exp"), capsys)
    out = run(["show", "split", *at(mine)], capsys)
    assert "from an export: verified on the machine that saved it, not here" in lines(out)
    hits = R.search_lines(mine, "split the text", 5, "wide", [])
    assert any("| imported: verified on the machine that saved it, stub-tested here before it runs" in h for h in hits)
    node = fn("split", source="catalog", catalog_id="split@v1", origin_kind="catalog", origin_name="split")
    run_ = make_run(spec=WorkflowSpec(name="w", entry="split", nodes=[node]), catalog_dir=str(mine.root), stage="reuse")
    s = json.loads((run_ / "state.json").read_text())
    gate2 = S.show_gate(s, 2)
    assert "← [catalog] split@v1 (imported; stub-tested here before it runs)" in gate2, gate2
