"""Gate 4 takes the workflow's number under the catalog's lock and reserves it there (step 13, commit 7)."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import catalog_save as V
import catalog_store as CS
import emit
import ids
import scratch
import spec as S
from conftest import call, ok, redraft
from test_catalog_workflow import WEATHER, WEATHER_OTHER, published_session, tree

PLUGIN = Path(__file__).resolve().parents[1]
FIX = PLUGIN / "tests" / "fixtures" / "e2-stages"
E2 = PLUGIN / "tests" / "fixtures" / "catalog-e2-mapreduce"
NOT_APPROVED = "Gate 4 was not approved and nothing was published"


def state(run) -> dict:
    return json.loads((run / "state.json").read_text())


def write_state(run, s):
    (run / "state.json").write_text(json.dumps(s))


@pytest.fixture
def at_gate4(make_run, capsys, monkeypatch, tmp_path):
    """A session at Gate 4 with its draft (Gates 1-3 with the scripts alone), in project `project`,
    as a new version of its workflow name (so the name check never asks)."""
    monkeypatch.setattr(emit, "faasr_py_validate", lambda wf, timeout=300: None)

    def make(project="project", lineage=True):
        run = make_run(project=tmp_path / project)
        (run / "work" / "sk.json").write_text((FIX / "skeleton.json").read_text())
        ok(S, ["skeleton", "--session", str(run), "--json", str(run / "work" / "sk.json")], capsys)
        ok(S, ["approve", "--session", str(run), "--gate", "1"], capsys)
        ok(S, ["apply-candidates", "--session", str(run), "--json", str(FIX / "candidates.json")], capsys)
        ok(S, ["merge-resolved", "--session", str(run), "--json", str(FIX / "resolved.json")], capsys)
        ok(S, ["approve", "--session", str(run), "--gate", "2"], capsys)
        s = state(run)
        code = {n["name"]: n["code"] for n in json.loads((FIX / "spec-with-code.json").read_text())["nodes"]}
        for n in s["spec"]["nodes"]:
            n["code"] = code[n["name"]]
        s["mga"] = {n["name"]: {"status": "passed", "attempts": 1} for n in s["spec"]["nodes"]}
        s["stage"] = "gate3"
        write_state(run, s)
        ok(S, ["approve", "--session", str(run), "--gate", "3"], capsys)
        emit.main(["bundle", "--session", str(run)])
        capsys.readouterr()
        if lineage:
            s = state(run)
            name = ids.slug(s["spec"]["name"])
            s.update(workflow_name=name, workflow_lineage={"new_version_of": name})
            write_state(run, s)
        return run
    return make


NAME = "mapreduce-word-count"


def approve(run, capsys, code=0, *extra) -> dict:
    got, out = call(S, ["approve", "--session", str(run), "--gate", "4", *extra], capsys)
    assert got == code, out
    return out


def revise(run, description):
    """Back at Gate 4 with a changed spec and a new draft (as a rewind to emit and emit again leave it)."""
    s = state(run)
    if description != s["spec"]["description"]:  # a change in the code: another version
        s["spec"]["description"] = description
        s["spec"]["nodes"][0]["code"] += f"\n# {description}\n"
    s["validation"]["spec_hash"] = S.spec_hash(s["spec"])
    s["stage"] = "gate4"
    write_state(run, redraft(run, s))


def reservations(tmp_path, name=NAME) -> dict:
    return CS.Store(tmp_path / "catalog").workflow_reservations(name)


# ── numbering ────────────────────────────────────────────────────────────────

def test_approving_reserves_the_number_in_the_catalog(at_gate4, capsys, tmp_path):
    run = at_gate4()
    out = approve(run, capsys)
    assert out["workflow_id"] == f"{NAME}-v1" and out["reserved"] == f"{NAME}-v1 is reserved in the catalog {tmp_path / 'catalog'}"
    assert out["provisional_workflow_id"] == f"{NAME}-v1" and "id_note" not in out
    held = reservations(tmp_path)
    assert list(held) == [1] and held[1]["project"] == str((tmp_path / "project").resolve())
    assert held[1]["session"] == run.name and held[1]["workflow_id"] == f"{NAME}-v1"
    folder = tmp_path / "catalog" / "workflows" / NAME
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")) == \
        ["reserved", "reserved/v1", "reserved/v1/reservation.json"]


def test_a_revision_in_the_same_project_gets_the_next_number(at_gate4, capsys, tmp_path):
    run = at_gate4()
    assert approve(run, capsys)["workflow_id"] == f"{NAME}-v1"
    revise(run, "count words, again")
    assert approve(run, capsys)["workflow_id"] == f"{NAME}-v2"
    revise(run, "count words, a third time")
    assert approve(run, capsys)["workflow_id"] == f"{NAME}-v3"
    assert sorted(reservations(tmp_path)) == [1, 2, 3]
    assert sorted(ids.versions(NAME, project=tmp_path / "project")) == [1, 2, 3]


def test_two_projects_with_one_name_never_get_the_same_number(at_gate4, capsys, tmp_path):
    a, b = at_gate4("a"), at_gate4("b")
    assert approve(a, capsys)["workflow_id"] == f"{NAME}-v1"
    assert approve(b, capsys)["workflow_id"] == f"{NAME}-v2"  # the same name in another project: after A's
    revise(a, "A, revised")
    assert approve(a, capsys)["workflow_id"] == f"{NAME}-v3"
    held = reservations(tmp_path)
    assert {n: Path(h["project"]).name for n, h in held.items()} == {1: "a", 2: "b", 3: "a"}


def test_a_taken_name_is_still_asked_about(at_gate4, capsys, tmp_path):
    approve(at_gate4("a"), capsys)
    b = at_gate4("b", lineage=False)
    assert "is already used" in approve(b, capsys, code=2)["error"]
    assert list(reservations(tmp_path)) == [1]


def test_the_older_layout_does_not_count_for_numbers(at_gate4, capsys, tmp_path):
    """D1, for numbers too: a folder with only old files (whose entries and reservations.json held numbers)."""
    shutil.copytree(E2, tmp_path / "catalog")
    (tmp_path / "catalog" / "reservations.json").write_text(json.dumps({NAME: {"old-id": 1}}))
    before = tree(tmp_path / "catalog")
    run = at_gate4()
    assert approve(run, capsys)["workflow_id"] == f"{NAME}-v1"
    after = tree(tmp_path / "catalog")
    assert {k: v for k, v in after.items() if k in before} == before  # the old files are untouched
    assert sorted(set(after) - set(before)) == [CS.MARKER, f"workflows/{NAME}/reserved/v1/reservation.json"]


def test_the_two_weather_projects_of_today_number_their_revisions_after_each_other(make_run, capsys, tmp_path):
    """Both published corvallis-winter-weather-v1 before reservations existed: that clash stays (Gate 5
    refuses the second, commit 6), but every number from now on is taken once."""
    a = published_session(make_run, tmp_path, WEATHER)
    b = published_session(make_run, tmp_path, WEATHER_OTHER, project="demo")
    for run, label in ((a, "A"), (b, "B")):
        s = state(run)
        s.update(workflow_name="corvallis-winter-weather", workflow_lineage={"new_version_of": "corvallis-winter-weather"})
        write_state(run, s)
        revise(run, f"winter weather, revised in {label}")
    assert approve(a, capsys)["workflow_id"] == "corvallis-winter-weather-v2"
    assert approve(b, capsys)["workflow_id"] == "corvallis-winter-weather-v3"
    assert {n: Path(h["project"]).name for n, h in reservations(tmp_path, "corvallis-winter-weather").items()} == \
        {2: "project", 3: "demo"}


SCRIPT = """
import os, sys, time
sys.path.insert(0, {scripts!r})
import spec
go = {go!r}
while not os.path.exists(go):
    time.sleep(0.005)
sys.exit(spec.main(["approve", "--session", sys.argv[1], "--gate", "4"]))
"""


def test_six_sessions_approving_at_once_get_six_numbers(at_gate4, capsys, tmp_path):
    runs = [at_gate4(f"p{i}") for i in range(6)]
    script, go = tmp_path / "approve.py", tmp_path / "go"
    script.write_text(SCRIPT.format(scripts=str(PLUGIN / "scripts"), go=str(go)))
    procs = [subprocess.Popen([sys.executable, str(script), str(r)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for r in runs]
    time.sleep(0.5)
    go.write_text("")
    outs = [json.loads(p.communicate(timeout=120)[0]) for p in procs]
    assert all(o["ok"] for o in outs), outs
    assert sorted(o["workflow_id"] for o in outs) == [f"{NAME}-v{n}" for n in range(1, 7)]
    held = reservations(tmp_path)
    for run, o in zip(runs, outs):
        n = o["workflow_version"]
        assert held[n]["session"] == run.name and held[n]["project"] == str(Path(state(run)["project_dir"]).resolve())
        assert (Path(state(run)["project_dir"]) / "workflows" / o["workflow_id"]).is_dir()


# ── the preview is provisional ───────────────────────────────────────────────

def test_gate4_shows_a_provisional_id_and_approval_says_when_it_changed(at_gate4, capsys, tmp_path):
    run = at_gate4()
    shown = ok(S, ["show", "--session", str(run), "--gate", "4"], capsys)["markdown"]
    assert f"- workflow ID: `{NAME}-v1` (provisional: approving takes the next free number in the catalog and " \
           "reserves it; if another project or session takes this one first, the ID is the next one)" in shown
    CS.Store(tmp_path / "catalog").reserve_workflow(NAME, tmp_path / "other", "other-session", lambda n: set())
    out = approve(run, capsys)
    assert out["workflow_id"] == f"{NAME}-v2" and out["provisional_workflow_id"] == f"{NAME}-v1"
    assert out["id_note"] == (f"the workflow ID is {NAME}-v2, not {NAME}-v1 as Gate 4 showed: that number was taken "
                              "first (by another project or session, or a version in this project)")
    assert "gate4_shown_id" not in state(run)
    assert f"- workflow ID: `{NAME}-v2`" in ok(S, ["show", "--session", str(run), "--gate", "4"], capsys)["markdown"]


# ── refused approvals change nothing ─────────────────────────────────────────

def everything(tmp_path) -> dict:
    """The project (sessions' state included) and the catalog, byte for byte."""
    out = {}
    for root in (tmp_path / "project", tmp_path / "catalog"):
        if root.exists():
            out.update({str(p): p.read_bytes() for p in sorted(root.rglob("*"))
                        if p.is_file() and p.name not in (CS.LOCK, "state.lock")})
    return out


def test_a_busy_catalog_refuses_the_approval_and_changes_nothing(at_gate4, capsys, tmp_path, monkeypatch):
    run = at_gate4()
    CS.Store(tmp_path / "catalog").init()
    before = everything(tmp_path)
    monkeypatch.setenv(CS.LOCK_TIMEOUT_ENV, "0")
    with open(tmp_path / "catalog" / CS.LOCK, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        err = approve(run, capsys, 2)["error"]
    assert err.startswith("the catalog is busy: waited 0 s for its lock") and err.endswith(NOT_APPROVED)
    assert everything(tmp_path) == before


def test_an_unwritable_catalog_refuses_the_approval_and_changes_nothing(at_gate4, capsys, tmp_path):
    run = at_gate4()
    (tmp_path / "catalog").mkdir()
    before = everything(tmp_path)
    (tmp_path / "catalog").chmod(0o555)
    try:
        err = approve(run, capsys, 2)["error"]
    finally:
        (tmp_path / "catalog").chmod(0o755)
    assert err.startswith(f"the catalog {tmp_path / 'catalog'} cannot be written (") and err.endswith(NOT_APPROVED)
    assert everything(tmp_path) == before


def test_a_newer_catalog_format_refuses_the_approval_and_changes_nothing(at_gate4, capsys, tmp_path):
    run = at_gate4()
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / CS.MARKER).write_text('{"format": 3}')
    before = everything(tmp_path)
    err = approve(run, capsys, 2)["error"]
    assert "is a catalog of format 3; this version of CURATE reads format 2" in err and err.endswith(NOT_APPROVED)
    assert everything(tmp_path) == before


def test_a_session_without_a_catalog_folder_refuses_the_approval_and_changes_nothing(at_gate4, capsys, tmp_path):
    run = at_gate4()
    s = state(run)
    del s["catalog_dir"]
    write_state(run, s)
    before = everything(tmp_path)
    err = approve(run, capsys, 2)["error"]
    assert err == ("this session has no catalog folder (catalog_dir); Gate 4 needs the catalog to reserve the workflow's "
                   f"number. {NOT_APPROVED}")
    assert everything(tmp_path) == before


def test_a_failed_publish_releases_the_reservation(at_gate4, capsys, tmp_path, monkeypatch):
    run = at_gate4()

    def fails(*a, **k):
        raise ids.IdError("the draft changed since Gate 4 approved it; nothing was published")
    monkeypatch.setattr(ids, "publish", fails)
    assert "the draft changed" in approve(run, capsys, 2)["error"]
    assert reservations(tmp_path) == {}


# ── killed between the steps ─────────────────────────────────────────────────

KILL = """
import os, sys
sys.path.insert(0, {scripts!r})
import ids, spec
point = sys.argv[2]
if point == "after the reservation, before publishing":
    ids.publish = lambda *a, **k: os._exit(9)
elif point == "after publishing, before the session records it":
    publish = ids.publish
    def published(*a, **k):
        publish(*a, **k)
        os._exit(9)
    ids.publish = published
sys.exit(spec.main(["approve", "--session", sys.argv[1], "--gate", "4"]))
"""


def kill(run, tmp_path, point):
    script = tmp_path / "kill.py"
    script.write_text(KILL.format(scripts=str(PLUGIN / "scripts")))
    got = subprocess.run([sys.executable, str(script), str(run), point], capture_output=True, text=True)
    assert got.returncode == 9, got.stdout + got.stderr


def test_killed_after_reserving_the_retry_uses_the_same_reservation(at_gate4, capsys, tmp_path):
    run = at_gate4()
    kill(run, tmp_path, "after the reservation, before publishing")
    assert list(reservations(tmp_path)) == [1] and "workflow_id" not in state(run)
    assert not (tmp_path / "project" / "workflows" / f"{NAME}-v1").exists()
    shown = ok(S, ["show", "--session", str(run), "--gate", "4"], capsys)["markdown"]
    assert f"- workflow ID: `{NAME}-v1` (provisional" in shown  # its own number, not the next one
    out = approve(run, capsys)
    assert out["workflow_id"] == f"{NAME}-v1" and list(reservations(tmp_path)) == [1] and "id_note" not in out


def test_killed_after_publishing_the_retry_finds_its_version(at_gate4, capsys, tmp_path):
    run = at_gate4()
    kill(run, tmp_path, "after publishing, before the session records it")
    assert (tmp_path / "project" / "workflows" / f"{NAME}-v1").is_dir() and "workflow_id" not in state(run)
    assert f"identical to {NAME}-v1" in approve(run, capsys, 2)["error"]  # Gate 4 asks: keep both, or drop the new one
    out = approve(run, capsys, 0, "--on-duplicate", "drop")
    assert out["workflow_id"] == f"{NAME}-v1" and out["version_reused"] and list(reservations(tmp_path)) == [1]


def test_a_new_name_after_a_kill_releases_the_unpublished_reservation(at_gate4, capsys, tmp_path):
    run = at_gate4()
    kill(run, tmp_path, "after the reservation, before publishing")
    s = state(run)
    s.update(workflow_name="word-count-renamed", workflow_lineage=None)
    write_state(run, s)
    assert approve(run, capsys)["workflow_id"] == "word-count-renamed-v1"
    assert reservations(tmp_path) == {} and list(reservations(tmp_path, "word-count-renamed")) == [1]


def test_a_published_reservation_stays_when_the_name_changes(at_gate4, capsys, tmp_path):
    run = at_gate4()
    approve(run, capsys)
    s = state(run)
    s.update(workflow_name="word-count-renamed", workflow_lineage=None)
    write_state(run, s)
    revise(run, "renamed")
    assert approve(run, capsys)["workflow_id"] == "word-count-renamed-v1"
    assert list(reservations(tmp_path)) == [1]  # mapreduce-word-count-v1 exists in the project: still in use


def test_approving_an_unchanged_draft_again_reserves_nothing_new(at_gate4, capsys, tmp_path):
    run = at_gate4()
    approve(run, capsys)
    revise(run, state(run)["spec"]["description"])  # rewound, emitted again, the same
    out = approve(run, capsys, 0, "--on-duplicate", "drop")
    assert out["workflow_id"] == f"{NAME}-v1" and out["version_reused"] and "reserved" not in out
    assert list(reservations(tmp_path)) == [1]


# ── what reads the catalog ───────────────────────────────────────────────────

def test_a_reservation_is_not_a_version_a_workflow_or_a_write_by_a_function(at_gate4, capsys, tmp_path):
    run = at_gate4()
    store = CS.Store(tmp_path / "catalog")
    store.init()
    before = scratch.manifest(run, "map", state(run))
    approve(run, capsys)
    assert store.workflow_versions(NAME) == [] and store.workflow_names() == [] and store.read_all() == ([], [])
    assert store.taken_numbers(NAME) == {1: None}
    assert scratch.manifest(run, "map", state(run))["catalog"] == before["catalog"]


# ── Gate 5: the version takes its reserved place ─────────────────────────────

def saved_at_gate5(run, capsys, code=0) -> dict:
    s = state(run)
    s.update(stage="finalize", validation={**s["validation"], "ok": True})
    write_state(run, s)
    p = ok(V, ["plan", "--session", str(run)], capsys)
    got = V.main(["save", "--session", str(run), "--plan", p["plan"], "--workflow"])
    out = json.loads(capsys.readouterr().out)
    assert got == code, out
    return out


def test_saving_the_version_replaces_its_reservation(at_gate4, capsys, tmp_path):
    run = at_gate4()
    approve(run, capsys)
    out = saved_at_gate5(run, capsys)
    assert out["workflow"]["saved"] is True
    folder = tmp_path / "catalog" / "workflows" / NAME
    assert sorted(p.name for p in folder.iterdir()) == ["v1", "workflow.json"]  # reserved/ is empty and gone
    assert reservations(tmp_path) == {}


def test_a_number_another_project_holds_is_not_saved(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WEATHER)  # published before reservations existed
    CS.Store(tmp_path / "catalog").reserve_workflow("corvallis-winter-weather", tmp_path / "demo", "x", lambda n: set())
    line = ok(V, ["plan", "--session", str(run)], capsys)["workflow_line"]
    assert line.startswith("Workflow: `corvallis-winter-weather-v1` → **cannot be saved:** corvallis-winter-weather-v1 is reserved "
                           f"in the catalog by {(tmp_path / 'demo').resolve()} (session x, ")


KILL_GATE5 = """
import os, sys
sys.path.insert(0, {scripts!r})
import catalog_save, catalog_store, shutil
rmtree = shutil.rmtree
def removed(path, *a, **k):
    if catalog_store.RESERVED in str(path):
        os._exit(9)
    return rmtree(path, *a, **k)
catalog_store.shutil.rmtree = removed
sys.exit(catalog_save.main(["save", "--session", sys.argv[1], "--plan", sys.argv[2], "--workflow"]))
"""


def test_killed_between_the_version_and_removing_its_reservation(at_gate4, capsys, tmp_path):
    run = at_gate4()
    approve(run, capsys)
    s = state(run)
    s.update(stage="finalize", validation={**s["validation"], "ok": True})
    write_state(run, s)
    p = ok(V, ["plan", "--session", str(run)], capsys)["plan"]
    script = tmp_path / "kill5.py"
    script.write_text(KILL_GATE5.format(scripts=str(PLUGIN / "scripts")))
    got = subprocess.run([sys.executable, str(script), str(run), p], capture_output=True, text=True)
    assert got.returncode == 9, got.stdout + got.stderr
    folder = tmp_path / "catalog" / "workflows" / NAME
    assert (folder / "v1").is_dir() and list(reservations(tmp_path)) == [1]  # both: the version wins
    assert CS.Store(tmp_path / "catalog").workflow_versions(NAME) == [1]
    out = saved_at_gate5(run, capsys)
    assert out["workflow"]["already_there"] is True and reservations(tmp_path) == {}
