"""Gate 5 saves the workflow too: uses.json, approved.json without code, rebuilt byte for byte (step 13, commit 6)."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import catalog_reuse as R
import catalog_save as V
import catalog_store as CS
import catalog_workflow as W
import ids
import spec as S
from conftest import ok
from curate_models import FunctionSpec, WorkflowSpec
from test_catalog_reuse import CODE, adapted, cat, finished, fn, reused

PLUGIN = Path(__file__).resolve().parents[1]
FIX = PLUGIN / "tests" / "fixtures" / "saved-versions"
WORDCOUNT, WEATHER, WEATHER_OTHER = "mapreduce-wordcount-v1", "corvallis-winter-weather-v1", "corvallis-winter-weather-v1-other-project"
NOTHING = "Nothing of the workflow was written; the functions above that were saved stay saved."


def identity(which) -> dict:
    return json.loads((FIX / which / "identity.json").read_text())


def published_session(make_run, tmp_path, which, project="project", mga=None, catalog=None, **state):
    """A finished session of the real version `which` (fixtures/saved-versions), published in its project."""
    ident = identity(which)
    approved = json.loads((FIX / which / "version" / "approved.json").read_text())
    project = tmp_path / project
    ids.claim_workflows_root(project)
    vdir = ids.version_dir(project, ident["workflow_id"])
    shutil.copytree(FIX / which / "version", vdir)
    assert ids.version_hash(vdir) == ident["version_hash"]  # the fixture is the published version
    statuses = {k: v["status"] for k, v in ident["mga"].items()}
    statuses.update(mga or {})
    return make_run(spec=approved["spec"], project=project, stage="finalize", workflow_id=ident["workflow_id"],
                    workflow_name=ids.parse_workflow_id(ident["workflow_id"])[0], version_dir=str(vdir),
                    version_hash=ident["version_hash"], validation={"ok": True},
                    mga={k: {"status": v} for k, v in statuses.items() if v is not None},
                    **({"catalog_dir": str(catalog)} if catalog else {}), **state)


def plan(run, capsys) -> dict:
    return ok(V, ["plan", "--session", str(run)], capsys)


def save(run, capsys, workflow=True, code=0) -> dict:
    p = plan(run, capsys)
    got = V.main(["save", "--session", str(run), "--plan", p["plan"], *(["--workflow"] if workflow else [])])
    out = json.loads(capsys.readouterr().out)
    assert got == code, out
    return out


def state(run) -> dict:
    return json.loads((run / "state.json").read_text())


def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and CS.LOCK not in p.name}


def name_of(which) -> str:
    return ids.parse_workflow_id(identity(which)["workflow_id"])[0]


def writable(path: Path):
    path.chmod(0o644)
    return path


# ── 1. what is stored, and the version rebuilt from it (D5) ──────────────────

@pytest.mark.parametrize("which", [WORDCOUNT, WEATHER])
def test_the_rebuilt_version_is_the_published_one_byte_for_byte(make_run, capsys, tmp_path, which):
    run = published_session(make_run, tmp_path, which)
    out = save(run, capsys)
    name = name_of(which)
    assert out["workflow"] == {"ok": True, "workflow_id": identity(which)["workflow_id"], "saved": True,
                               "already_there": False, "name": name, "version": 1}
    folder = tmp_path / "catalog" / "workflows" / name / "v1"
    assert sorted(p.name for p in folder.iterdir()) == ["approved.json", "inputs.yml", "uses.json", "workflow.yml"]
    original = FIX / which / "version"
    for f in ("workflow.yml", "inputs.yml"):
        assert (folder / f).read_bytes() == (original / f).read_bytes()
    stored = json.loads((folder / "approved.json").read_text())
    assert all("code" not in n for n in stored["spec"]["nodes"])  # D5: no code
    assert stored["stored_from"]["project"] == str(tmp_path / "project") and stored["stored_from"]["session"] == run.name
    uses = json.loads((folder / "uses.json").read_text())
    assert uses["format"] == 1 and [u["step"] for u in uses["steps"]] == [n["name"] for n in stored["spec"]["nodes"]]
    assert {u["kind"] for u in uses["steps"]} == {"function"} and all(u["version"] == 1 for u in uses["steps"])
    assert state(run)["catalog_workflow"] == {"workflow_id": identity(which)["workflow_id"], "name": name, "version": 1}

    rebuilt = W.rebuild(cat(tmp_path), name, 1, tmp_path / "rebuilt")
    assert (rebuilt / "approved.json").read_bytes() == (original / "approved.json").read_bytes()
    assert ids.version_hash(rebuilt) == identity(which)["version_hash"]
    assert tree(rebuilt) == tree(original)
    yml = (rebuilt / "workflow.yml").read_text()
    assert f"curate:content_hash: {stored['content_hash']}" in yml and ids.draft_content_hash(rebuilt) == stored["content_hash"]


@pytest.mark.parametrize("which", [WORDCOUNT, WEATHER])
def test_saving_twice_changes_nothing(make_run, capsys, tmp_path, which):
    run = published_session(make_run, tmp_path, which)
    save(run, capsys)
    before = tree(tmp_path / "catalog")
    out = save(run, capsys)
    assert out["workflow"]["saved"] is False and out["workflow"]["already_there"] is True
    assert out["workflow"]["from"].startswith(f"(from {tmp_path / 'project'}, session {run.name}, saved ")
    assert tree(tmp_path / "catalog") == before
    assert plan(run, capsys)["workflow_line"].endswith(": nothing to write")


def test_the_gate5_preview_says_what_happens_to_the_workflow(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    preview = S.save_preview(state(run))
    assert "Workflow: `mapreduce-wordcount-v1` → new version 1 of `mapreduce-wordcount`" in preview
    assert not (tmp_path / "catalog" / "workflows").exists()  # the preview writes nothing


def test_a_session_without_a_published_version(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused(), workflow_id=None)
    assert plan(run, capsys)["workflow_line"] == "Workflow: none to save: no published version to store (Gate 4 approval publishes it)"
    out = save(run, capsys, code=1)
    assert out["workflow"]["reason"] == f"no published version to store (Gate 4 approval publishes it). {NOTHING}"


# ── 2. D6: all its functions, verified, first ────────────────────────────────

@pytest.mark.parametrize("status", ["failed", "external_only", "reused_failed", "pending", None])
def test_one_unverified_function_refuses_the_whole_workflow(make_run, capsys, tmp_path, status):
    run = published_session(make_run, tmp_path, WORDCOUNT, mga={"reduce": status})
    why = (f"step `reduce`: not verified (stub test: {status or 'not run'}). A workflow is saved only with all its "
           "functions; the verified functions can still be saved")
    assert plan(run, capsys)["workflow_line"] == f"Workflow: `mapreduce-wordcount-v1` → **cannot be saved:** {why}"
    out = save(run, capsys, code=1)
    assert [x["step"] for x in out["saved"]] == ["generate_text", "split", "map", "shuffle"]  # these are valid versions
    assert out["workflow"] == {"ok": False, "workflow_id": "mapreduce-wordcount-v1", "saved": False,
                               "already_there": False, "reason": f"{why}. {NOTHING}"}
    assert not (tmp_path / "catalog" / "workflows").exists() and "catalog_workflow" not in state(run)


def test_a_function_the_user_chose_not_to_save_refuses_the_workflow(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    (run / "answers.json").write_text(json.dumps({"answers": {"map": "skip"}}))
    ok(V, ["set", "--session", str(run), "--json", str(run / "answers.json")], capsys)
    assert "step `map`: you chose not to save it." in plan(run, capsys)["workflow_line"]
    assert not save(run, capsys, code=1)["workflow"]["saved"]


def test_a_function_save_that_fails_leaves_the_workflow_unwritten(make_run, capsys, tmp_path, monkeypatch):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    real = CS.Store.save_function

    def failing(self, function, **kw):
        if function.name == "shuffle":
            raise CS.StoreError("shuffle could not be written")
        return real(self, function, **kw)
    monkeypatch.setattr(CS.Store, "save_function", failing)
    out = save(run, capsys, code=1)
    assert out["failed"] == [{"step": "shuffle", "reason": "shuffle could not be written"}]
    assert out["workflow"]["reason"] == f"not all its functions were saved (see failed and not_tried). {NOTHING}"
    assert not (tmp_path / "catalog" / "workflows").exists()


def test_functions_only_does_not_save_the_workflow(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    out = save(run, capsys, workflow=False)
    assert "workflow" not in out and not (tmp_path / "catalog" / "workflows").exists()
    assert len(state(run)["catalog_functions"]) == 5


# ── 3. the function versions it uses are checked at save time ────────────────

def functions_saved(make_run, capsys, tmp_path, which=WORDCOUNT):
    run = published_session(make_run, tmp_path, which)
    save(run, capsys, workflow=False)
    s = state(run)
    pub = W.published(s)
    files = W.files_to_store(pub, W.uses(pub, s["catalog_functions"]), tmp_path / "project", run.name)
    return run, pub, files


def test_a_damaged_function_version_refuses_the_workflow(make_run, capsys, tmp_path):
    run, pub, files = functions_saved(make_run, capsys, tmp_path)
    main = writable(tmp_path / "catalog" / "functions" / "split" / "v1" / "main.py")
    main.write_text(main.read_text() + "# edited\n")
    with pytest.raises(CS.LinkProblem, match=r"step split: function split@v1 was changed after it was saved"):
        cat(tmp_path).save_workflow(pub["name"], 1, files)  # checked under the lock
    out = save(run, capsys, code=1)  # and the plan already says so
    assert "step `split`: cannot be saved (the version it came from cannot be used" not in out["workflow"]["reason"]
    assert out["workflow"]["reason"].startswith("step `split`: cannot be saved (function split@v1 was changed after it was saved")
    assert not (tmp_path / "catalog" / "workflows").exists()


def test_a_missing_function_version_refuses_the_workflow(make_run, capsys, tmp_path):
    run, pub, files = functions_saved(make_run, capsys, tmp_path)
    shutil.rmtree(tmp_path / "catalog" / "functions" / "map" / "v1")
    with pytest.raises(CS.LinkProblem, match=r"step map: function map@v1 is no longer in the catalog"):
        cat(tmp_path).save_workflow(pub["name"], 1, files)
    assert not (tmp_path / "catalog" / "workflows").exists()


def test_the_same_number_with_other_code_refuses_the_workflow(make_run, capsys, tmp_path):
    run, pub, files = functions_saved(make_run, capsys, tmp_path)
    shutil.rmtree(tmp_path / "catalog" / "functions" / "map" / "v1")
    cat(tmp_path).save_function(fn("map"))  # map@v1 again, other code
    with pytest.raises(CS.LinkProblem, match=r"step map: function map@v1 in the catalog is not the one this workflow uses"):
        cat(tmp_path).save_workflow(pub["name"], 1, files)


def test_a_newer_function_version_saved_meanwhile_does_not_matter(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    save(run, capsys, workflow=False)
    split = FunctionSpec.model_validate(next(n for n in state(run)["spec"]["nodes"] if n["name"] == "split"))
    assert cat(tmp_path).save_function(split.model_copy(update={"code": split.code + "# v2\n"}))["version"] == 2
    out = save(run, capsys)
    assert out["workflow"]["saved"] is True
    uses = json.loads((tmp_path / "catalog" / "workflows" / "mapreduce-wordcount" / "v1" / "uses.json").read_text())
    assert next(u for u in uses["steps"] if u["step"] == "split")["version"] == 1
    assert (W.rebuild(cat(tmp_path), "mapreduce-wordcount", 1, tmp_path / "r") / "approved.json").read_bytes() == \
        (FIX / WORDCOUNT / "version" / "approved.json").read_bytes()


# ── 4. the version number Gate 4 published, already in the catalog ───────────

def test_the_same_version_from_another_project_is_already_there(make_run, capsys, tmp_path):
    first = published_session(make_run, tmp_path, WORDCOUNT)
    save(first, capsys)
    before = tree(tmp_path / "catalog")
    second = published_session(make_run, tmp_path, WORDCOUNT, project="other")
    p = plan(second, capsys)
    assert p["workflow_line"].startswith(f"Workflow: `mapreduce-wordcount-v1` → already in the catalog (from {tmp_path / 'project'}, "
                                         f"session {first.name}, saved ")
    out = save(second, capsys)
    assert out["workflow"]["already_there"] is True and tree(tmp_path / "catalog") == before
    assert state(second)["catalog_workflow"]["version"] == 1


def test_the_same_version_number_with_other_content_is_refused_naming_the_project(make_run, capsys, tmp_path):
    first = published_session(make_run, tmp_path, WEATHER)
    save(first, capsys)
    workflows = tree(tmp_path / "catalog" / "workflows")
    second = published_session(make_run, tmp_path, WEATHER_OTHER, project="demo")
    why = (f"corvallis-winter-weather-v1 is already in the catalog (from {tmp_path / 'project'}, session {first.name}, "
           "saved ")
    line = plan(second, capsys)["workflow_line"]
    assert line.startswith(f"Workflow: `corvallis-winter-weather-v1` → **cannot be saved:** {why}")
    assert line.endswith(") with other content; a version is never overwritten")
    out = save(second, capsys, code=1)
    assert {x["step"] for x in out["saved"]} == {"download_ghcn_data", "compare_winter_variable", "plot_winter_comparison"}
    assert out["workflow"]["reason"].startswith(why) and out["workflow"]["reason"].endswith(NOTHING)
    assert tree(tmp_path / "catalog" / "workflows") == workflows


def test_the_store_never_overwrites_a_version(make_run, capsys, tmp_path):
    run, pub, files = functions_saved(make_run, capsys, tmp_path)
    store = cat(tmp_path)
    store.save_workflow(pub["name"], 1, files)
    with pytest.raises(CS.VersionExists, match=r"mapreduce-wordcount v1 is already in the catalog \(from .*\), with other "
                                                "content; a version is never overwritten"):
        store.save_workflow(pub["name"], 1, {**files, "inputs.yml": b"other: 1\n"})


# ── 5. workflow.json ─────────────────────────────────────────────────────────

def test_workflow_json_follows_the_latest_version_unless_edited_by_hand(make_run, capsys, tmp_path):
    run, pub, files = functions_saved(make_run, capsys, tmp_path)
    store, folder = cat(tmp_path), tmp_path / "catalog" / "workflows" / "mapreduce-wordcount"

    def version(description, n):
        approved = json.loads(files["approved.json"])
        approved["spec"]["description"] = description
        store.save_workflow(pub["name"], n, {**files, "approved.json": W.approved_bytes(approved),
                                             "workflow.yml": files["workflow.yml"] + f"# {n}\n".encode()})
        return json.loads((folder / "workflow.json").read_text())
    first = version("count words", 1)
    assert first == {"name": "mapreduce-wordcount", "description": "count words", "created": first["created"], "latest": 1}
    assert version("count words, better", 2) == {**first, "description": "count words, better", "latest": 2}
    labels = json.loads((folder / "workflow.json").read_text())
    writable(folder / "workflow.json").write_text(json.dumps({**labels, "description": "my own words"}))
    assert version("count words, v3", 3) == {**first, "description": "my own words", "latest": 3}
    assert store.workflow_labels("mapreduce-wordcount")["latest"] == 3 and store.workflow_names() == ["mapreduce-wordcount"]


# ── 6. versions that cannot be stored, and what rebuild refuses ──────────────

def test_a_version_published_before_approved_json_is_not_stored(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    vdir = Path(state(run)["version_dir"])
    vdir.chmod(0o755)
    (vdir / "approved.json").unlink()
    line = plan(run, capsys)["workflow_line"]
    assert line == ("Workflow: `mapreduce-wordcount-v1` → **cannot be saved:** mapreduce-wordcount-v1 was published before versions "
                    "carried approved.json; it cannot be stored without its code (the older layout still keeps it)")
    out = save(run, capsys, code=1)
    assert len(out["saved"]) == 5 and not (tmp_path / "catalog" / "workflows").exists()


def test_a_version_with_files_the_catalog_does_not_keep(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    vdir = Path(state(run)["version_dir"])
    vdir.chmod(0o755)
    (vdir / "NOTES.md").write_text("x")
    s = state(run)
    s["version_hash"] = ids.version_hash(vdir)
    (run / "state.json").write_text(json.dumps(s))
    assert plan(run, capsys)["workflow_line"].endswith("mapreduce-wordcount-v1 has files the catalog does not keep: NOTES.md")


def test_a_version_changed_after_publishing_is_not_stored(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    writable(Path(state(run)["version_dir"]) / "inputs.yml").write_text("changed: 1\n")
    assert plan(run, capsys)["workflow_line"].endswith("the version mapreduce-wordcount-v1 changed after it was published "
                                                       f"({state(run)['version_dir']})")


def test_rebuild_refuses_a_kind_it_does_not_know_and_a_damaged_function(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    save(run, capsys)
    store, uses = cat(tmp_path), tmp_path / "catalog" / "workflows" / "mapreduce-wordcount" / "v1" / "uses.json"
    original = uses.read_text()
    data = json.loads(original)
    data["steps"][0]["kind"] = "tool"
    writable(uses).write_text(json.dumps(data))
    with pytest.raises(CS.DamagedVersion, match="steps of a kind this version of CURATE does not know: tool"):
        W.rebuild(store, "mapreduce-wordcount", 1, tmp_path / "r1")
    uses.write_text(original)
    main = writable(tmp_path / "catalog" / "functions" / "reduce" / "v1" / "main.py")
    main.write_text(main.read_text() + "#\n")
    with pytest.raises(CS.LinkProblem, match="step reduce: function reduce@v1 was changed after it was saved"):
        W.rebuild(store, "mapreduce-wordcount", 1, tmp_path / "r2")


# ── 7. failures while writing ────────────────────────────────────────────────

def test_a_busy_catalog_saves_nothing_of_the_workflow(make_run, capsys, tmp_path, monkeypatch):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    save(run, capsys, workflow=False)
    monkeypatch.setenv(CS.LOCK_TIMEOUT_ENV, "0")
    with open(tmp_path / "catalog" / CS.LOCK, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        out = save(run, capsys, code=1)
    assert out["workflow"]["reason"].startswith("the catalog is busy: waited 0 s for its lock")
    assert out["workflow"]["reason"].endswith(NOTHING) and not (tmp_path / "catalog" / "workflows").exists()


def test_a_full_disk_saves_nothing_of_the_workflow(make_run, capsys, tmp_path, monkeypatch):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    save(run, capsys, workflow=False)
    real = Path.write_bytes

    def full(self, data):
        if f"{os.sep}{CS.TMP}{os.sep}" in str(self):
            raise OSError(28, "No space left on device")
        return real(self, data)
    monkeypatch.setattr(Path, "write_bytes", full)
    out = save(run, capsys, code=1)
    assert out["workflow"]["reason"] == f"[Errno 28] No space left on device. {NOTHING}"
    assert not (tmp_path / "catalog" / CS.TMP).exists()
    assert not any((tmp_path / "catalog" / "workflows").rglob("v*"))


KILL = """
import os, sys
sys.path.insert(0, {scripts!r})
import catalog_save, catalog_store
point, session, plan = sys.argv[1:4]
die = lambda: os._exit(9)
if point == "before the version folder is renamed into place":
    rename = os.rename
    def renamed(a, b, *k, **kw):
        if os.sep + "workflows" + os.sep in str(b):
            die()
        return rename(a, b, *k, **kw)
    os.rename = renamed
elif point == "after the version is published, before workflow.json":
    publish = catalog_store.Store.publish
    def published(self, dest, files):
        publish(self, dest, files)
        if dest.parent.parent.name == "workflows":
            die()
    catalog_store.Store.publish = published
elif point == "after workflow.json, before the session records it":
    replace = catalog_store.Store._replace
    def replaced(self, path, data):
        replace(self, path, data)
        if path.name == "workflow.json":
            die()
    catalog_store.Store._replace = replaced
sys.exit(catalog_save.main(["save", "--session", session, "--plan", plan, "--workflow"]))
"""


def normal(files: dict) -> dict:
    """A catalog's files without the times and where it came from (those differ between two saves)."""
    out = {}
    for k, v in files.items():
        if k.endswith(".json"):
            data = json.loads(v)
            for key in ("created", "saved_at", "stored_from"):
                data.pop(key, None)
            v = json.dumps(data, sort_keys=True).encode()
        out[k] = v
    return out


@pytest.mark.parametrize("point", ["before the version folder is renamed into place",
                                   "after the version is published, before workflow.json",
                                   "after workflow.json, before the session records it"])
def test_a_killed_save_leaves_a_whole_version_or_none_and_a_rerun_finishes_it(make_run, capsys, tmp_path, point):
    reference = published_session(make_run, tmp_path, WORDCOUNT, project="ref", catalog=tmp_path / "ref-catalog")
    save(reference, capsys)
    run = published_session(make_run, tmp_path, WORDCOUNT)
    script = tmp_path / "kill.py"
    script.write_text(KILL.format(scripts=str(PLUGIN / "scripts")))
    p = plan(run, capsys)["plan"]
    killed = subprocess.run([sys.executable, str(script), point, str(run), p], capture_output=True, text=True)
    assert killed.returncode == 9, killed.stdout + killed.stderr

    workflow = tmp_path / "catalog" / "workflows" / "mapreduce-wordcount"
    v1 = workflow / "v1"
    if point.startswith("before"):
        assert not v1.exists()
    else:  # whole, read-only
        assert sorted(p.name for p in v1.iterdir()) == ["approved.json", "inputs.yml", "uses.json", "workflow.yml"]
        assert all(not os.access(p, os.W_OK) for p in v1.iterdir())
    assert (workflow / "workflow.json").exists() == point.startswith("after workflow.json")
    assert "catalog_workflow" not in state(run)

    out = save(run, capsys)  # the same save again
    assert out["workflow"]["ok"] and out["workflow"]["already_there"] == (not point.startswith("before"))
    assert state(run)["catalog_workflow"]["version"] == 1
    assert not (tmp_path / "catalog" / CS.TMP).exists()
    assert normal(tree(tmp_path / "catalog")) == normal(tree(tmp_path / "ref-catalog"))
    again = tree(tmp_path / "catalog")
    save(run, capsys)
    assert tree(tmp_path / "catalog") == again


# ── 8. derived_from ──────────────────────────────────────────────────────────

def meta(tmp_path, name, version) -> dict:
    return json.loads((tmp_path / "catalog" / "functions" / name / f"v{version}" / "meta.json").read_text())


def test_derived_from_a_version_of_the_same_function(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, adapted())  # adapted from split@v1
    cat(tmp_path).save_function(fn(code=CODE + "# v2\n"))
    assert save(run, capsys, workflow=False)["saved"][0]["version"] == 3
    assert meta(tmp_path, "split", 3)["derived_from"] == "split@v1"
    assert "derived_from" not in meta(tmp_path, "split", 2)


def test_derived_from_under_another_name(make_run, capsys, tmp_path):
    cat(tmp_path).save_function(fn("split_text"), workflow="word-count-v1")
    node = adapted("split_words", catalog_id="split_text@v1", origin_name="split_text")
    run = make_run(spec=WorkflowSpec(name="w", entry=node.name, nodes=[node]), stage="finalize", workflow_id="genome-v1",
                   mga={node.name: {"status": "passed"}}, validation={"ok": True},
                   catalog_sources={node.name: R.record(cat(tmp_path).get_function("split_text", 1))})
    out = save(run, capsys, workflow=False)
    assert [(x["name"], x["version"], x["created"]) for x in out["saved"]] == [("split_words", 1, True)]
    assert meta(tmp_path, "split_words", 1)["derived_from"] == "split_text@v1"


def test_derived_from_for_a_reused_function_changed_here(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused(dependencies=["pandas"]))
    assert save(run, capsys, workflow=False)["saved"][0]["version"] == 2
    assert meta(tmp_path, "split", 2)["derived_from"] == "split@v1"


def test_an_identical_save_writes_no_derived_from(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, adapted(code=fn().code), sources=False)  # adapted, yet the same as split@v1
    before = tree(tmp_path / "catalog")
    out = save(run, capsys, workflow=False)
    assert [(x["version"], x["created"]) for x in out["saved"]] == [(1, False)]
    assert tree(tmp_path / "catalog") == before and "derived_from" not in meta(tmp_path, "split", 1)


def test_an_origin_of_the_older_layout_is_no_derived_from(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path / "x", fn("fresh", catalog_id="6b447849-0000-4000-8000-000000000000"), sources=False)
    s = state(run)
    s["catalog_dir"] = str(tmp_path / "empty")
    (run / "state.json").write_text(json.dumps(s))
    save(run, capsys, workflow=False)
    assert "derived_from" not in json.loads((tmp_path / "empty" / "functions" / "fresh" / "v1" / "meta.json").read_text())
