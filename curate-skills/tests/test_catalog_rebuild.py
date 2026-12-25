"""Rebuilding a workflow saved in the catalog into a project, with imported code stub-tested here first
(step 13, commit 9c)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import catalog_cmd as K
import catalog_rebuild as B
import catalog_save as V
import catalog_store as CS
import catalog_transfer as T
import emit
import ids
import spec as S
import stubtest
from conftest import ok
from test_catalog_transfer import confirm as import_confirm, export, sums
from test_catalog_workflow import WEATHER, WORDCOUNT, identity, published_session, save

E2 = Path(__file__).parent / "fixtures" / "e2-stages"
WID = "mapreduce-wordcount-v1"


def run(argv, capsys, code=0) -> dict:
    got = K.main(argv)
    out = json.loads(capsys.readouterr().out)
    assert got == code, out
    return out


def lines(out) -> str:
    return "\n".join(out.get("lines") or [])


def at(store) -> list[str]:
    return ["--catalog-dir", str(store.root)]


def rplan(store, wid, project, capsys, *extra, code=0) -> dict:
    return run(["rebuild", wid, *at(store), "--project-dir", str(project), *map(str, extra)], capsys, code=code)


def rconfirm(store, wid, project, capsys, *extra, code=0, plan_extra=()) -> dict:
    p = rplan(store, wid, project, capsys, *plan_extra, *[x for x in extra if x != "--continue-untested"])
    return run(["rebuild", wid, *at(store), "--project-dir", str(project), *map(str, extra),
                *map(str, plan_extra), "--confirm", p["plan"]], capsys, code=code)


class Runner:
    """A stand-in for the stub test: {step: result}; a step not listed passes. Records what ran."""

    def __init__(self, results=None):
        self.results, self.ran, self.sessions = results or {}, [], []

    def __call__(self, session, step):
        self.ran.append(step)
        self.sessions.append(Path(session))
        assert (Path(session) / "functions" / step / f"{step}.py").is_file()
        r = self.results.get(step, {"ok": True})
        return {"ok": r.get("ok", True), "empty_external_inputs": r.get("empty", []), "tail": r.get("tail", "")}


@pytest.fixture
def fake(monkeypatch):
    r = Runner()
    monkeypatch.setattr(B, "_default_runner", r)
    return r


def their_catalog(make_run, capsys, tmp_path, which=WORDCOUNT, name="their-catalog") -> CS.Store:
    save(published_session(make_run, tmp_path, which, project=f"theirs-{which}", catalog=tmp_path / name), capsys)
    return CS.Store(tmp_path / name)


@pytest.fixture
def theirs(make_run, capsys, tmp_path):
    return their_catalog(make_run, capsys, tmp_path)


@pytest.fixture
def mine(theirs, capsys, tmp_path) -> CS.Store:
    """My catalog: word count imported from theirs."""
    store = CS.Store(tmp_path / "my-catalog")
    import_confirm(store, export(theirs, tmp_path / "exp"), capsys)
    return store


def external_catalog(make_run, capsys, monkeypatch, tmp_path, name="ext-catalog") -> tuple[CS.Store, str]:
    """A catalog holding a workflow with an external input: the scripts-only word count without its first
    step, so split reads input_text.txt from outside the workflow."""
    monkeypatch.setattr(emit, "faasr_py_validate", lambda wf, timeout=300: None)
    session = make_run()
    work = session / "work"
    drop = "generate_text"

    def strip(d):
        if isinstance(d, list):
            return [x for x in d if x.get("node") != drop]
        d["nodes"] = [n for n in d.get("nodes") or [] if n.get("name") != drop]
        d["edges"] = [e for e in d.get("edges") or [] if drop not in (e.get("from_node"), e.get("to_node"))]
        return d
    for f in ("skeleton", "candidates", "resolved"):
        (work / f"{f}.json").write_text(json.dumps(strip(json.loads((E2 / f"{f}.json").read_text()))))
    ok(S, ["skeleton", "--session", str(session), "--json", str(work / "skeleton.json")], capsys)
    ok(S, ["approve", "--session", str(session), "--gate", "1"], capsys)
    ok(S, ["apply-candidates", "--session", str(session), "--json", str(work / "candidates.json")], capsys)
    ok(S, ["merge-resolved", "--session", str(session), "--json", str(work / "resolved.json")], capsys)
    ok(S, ["approve", "--session", str(session), "--gate", "2"], capsys)
    s = json.loads((session / "state.json").read_text())
    code = {n["name"]: n["code"] for n in json.loads((E2 / "spec-with-code.json").read_text())["nodes"]}
    for n in s["spec"]["nodes"]:
        n["code"] = code[n["name"]]
    s["mga"] = {n["name"]: {"status": "passed", "attempts": 1} for n in s["spec"]["nodes"]}
    s["stage"] = "gate3"
    (session / "state.json").write_text(json.dumps(s))
    ok(S, ["approve", "--session", str(session), "--gate", "3"], capsys)
    emit.main(["bundle", "--session", str(session)])
    capsys.readouterr()
    ok(S, ["approve", "--session", str(session), "--gate", "4", "--on-duplicate", "keep"], capsys)
    s = json.loads((session / "state.json").read_text())
    s.update(stage="finalize", validation={"ok": True}, catalog_dir=str(tmp_path / name))
    (session / "state.json").write_text(json.dumps(s))
    p = ok(V, ["plan", "--session", str(session)], capsys)
    ok(V, ["save", "--session", str(session), "--plan", p["plan"], "--workflow"], capsys)
    return CS.Store(tmp_path / name), s["workflow_id"]


# ── the plan ──

def test_the_plan_lists_every_step_that_runs_marks_the_imported_ones_and_writes_nothing(mine, fake, capsys, tmp_path):
    project = tmp_path / "project"
    before = sums(mine.root)
    out = rplan(mine, WID, project, capsys)
    text = lines(out)
    assert out["to_test"] == ["generate_text", "split", "map", "shuffle", "reduce"]
    assert out["running"] == out["to_test"]
    for step in out["running"]:
        assert f"`{step}` ({step}@v1, **imported**)" in text
    assert "imported " in text and "from the export `" in text and "/exp`" in text
    assert f"Its code: `{mine.root}/functions/split/v1/main.py`" in text
    assert "**runs their code on this machine**" in text and "No step that runs declares a secret." in text
    assert ("**This code runs as you: it can read your files, including saved keys, and use the network. "
            "Continue only if you trust where it came from.**") in text
    assert "--confirm " + out["plan"] in text
    assert not project.exists() and sums(mine.root) == before and fake.ran == []


def test_a_workflow_with_no_imported_functions_asks_nothing_and_tests_nothing(theirs, fake, capsys, tmp_path):
    project = tmp_path / "project"
    out = rplan(theirs, WID, project, capsys)
    assert out["to_test"] == [] and "nothing is tested here, nothing to ask" in lines(out)
    assert "This code runs as you" not in lines(out)
    got = rconfirm(theirs, WID, project, capsys)
    assert fake.ran == [] and got["written"] == str(project / "workflows" / WID)
    assert ids.version_hash(project / "workflows" / WID) == identity(WORDCOUNT)["version_hash"]
    assert not B.note_path(project, WID).exists()  # nothing to say at "Start this run?"


def test_the_question_names_the_secrets_a_step_declares(mine, fake, capsys, tmp_path, monkeypatch):
    real = B.plan

    def with_secret(store, wid, project, test_data=None):
        p = real(store, wid, project, test_data)
        p["secrets"] = {"map": ["API_TOKEN"]}
        p["lines"] = B.plan_lines(p)
        return p
    monkeypatch.setattr(B, "plan", with_secret)
    text = lines(rplan(mine, WID, tmp_path / "project", capsys))
    assert "`map` (map@v1, **imported**); secrets: API_TOKEN" in text


# ── three results ──

def test_all_passed_records_each_pass_and_puts_the_version_into_the_project(mine, fake, capsys, tmp_path):
    project = tmp_path / "project"
    got = rconfirm(mine, WID, project, capsys)
    assert got["ok"] and set(got["results"].values()) == {"passed"}
    vdir = project / "workflows" / WID
    assert ids.version_hash(vdir) == identity(WORDCOUNT)["version_hash"]  # the same version hash
    rec = B.tested_records(mine, "split@v1")
    assert len(rec) == 1 and rec[0]["result"] == "passed" and rec[0]["machine"] == B.machine()
    uses = {u["step"]: u for u in mine.get_workflow("mapreduce-wordcount", 1)["uses"]["steps"]}
    assert (rec[0]["code_hash"], rec[0]["spec_hash"]) == (uses["split"]["code_hash"], uses["split"]["spec_hash"])
    assert set(rec[0]) >= {"code_hash", "spec_hash", "at", "machine", "workflow"}
    note = json.loads(B.note_path(project, WID).read_text())
    assert {e["result"] for e in note["imported"]} == {"passed"}
    # a second rebuild: tested already, the version is there and identical
    fake.ran.clear()
    again = rconfirm(mine, WID, project, capsys)
    assert fake.ran == [] and again["written"] is None and "already in the project, identical" in lines(again)


def test_an_imported_step_that_fails_stops_the_rebuild_and_records_nothing(mine, capsys, tmp_path, monkeypatch):
    r = Runner({"map": {"ok": False, "tail": "Traceback ...\nZeroDivisionError: division by zero"}})
    monkeypatch.setattr(B, "_default_runner", r)
    project = tmp_path / "project"
    got = rconfirm(mine, WID, project, capsys, code=1)
    assert got["stopped"] == "failed" and got["failed"] == ["map"]
    assert got["results"]["map"] == "failed" and got["results"]["split"] == "passed"
    assert got["results"]["shuffle"] == "not tested here" and got["results"]["reduce"] == "not tested here"
    text = lines(got)
    assert "ZeroDivisionError: division by zero" in text  # the error is printed before the folder goes
    assert "Nothing was put into the project" in text
    assert not (project / "workflows" / WID).exists() and not B.note_path(project, WID).exists()
    assert B.tested_records(mine, "map@v1") == []  # no pass for the failure
    assert [x["result"] for x in B.tested_records(mine, "split@v1")] == ["passed"]  # a pass is a pass
    assert B.tested_records(mine, "shuffle@v1") == []
    assert all(not s.exists() for s in r.sessions)  # the temporary session is gone after a failure


def test_a_step_after_one_that_was_not_tested_is_not_tested_whether_it_passed_or_failed(mine, capsys, tmp_path, monkeypatch):
    r = Runner({"split": {"ok": True, "empty": ["input_text.txt"]}, "reduce": {"ok": False, "tail": "boom"}})
    monkeypatch.setattr(B, "_default_runner", r)
    got = rconfirm(mine, WID, tmp_path / "project", capsys, code=1)
    assert got["results"] == {"generate_text": "passed", "split": "not tested here", "map": "not tested here",
                              "shuffle": "not tested here", "reduce": "not tested here"}
    assert got["stopped"] == "not tested here" and got["missing"] == ["input_text.txt"]
    text = lines(got)
    assert "`split` (split@v1): **not tested here**: it needs input_text.txt from outside the workflow" in text
    assert "`map` (map@v1): **not tested here**: it reads from split, which was not tested here" in text
    assert "`reduce` (reduce@v1): **not tested here**: it reads from shuffle, which was not tested here" in text
    assert "boom" in text  # its own failure is shown, though the result is "not tested here"
    assert got["options"] == ["Give test data (--test-data <folder>)", "Continue anyway", "Stop"]
    assert not (tmp_path / "project" / "workflows" / WID).exists()
    assert B.tested_records(mine, "split@v1") == [] and B.tested_records(mine, "reduce@v1") == []


def test_a_step_not_imported_that_fails_leaves_the_imported_ones_after_it_not_tested(make_run, theirs, capsys, tmp_path, monkeypatch):
    """Only map is imported; generate_text and split are saved here. split fails (say, no network)."""
    mine = CS.Store(tmp_path / "my-catalog")
    import_confirm(mine, export(theirs, tmp_path / "exp"), capsys)
    rec = json.loads(next((mine.root / "imports").glob("*.json")).read_text())
    rec["functions"] = [f for f in rec["functions"] if f["from"]["name"] == "map"]
    path = next((mine.root / "imports").glob("*.json"))
    os.chmod(path, 0o644)
    path.write_text(json.dumps(rec))
    r = Runner({"split": {"ok": False, "tail": "URLError: no network"}})
    monkeypatch.setattr(B, "_default_runner", r)
    out = rplan(mine, WID, tmp_path / "project", capsys)
    assert out["to_test"] == ["map"] and out["running"] == ["generate_text", "split", "map"]
    assert "`split` (split@v1, saved here)" in lines(out) and "`map` (map@v1, **imported**)" in lines(out)
    got = rconfirm(mine, WID, tmp_path / "project", capsys, code=1)
    assert got["results"] == {"generate_text": "passed", "split": "failed", "map": "not tested here"}
    assert got["stopped"] == "not tested here" and got["failed"] == []
    text = lines(got)
    assert "`map` (map@v1): **not tested here**: it reads from split, which failed here" in text
    assert "`split` (split@v1): **failed** (saved here; tested to feed the steps after it, not recorded)" in text
    assert "URLError: no network" in text
    assert B.tested_records(mine, "split@v1") == []


def test_continue_anyway_is_recorded_and_start_this_run_says_so(mine, capsys, tmp_path, monkeypatch):
    r = Runner({"split": {"ok": True, "empty": ["input_text.txt"]}})
    monkeypatch.setattr(B, "_default_runner", r)
    project = tmp_path / "project"
    got = rconfirm(mine, WID, project, capsys, "--continue-untested")
    assert got["ok"] and got["written"] and got["untested"] == ["split", "map", "shuffle", "reduce"]
    assert "Continued although `split`, `map`, `shuffle`, `reduce` were not tested here (your choice, recorded)" in lines(got)
    rec = B.tested_records(mine, "split@v1")
    assert rec[-1]["result"] == "not tested here" and rec[-1]["continued"] and rec[-1]["project"] == str(project.resolve())
    start = B.start_lines(project, WID, ids.version_hash(project / "workflows" / WID))
    assert any("`generate_text` (generate_text@v1, imported): stub-tested here" in x for x in start)
    assert any("`split` (split@v1, imported): **not tested here**: it needs input_text.txt" in x
               and "you chose to continue at rebuild" in x for x in start)


def test_stop_puts_nothing_into_the_project(mine, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(B, "_default_runner", Runner({"split": {"ok": True, "empty": ["input_text.txt"]}}))
    project = tmp_path / "project"
    got = rconfirm(mine, WID, project, capsys, code=1)
    assert got["stopped"] == "not tested here" and not project.exists()


# ── --test-data ──

def test_test_data_turns_not_tested_into_a_pass(make_run, capsys, monkeypatch, tmp_path):
    ext, wid = external_catalog(make_run, capsys, monkeypatch, tmp_path)
    mine = CS.Store(tmp_path / "my-catalog")
    import_confirm(mine, export(ext, tmp_path / "exp"), capsys)
    project = tmp_path / "target"  # not the project the session published in
    calls = []

    def runner(session, step):
        data = Path(session) / "functions" / step / "test_data"
        calls.append((step, sorted(p.name for p in data.iterdir())))
        empty = ["input_text.txt"] if step == "split" and not (data / "input_text.txt").exists() else []
        return {"ok": True, "empty_external_inputs": empty, "tail": ""}
    monkeypatch.setattr(B, "_default_runner", runner)
    out = rplan(mine, wid, project, capsys)
    assert "reads from outside the workflow: input_text.txt (not given: an empty file stands in" in lines(out)
    got = rconfirm(mine, wid, project, capsys, code=1)
    assert got["results"]["split"] == "not tested here" and got["missing"] == ["input_text.txt"]
    # later, with the file: a pass
    data = tmp_path / "my-data"
    data.mkdir()
    (data / "input_text.txt").write_text("cat dog bird\n")
    (data / "notes.md").write_text("not an input")
    (data / "link.txt").symlink_to(data / "notes.md")
    before = sums(data)
    out = rplan(mine, wid, project, capsys, "--test-data", data)
    text = lines(out)
    assert "input_text.txt (from --test-data: input_text.txt)" in text
    assert "--test-data: 2 files read; not matched to any input, so not used: notes.md" in text
    assert "--test-data: link.txt (a link: not read)" in text
    calls.clear()
    got = rconfirm(mine, wid, project, capsys, plan_extra=("--test-data", data))
    assert got["ok"] and set(got["results"].values()) == {"passed"}
    assert ("split", ["input_text.txt"]) in calls
    assert B.tested_records(mine, "split@v1")[-1]["result"] == "passed"
    # read only, and never copied into the catalog, the project or an export
    assert sums(data) == before
    for root in (mine.root, project):
        assert not [p for p in root.rglob("input_text.txt")]
    out = tmp_path / "exp2"
    T.export(mine, out)
    assert not list(out.rglob("input_text.txt")) and not (out / B.TESTED).exists()


def test_the_real_stub_test_with_and_without_test_data(make_run, capsys, monkeypatch, tmp_path):
    """No stand-in: stubtest.py runs the imported code in the temporary session folder."""
    ext, wid = external_catalog(make_run, capsys, monkeypatch, tmp_path)
    mine = CS.Store(tmp_path / "my-catalog")
    import_confirm(mine, export(ext, tmp_path / "exp"), capsys)
    project = tmp_path / "target"  # not the project the session published in
    got = rconfirm(mine, wid, project, capsys, code=1)
    assert got["results"]["split"] == "not tested here" and got["missing"] == ["input_text.txt"]
    assert set(list(got["results"].values())[1:]) == {"not tested here"}
    data = tmp_path / "data"
    data.mkdir()
    (data / "input_text.txt").write_text(" ".join(["cat", "dog", "bird", "horse"] * 30) + "\n")
    got = rconfirm(mine, wid, project, capsys, plan_extra=("--test-data", data))
    assert got["ok"], lines(got)
    assert set(got["results"].values()) == {"passed"} and got["written"]
    assert not list(B.temp_base().glob(f"{os.getpid()}-*"))


# ── secrets ──

def test_imported_code_sees_only_the_secrets_its_step_declares(monkeypatch):
    monkeypatch.setenv("MY_DECLARED_TOKEN", "a")
    monkeypatch.setenv("OTHER_TOKEN", "b")
    monkeypatch.setenv("GH_PAT", "c")
    env = stubtest._env(["MY_DECLARED_TOKEN", "GH_PAT"])
    assert env["MY_DECLARED_TOKEN"] == "a" and "OTHER_TOKEN" not in env and "GH_PAT" not in env
    assert env["PATH"] == os.environ["PATH"] and env["MPLBACKEND"] == "Agg"
    full = stubtest._env()
    assert full["OTHER_TOKEN"] == "b" and "GH_PAT" not in full  # a session's stub test: as before


def test_the_real_stub_test_hides_undeclared_secrets(make_run, capsys, tmp_path, monkeypatch):
    session = tmp_path / "s"
    nd = session / "functions" / "peek"
    nd.mkdir(parents=True)
    (nd / "test_data").mkdir()
    (nd / "peek.py").write_text(
        "import os\n\ndef main(inputs, outputs, params):\n"
        "    open(list(outputs.values())[0], 'w').write(repr((os.environ.get('MY_DECLARED'), os.environ.get('NOT_DECLARED'))))\n")
    (nd / "peek.deps.txt").write_text("")
    spec = {"name": "w", "nodes": [{"name": "peek", "inputs": [], "outputs": [{"name": "out.txt"}], "rank": 1,
                                    "secrets": ["MY_DECLARED"]}], "edges": []}
    (session / "state.json").write_text(json.dumps({"spec": spec, "stubtest_mode": "strict"}))
    monkeypatch.setenv("MY_DECLARED", "yes")
    monkeypatch.setenv("NOT_DECLARED", "no")
    r = stubtest.run_stubtest(session, "peek", "strict", only_secrets=True)
    assert r["ok"], r["tail"]
    assert (nd / "test_output" / "out.txt").read_text() == "('yes', None)"
    r = stubtest.run_stubtest(session, "peek", "strict")
    assert (nd / "test_output" / "out.txt").read_text() == "('yes', 'no')"


# ── the temporary folders ──

def test_the_temporary_session_is_outside_the_project_never_a_session_and_gone_afterwards(mine, capsys, tmp_path, monkeypatch):
    seen = []

    def runner(session, step):
        seen.append(Path(session))
        return {"ok": True, "empty_external_inputs": [], "tail": ""}
    monkeypatch.setattr(B, "_default_runner", runner)
    project = tmp_path / "project"
    rconfirm(mine, WID, project, capsys)
    s = seen[0]
    assert s.parent == B.temp_base() and not s.is_relative_to(project) and not s.exists()
    assert not (project / ".curate" / "sessions").exists()


def test_a_killed_rebuild_leaves_no_partial_version_and_the_next_one_cleans_up(mine, capsys, tmp_path):
    project = tmp_path / "project"
    p = rplan(mine, WID, project, capsys)
    script = (f"import sys; sys.path[:0] = {[str(Path(B.__file__).parent)]!r}\n"
              "import os, catalog_rebuild as B, catalog_store as CS\n"
              "def runner(session, step):\n"
              "    os._exit(9)\n"  # killed in the middle of the tests
              "B._default_runner = runner\n"
              f"B.run(CS.Store({str(mine.root)!r}), {WID!r}, {str(project)!r}, {p['plan']!r})\n")
    assert subprocess.run([sys.executable, "-c", script]).returncode == 9
    left = [x for x in B.temp_base().iterdir() if B.SESSION_RX.fullmatch(x.name)
            and (B.temp_base() / (x.name + ".lock")).exists()]
    assert left  # its test session is still there, with its lock file (the lock itself went with the process)
    assert not (project / "workflows" / WID).exists()
    # killed after the build into workflows/, before the rename
    script2 = (f"import sys; sys.path[:0] = {[str(Path(B.__file__).parent)]!r}\n"
               "import os, catalog_rebuild as B, catalog_store as CS\n"
               "B._default_runner = lambda s, n: {'ok': True, 'empty_external_inputs': [], 'tail': ''}\n"
               "real = os.rename\n"
               "def rename(a, b):\n"
               "    if '.tmp-rebuild-' in str(a): os._exit(9)\n"
               "    return real(a, b)\n"
               "os.rename = rename\n"
               f"B.run(CS.Store({str(mine.root)!r}), {WID!r}, {str(project)!r}, {p['plan']!r})\n")
    assert subprocess.run([sys.executable, "-c", script2]).returncode == 9
    assert not (project / "workflows" / WID).exists()
    assert list((project / "workflows").glob(f".{WID}.tmp-rebuild-*"))
    assert ids.version_dir(project, WID) == project / "workflows" / WID  # not taken for a version
    got = rconfirm(mine, WID, project, capsys)
    assert got["ok"] and ids.version_hash(project / "workflows" / WID) == identity(WORDCOUNT)["version_hash"]
    assert "Deleted" in lines(got) and not list((project / "workflows").glob(f".{WID}.tmp-rebuild-*"))
    for x in left:
        assert not x.exists() and not x.with_name(x.name + ".lock").exists()


def test_two_rebuilds_at_once_never_delete_each_others_folders(mine, capsys, tmp_path):
    """One rebuild is in the middle of its tests (and of building into workflows/) while another starts: the
    second cleans up only folders whose lock is free, so the first one's folders stay and it finishes."""
    project = tmp_path / "project"
    p = rplan(mine, WID, project, capsys)
    go, waiting = tmp_path / "go", tmp_path / "waiting"
    held = B.claimed(ids.workflows_root(project) / f".{WID}.tmp-rebuild-1-abc")  # an unfinished version of a live rebuild
    ids.claim_workflows_root(project)
    with held as live_version:
        live_version.mkdir()
        script = (f"import sys, time; sys.path[:0] = {[str(Path(B.__file__).parent)]!r}\n"
                  "import os, pathlib, catalog_rebuild as B, catalog_store as CS\n"
                  "def runner(session, step):\n"
                  f"    pathlib.Path({str(waiting)!r}).write_text(str(session))\n"
                  f"    while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.05)\n"
                  "    return {'ok': True, 'empty_external_inputs': [], 'tail': ''}\n"
                  "B._default_runner = runner\n"
                  f"B.run(CS.Store({str(mine.root)!r}), {WID!r}, {str(tmp_path / 'other-project')!r}, sys.argv[1])\n")
        other = rplan(mine, WID, tmp_path / "other-project", capsys)
        first = subprocess.Popen([sys.executable, "-c", script, other["plan"]])
        try:
            for _ in range(600):
                if waiting.exists():
                    break
                import time
                time.sleep(0.05)
            live_session = Path(waiting.read_text())
            assert live_session.is_dir()
            gone = B.clean_leftovers(project)  # what a second rebuild does first
            assert str(live_session) not in gone and live_session.is_dir()
            assert str(live_version) not in gone and live_version.is_dir()
            # a folder without a lock file is left alone too
            stray = B.temp_base() / "1-0000dead"
            stray.mkdir(exist_ok=True)
            assert str(stray) not in B.clean_leftovers(project) and stray.is_dir()
            stray.rmdir()
        finally:
            go.write_text("")
            assert first.wait(timeout=120) == 0
        assert not live_session.exists()  # the first one removed its own folder when it finished
        assert (tmp_path / "other-project" / "workflows" / WID).is_dir()
    # the version folder's lock is free now: the next rebuild may delete it (here: claimed() already did)
    assert not live_version.exists()


# ── refusals ──

def test_another_version_with_that_id_in_the_project_is_refused(mine, fake, capsys, tmp_path):
    project = tmp_path / "project"
    ids.claim_workflows_root(project)
    (project / "workflows" / WID).mkdir()
    (project / "workflows" / WID / "workflow.yml").write_text("other\n")
    out = rplan(mine, WID, project, capsys, code=2)
    assert "is already in this project" in out["error"] and "with other content; a version is never overwritten" in out["error"]


def test_missing_damaged_unknown_kind_or_changed_hashes_are_refused(mine, fake, capsys, tmp_path):
    project = tmp_path / "project"
    out = rplan(mine, "mapreduce-wordcount-v7", project, capsys, code=2)
    assert "mapreduce-wordcount-v7 is not in the catalog" in out["error"] and "(it has mapreduce-wordcount v1)" in out["error"]
    out = rplan(mine, "nothing-here-v1", project, capsys, code=2)
    assert "nothing-here-v1 is not in the catalog" in out["error"]
    uses = mine.root / "workflows" / "mapreduce-wordcount" / "v1" / "uses.json"
    original = uses.read_bytes()
    os.chmod(uses, 0o644)
    data = json.loads(original)
    data["steps"][0]["kind"] = "container"
    uses.write_text(json.dumps(data))
    out = rplan(mine, WID, project, capsys, code=2)
    assert "steps of a kind this version of CURATE does not know: container" in out["error"]
    data["steps"][0]["kind"] = "function"
    data["steps"][0]["code_hash"] = "v1:sha256:" + "0" * 64
    uses.write_text(json.dumps(data))
    out = rplan(mine, WID, project, capsys, code=2)
    assert "cannot be rebuilt from the catalog" in out["error"]
    uses.write_bytes(original)
    main = mine.root / "functions" / "split" / "v1" / "main.py"
    os.chmod(main, 0o644)
    main.write_text(main.read_text() + "\n# changed\n")
    out = rplan(mine, WID, project, capsys, code=2)
    assert "cannot be rebuilt from the catalog" in out["error"] and "split" in out["error"]
    main.unlink()
    out = rplan(mine, WID, project, capsys, code=2)
    assert "cannot be rebuilt from the catalog" in out["error"]
    assert not project.exists()


def test_a_changed_plan_runs_and_writes_nothing(mine, fake, capsys, tmp_path):
    project = tmp_path / "project"
    p = rplan(mine, WID, project, capsys)
    with mine.lock():
        B._record(mine, "split@v1", {"result": "passed", "code_hash": "x", "spec_hash": "y", "at": "t", "machine": "m"})
    data = tmp_path / "d"
    data.mkdir()
    (data / "input_text.txt").write_text("x")
    out = run(["rebuild", WID, *at(mine), "--project-dir", str(project), "--test-data", str(data),
               "--confirm", p["plan"]], capsys, code=1)
    assert "the plan changed since it was shown" in out["error"] and fake.ran == [] and not project.exists()


# ── the full path: export, import, rebuild, up to "Start this run?" ──

@pytest.mark.parametrize("which", [WORDCOUNT, WEATHER])
def test_rebuilt_then_start_at_deploy_up_to_start_this_run(make_run, capsys, tmp_path, fake, which):
    theirs = their_catalog(make_run, capsys, tmp_path, which)
    mine = CS.Store(tmp_path / "my-catalog")
    import_confirm(mine, export(theirs, tmp_path / "exp"), capsys)
    wid = identity(which)["workflow_id"]
    project = tmp_path / "empty-project"
    project.mkdir()
    got = rconfirm(mine, wid, project, capsys)
    assert got["ok"] and ids.version_hash(project / "workflows" / wid) == identity(which)["version_hash"]
    out = ok(S, ["start", "--at", "deploy", "--workflow", wid, "--project-dir", str(project), "--dry-run"], capsys)
    assert out["start_options"][1] == "Yes, deploy to FaaSr (cloud)" and out["start_options"][-1] == "Stop"
    assert "Yes, run on Pegasus" in out["start_options"][0]
    assert "- Imported from another catalog (code written elsewhere):" in out["summary"]
    assert "imported): stub-tested here" in out["summary"]
    # the catalog cannot be read any more: the results recorded at rebuild
    os.rename(mine.root, tmp_path / "moved")
    out = ok(S, ["start", "--at", "deploy", "--workflow", wid, "--project-dir", str(project), "--dry-run"], capsys)
    assert "(as recorded at rebuild)" in out["summary"] and "cannot be read now" in out["summary"]


def test_start_this_run_says_nothing_extra_for_a_version_made_here(make_run, capsys, tmp_path, fake):
    theirs = their_catalog(make_run, capsys, tmp_path)
    project = tmp_path / "project"
    rconfirm(theirs, WID, project, capsys)
    out = ok(S, ["start", "--at", "deploy", "--workflow", WID, "--project-dir", str(project), "--dry-run"], capsys)
    assert "Imported" not in out["summary"]


def test_stub_tested_here_only_on_this_machine(mine, fake, capsys, tmp_path, monkeypatch):
    project = tmp_path / "project"
    rconfirm(mine, WID, project, capsys)
    vhash = ids.version_hash(project / "workflows" / WID)
    here = B.start_lines(project, WID, vhash)
    assert all("imported): stub-tested here 20" in x for x in here)
    monkeypatch.setattr(B, "machine", lambda: "another-machine")
    there = B.start_lines(project, WID, vhash)
    assert all(f"imported): stub-tested on {B.socket.gethostname()} 20" in x for x in there)
    assert f"stub-tested on {B.socket.gethostname()} 20" in lines(rplan(mine, WID, tmp_path / "p2", capsys))


# ── 10a: a session's stub test of imported code; doctor and the leftovers ──

PEEK = ("import os\n\ndef main(inputs, outputs, params):\n"
        "    open(list(outputs.values())[0], 'w').write(repr((os.environ.get('MY_DECLARED'), "
        "os.environ.get('NOT_DECLARED'))))\n")


def peek_session(tmp_path, catalog, sources=None, code=PEEK):
    session = tmp_path / "session"
    nd = session / "functions" / "peek"
    nd.mkdir(parents=True)
    (nd / "test_data").mkdir()
    (nd / "peek.py").write_text(code)
    (nd / "peek.deps.txt").write_text("")
    spec = {"name": "w", "nodes": [{"name": "peek", "inputs": [], "outputs": [{"name": "out.txt"}], "rank": 1,
                                    "secrets": ["MY_DECLARED"]}], "edges": []}
    (session / "state.json").write_text(json.dumps({"spec": spec, "stubtest_mode": "strict", "catalog_dir": str(catalog),
                                                    "catalog_sources": sources or {}}))
    return session, nd


def catalog_with_peek(tmp_path, imported=True):
    root = tmp_path / "catalog"
    (root / "functions" / "peek" / "v1").mkdir(parents=True)
    (root / "functions" / "peek" / "v1" / "main.py").write_text(PEEK)
    if imported:
        (root / "imports").mkdir()
        (root / "imports" / "20261224T000000Z-abcd.json").write_text(json.dumps(
            {"functions": [{"from": {"name": "peek", "version": 1}, "to": {"name": "peek", "version": 1}, "created": True}]}))
    return root


SRC = {"peek": {"name": "peek", "version": 1, "code_hash": "x", "spec_hash": "y"}}


LIMITED, FULL = "('yes', None)", "('yes', 'no')"


@pytest.mark.parametrize("case,want,imported", [
    ("imported", LIMITED, "peek@v1"),
    ("adapted from an imported version", LIMITED, "adapted from peek@v1"),
    ("saved here", FULL, None),
    ("adapted from a version saved here", FULL, None),
    ("not from the catalog", FULL, None)])
def test_a_sessions_stub_test_limits_secrets_for_imported_code_only(tmp_path, monkeypatch, case, want, imported):
    catalog = catalog_with_peek(tmp_path, imported="imported" in case)
    code = PEEK + "\n# adapted\n" if case.startswith("adapted") else PEEK
    session, nd = peek_session(tmp_path, catalog, None if case == "not from the catalog" else SRC, code)
    monkeypatch.setenv("MY_DECLARED", "yes")
    monkeypatch.setenv("NOT_DECLARED", "no")
    r = stubtest.run_stubtest(session, "peek", "strict")
    assert r["ok"], r["tail"]
    assert (nd / "test_output" / "out.txt").read_text() == want
    if imported:
        assert r["imported"] == imported and "only the secrets the step declares" in r["environment"]
        assert f'"imported": "{imported}"' in (nd / "stubtest.log").read_text()
    else:
        assert "imported" not in r and "environment" not in r


@pytest.mark.parametrize("damage", ["not json", "not a record", "unreadable"])
def test_unreadable_import_records_give_the_limited_environment_and_say_so(tmp_path, monkeypatch, damage):
    catalog = catalog_with_peek(tmp_path, imported=False)
    (catalog / "imports").mkdir()
    bad = catalog / "imports" / "20261224T000000Z-ffff.json"
    bad.write_text({"not json": "{half", "not a record": "[1, 2]", "unreadable": "{}"}[damage])
    if damage == "unreadable":
        bad.chmod(0)
    session, nd = peek_session(tmp_path, catalog, SRC)
    monkeypatch.setenv("MY_DECLARED", "yes")
    monkeypatch.setenv("NOT_DECLARED", "no")
    try:
        r = stubtest.run_stubtest(session, "peek", "strict")
    finally:
        bad.chmod(0o644)
    assert r["ok"] and (nd / "test_output" / "out.txt").read_text() == LIMITED
    log = (nd / "stubtest.log").read_text()
    assert "the import records could not be read" in log and "so it is treated as imported" in log
    assert r["imported"] == "peek@v1 (the catalog's import records cannot be read)"


def test_a_failure_in_the_limited_environment_says_only_declared_secrets_were_visible(tmp_path, monkeypatch):
    catalog = catalog_with_peek(tmp_path)
    needs = PEEK.replace("os.environ.get('NOT_DECLARED')", "os.environ['NOT_DECLARED']")
    (catalog / "functions" / "peek" / "v1" / "main.py").write_text(needs)
    session, nd = peek_session(tmp_path, catalog, SRC, needs)
    monkeypatch.setenv("NOT_DECLARED", "no")
    r = stubtest.run_stubtest(session, "peek", "strict")
    assert not r["ok"] and "KeyError: 'NOT_DECLARED'" in r["tail"]
    assert "[stub] Only the secrets this step declares were visible (MY_DECLARED)" in r["tail"]
    assert "declare it in the step's secrets" in (nd / "stubtest.log").read_text()


def test_doctor_lists_rebuild_leftovers_by_their_lock(tmp_path, monkeypatch):
    import doctor
    monkeypatch.setattr(B.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    project = tmp_path / "project"
    ids.claim_workflows_root(project)
    assert doctor.rebuild_leftovers(project) == []
    base = B.temp_base()
    with B.claimed(base / "11-aa") as running:
        running.mkdir()
        (base / "12-bb").mkdir()           # its lock file is there and free: a killed rebuild
        (base / "12-bb.lock").write_text("")
        (base / "13-cc").mkdir()           # no lock file
        (project / "workflows" / f".{WID}.tmp-rebuild-14-dd").mkdir()
        (project / "workflows" / f".{WID}.tmp-rebuild-14-dd.lock").write_text("")
        (base / "not-ours").mkdir()
        got = {p.name: st for p, st in doctor.rebuild_leftovers(project)}
        assert got == {"11-aa": "running", "12-bb": "free", "13-cc": "unknown", f".{WID}.tmp-rebuild-14-dd": "free"}
        r = doctor.Report()
        doctor.check_rebuild_leftovers(r, project)
        text = "\n".join(x["message"] for x in r.rows)
        assert {x["status"] for x in r.rows} == {"ok"}
        assert "11-aa: a rebuild's test session; its rebuild is still running (its lock is held). Leave it" in text
        assert "12-bb: a rebuild's test session left by a rebuild that stopped (its lock is free). It can go" in text
        assert "13-cc: a rebuild's test session with no lock file, so doctor can't tell whether it is still in use" in text
        assert f".{WID}.tmp-rebuild-14-dd: an unfinished rebuilt version left by a rebuild that stopped" in text
        # read only: nothing deleted, no lock file made, and the running rebuild's lock still held
        assert running.is_dir() and (base / "12-bb").is_dir() and not (base / "13-cc.lock").exists()
        with pytest.raises(OSError):
            import fcntl
            with open(running.with_name("11-aa.lock")) as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # what doctor calls free, the next rebuild deletes; the others stay
        gone = {Path(x).name for x in B.clean_leftovers(project)}
        assert gone == {"12-bb", f".{WID}.tmp-rebuild-14-dd"} and running.is_dir() and (base / "13-cc").is_dir()


def test_doctor_and_rebuild_agree_on_the_leftover_names():
    import doctor
    assert doctor.REBUILD_TEMP == B.TEMP_BASE
    assert doctor.REBUILD_SESSION_RX.pattern == B.SESSION_RX.pattern
    assert doctor.REBUILD_VERSION_RX.pattern == B.VERSION_RX.pattern
