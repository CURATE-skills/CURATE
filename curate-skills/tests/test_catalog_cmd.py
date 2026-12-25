"""The catalog commands on the new catalog, doctor, and the old-format message (step 13, commit 9a)."""
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import catalog_cmd as K
import catalog_store as CS
import doctor
from test_catalog_reuse import E2
from test_catalog_workflow import WEATHER, WORDCOUNT, published_session, save

PLUGIN = Path(__file__).resolve().parents[1]
OLD_ONLY = ("has only entries of the older catalog layout (5 functions and 1 workflow). This version of CURATE does "
            "not read them: reuse finds nothing here, and they are not listed. They are left as they are.")


def run(argv, capsys, code=0, stdin: str | None = None, monkeypatch=None) -> dict:
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode("utf-8")), encoding="utf-8"))
    got = K.main(argv)
    out = json.loads(capsys.readouterr().out)
    assert got == code, out
    return out


def text(out) -> str:
    return "\n".join(out.get("lines") or [])


def checksums(root: Path) -> dict:
    """Every file and folder, with its bytes and mode: what a read command must leave as it is."""
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = (p.stat().st_mode, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
    return out


@pytest.fixture
def saved(make_run, capsys, tmp_path) -> CS.Store:
    """The catalog with word count v1 and weather v1 saved, as Gate 5 saves them."""
    for which, project in ((WORDCOUNT, "wordcount"), (WEATHER, "weather")):
        save(published_session(make_run, tmp_path, which, project=project), capsys)
    store = CS.Store(tmp_path / "catalog")
    assert store.function_names() and store.workflow_names() == ["corvallis-winter-weather", "mapreduce-wordcount"]
    return store


def at(store) -> list[str]:
    return ["--catalog-dir", str(store.root)]


def writable(path: Path):
    for p in [path, *path.rglob("*")] if path.is_dir() else [path]:
        p.chmod(0o755 if p.is_dir() else 0o644)


# ── the old-format message ───────────────────────────────────────────────────

def test_a_folder_with_only_old_files(tmp_path, capsys):
    shutil.copytree(E2, tmp_path / "old")
    before = checksums(tmp_path / "old")
    for argv in (["where"], ["list"], ["show", "map"], ["search", "--query", "count words"], ["doctor"]):
        out = run([*argv, "--catalog-dir", str(tmp_path / "old")], capsys, code=1 if argv[0] == "show" else 0)
        lines = text(out)
        assert lines.count("older catalog layout") == 1 and f"{tmp_path / 'old'} {OLD_ONLY}" in lines, argv
    assert run(["list", "--catalog-dir", str(tmp_path / "old")], capsys)["functions"] == []
    assert checksums(tmp_path / "old") == before  # nothing written: not the marker, the lock, or a note it was shown


def test_old_and_new_files_together(saved, capsys):
    shutil.copy(next(E2.glob("functions/*.json")), saved.root / "functions")
    out = run(["list", *at(saved)], capsys)
    assert f"{saved.root} also has 1 function of the older layout; they are not read." in out["lines"]
    assert "older layout" not in " ".join(out["lines"][2:]) and len(out["functions"]) == len(saved.function_names())


def test_only_new_files_and_an_empty_folder(saved, capsys, tmp_path):
    assert "older layout" not in text(run(["list", *at(saved)], capsys))
    (tmp_path / "empty").mkdir()
    out = run(["list", "--catalog-dir", str(tmp_path / "empty")], capsys)
    assert out["lines"][-1] == "No functions or workflows yet." and not list((tmp_path / "empty").iterdir())


def test_a_missing_folder_is_not_created(tmp_path, capsys):
    for argv in (["where"], ["list"], ["search", "--query", "x"], ["doctor"]):
        out = run([*argv, "--catalog-dir", str(tmp_path / "none")], capsys)
        assert "does not exist yet; the first save creates it" in text(out), argv
    assert not (tmp_path / "none").exists()


def test_a_newer_format_is_refused_and_nothing_is_changed(saved, capsys):
    marker = saved.root / CS.MARKER
    marker.write_text(json.dumps({"format": 3}))
    before = checksums(saved.root)
    for argv in (["where"], ["list"], ["show", "map"], ["search", "--query", "x"], ["init"]):
        out = run([*argv, *at(saved)], capsys, code=2)
        assert "is a catalog of format 3; this version of CURATE reads format 2. Update curate-skills; nothing was " \
               "read or changed" in out["error"], argv
    out = run(["doctor", *at(saved)], capsys, code=1)
    assert [(c["check"], c["status"]) for c in out["checks"]] == [("format", "fail")]
    assert checksums(saved.root) == before


# ── list, show, search ───────────────────────────────────────────────────────

def test_list_counts_workflow_names_with_their_versions(saved, capsys):
    out = run(["list", *at(saved)], capsys)
    fs = {f["name"]: f for f in out["functions"]}
    assert fs["split"]["used_by"] == {"mapreduce-wordcount": [1]}
    assert "- `split` v1 · used by 1 workflow (1 version) · " in text(out)
    # a second workflow version that uses split, and a function no workflow uses
    files = saved.get_workflow("mapreduce-wordcount", 1)["files"]
    approved = json.loads(files["approved.json"])
    approved["workflow_id"] = "mapreduce-wordcount-v2"
    with saved.lock():
        saved.publish(saved.workflow_dir("mapreduce-wordcount") / "v2", {**files, "approved.json": json.dumps(approved).encode()})
    out = run(["list", *at(saved)], capsys)
    assert "- `split` v1 · used by 1 workflow (2 versions) · " in text(out)
    assert "- `mapreduce-wordcount` v2 (2 versions) · " in text(out)
    assert {w["name"]: w["latest"] for w in out["workflows"]} == {"corvallis-winter-weather": 1, "mapreduce-wordcount": 2}
    assert run(["list", "--functions", *at(saved)], capsys)["workflows"] == []
    assert run(["list", "--workflows", *at(saved)], capsys)["functions"] == []


def test_show_a_function_its_latest_and_a_version(saved, capsys):
    spec = saved.get_function("split", 1)["spec"]
    saved.save_function({**spec, "name": "split", "code": saved.get_function("split", 1)["code"] + "\n# v2\n"},
                        workflow="mapreduce-wordcount-v1", derived_from="split@v1", change_note="add a comment")
    out = run(["show", "split", *at(saved)], capsys)
    lines = text(out)
    assert "### Function `split@v2` (versions 1, 2; latest 2)" in lines
    assert "- derived from: split@v1" in lines and "- what changed: add a comment" in lines
    assert "- used by 1 workflow (1 version); none of them uses this version" in lines
    assert "- inputs: `input1` one txt" in lines and "- packages: none" in lines and "- code hash v1:sha256:" in lines
    lines = text(run(["show", "split@v1", *at(saved)], capsys))
    assert "### Function `split@v1`" in lines and "this version by mapreduce-wordcount v1" in lines
    assert "derived from" not in lines
    out = run(["show", "split@v9", *at(saved)], capsys, code=1)
    assert "### Function `split` v9" in out["lines"] and "- **cannot be shown:** " in text(out)


def test_show_a_workflow_by_name_or_id(saved, capsys):
    for name in ("mapreduce-wordcount", "mapreduce-wordcount-v1"):
        lines = text(run(["show", name, *at(saved)], capsys))
        assert "### Workflow `mapreduce-wordcount-v1` (versions 1; latest 1)" in lines
        assert "  - `split` → `split@v1`" in lines and "  - `map` → `map@v1`" in lines
        assert "- files: approved.json, inputs.yml, uses.json, workflow.yml" in lines


def test_show_a_name_that_is_a_function_and_a_workflow_shows_both(saved, capsys):
    saved.save_workflow("split", 1, saved.get_workflow("mapreduce-wordcount", 1)["files"])
    out = run(["show", "split", *at(saved)], capsys)
    assert [s["kind"] for s in out["shown"]] == ["function", "workflow"]
    assert "`split` is both a function and a workflow here: both are shown (add --function or --workflow for one)." \
           in out["lines"]
    assert [s["kind"] for s in run(["show", "split", "--workflow", *at(saved)], capsys)["shown"]] == ["workflow"]
    assert [s["kind"] for s in run(["show", "split", "--function", *at(saved)], capsys)["shown"]] == ["function"]


def test_show_unknown_and_damaged(saved, capsys):
    out = run(["show", "nothing_here", *at(saved)], capsys, code=1)
    assert out["error"].startswith("no function or workflow 'nothing_here'") and out["lines"][-1] == \
        f"No function or workflow 'nothing_here' in {saved.root}."
    main = saved.function_dir("map") / "v1" / "main.py"
    main.chmod(0o644)
    main.write_text(main.read_text() + "\n# changed\n")
    out = run(["show", "map", *at(saved)], capsys, code=1)
    assert "- **cannot be shown:** function map@v1 was changed after it was saved (its code differs)" in text(out)
    lines = text(run(["show", "mapreduce-wordcount", *at(saved)], capsys))
    assert "  - `map` → `map@v1` — **broken:** step map:" in lines


def test_search_wide_and_keywords_from_a_query_a_file_or_stdin(saved, capsys, tmp_path, monkeypatch):
    wide = run(["search", "--query", "count words", *at(saved)], capsys)
    assert wide["mode"] == "wide" and wide["hits"] and wide["hits"][0]["name"] in ("map", "reduce")
    assert "Search (wide): count words" in wide["lines"]
    kw = run(["search", "--query", "count words", "--keywords", *at(saved)], capsys)
    assert kw["mode"] == "keywords" and kw["hits"] == catalog_search_hits(saved, "count words", "keywords")
    (tmp_path / "q.txt").write_text("count words")
    assert run(["search", "--file", str(tmp_path / "q.txt"), *at(saved)], capsys)["hits"] == wide["hits"]
    assert run(["search", *at(saved)], capsys, stdin="count words", monkeypatch=monkeypatch)["hits"] == wide["hits"]
    import catalog_search
    assert wide["hits"] == catalog_search.search(saved, "count words", k=5, mode="wide")  # the engine reuse uses
    assert run(["search", "--query", "quantum chromodynamics", *at(saved)], capsys)["lines"][-1] == "- nothing found"


def catalog_search_hits(store, query, mode):
    import catalog_search
    return catalog_search.search(store, query, k=5, mode=mode)


# ── label ────────────────────────────────────────────────────────────────────

def test_label_a_function_from_a_file_no_new_version_and_kept_by_later_saves(saved, capsys, tmp_path):
    before = saved.function_versions("split")
    f = tmp_path / "label.txt"
    f.write_text('description: Split text into "N" `batches` $(whoami) — même\nkeywords: split, batches, chunks\n',
                 encoding="utf-8")
    out = run(["label", "split", "--file", str(f), *at(saved)], capsys)
    assert out["changed"] and out["labels"]["description"] == 'Split text into "N" `batches` $(whoami) — même'
    assert out["labels"]["keywords"] == ["split", "batches", "chunks"] and saved.function_versions("split") == before
    assert "Kept by later saves; no new version." in out["lines"]
    assert not run(["label", "split", "--file", str(f), *at(saved)], capsys)["changed"]  # the same again: no change
    # a later save of a new version keeps the user's text
    got = saved.get_function("split", 1)
    saved.save_function({**got["spec"], "name": "split", "code": got["code"] + "\n# v2\n",
                         "description": "Something CURATE wrote."}, workflow="x-v1", relabel=True)
    assert saved.function_labels("split")["description"] == 'Split text into "N" `batches` $(whoami) — même'


def test_label_reads_stdin_and_never_a_shell_argument(saved, capsys, monkeypatch):
    out = run(["label", "mapreduce-wordcount", *at(saved)], capsys, stdin="description: Word count, in five steps.",
              monkeypatch=monkeypatch)
    assert out["kind"] == "workflow" and saved.workflow_labels("mapreduce-wordcount")["description"] == \
        "Word count, in five steps."
    with pytest.raises(SystemExit):  # there is no flag for the text itself
        K.main(["label", "split", "--description", "x", *at(saved)])
    capsys.readouterr()


@pytest.mark.parametrize("given,error", [
    ("", "the text is empty"),
    ("the new text", "not a label: 'the new text'"),
    ("description:", "nothing after the colon"),
    ("description: a\ndescription: b", "description is given twice"),
    ("keywords: the, of, 12", "no keyword is left"),
    ("description: " + "x" * 2001, "at most 2000"),
])
def test_label_text_that_is_not_a_label(saved, capsys, monkeypatch, given, error):
    before = checksums(saved.root)
    out = run(["label", "split", *at(saved)], capsys, code=2, stdin=given, monkeypatch=monkeypatch)
    assert error in out["error"] and checksums(saved.root) == before


def test_label_a_name_that_is_both_refuses_and_asks_which(saved, capsys, monkeypatch):
    saved.save_workflow("split", 1, saved.get_workflow("mapreduce-wordcount", 1)["files"])
    before = checksums(saved.root)
    out = run(["label", "split", *at(saved)], capsys, code=2, stdin="description: x", monkeypatch=monkeypatch)
    assert out["error"] == "`split` is both a function and a workflow in this catalog: add --function or --workflow"
    assert checksums(saved.root) == before
    run(["label", "split", "--workflow", *at(saved)], capsys, stdin="description: The workflow.", monkeypatch=monkeypatch)
    assert saved.workflow_labels("split")["description"] == "The workflow."
    assert saved.function_labels("split")["description"] != "The workflow."


def test_label_other_refusals(saved, capsys, monkeypatch):
    def refused(argv, stdin, error):
        assert error in run([*argv, *at(saved)], capsys, code=2, stdin=stdin, monkeypatch=monkeypatch)["error"]
    refused(["label", "mapreduce-wordcount"], "keywords: a, b", "a workflow has no keywords")
    refused(["label", "nothing_here"], "description: x", "no function or workflow 'nothing_here'")
    got = saved.get_function("split", 1)
    saved.save_function({**got["spec"], "name": "split", "code": got["code"] + "\n# v2\n"}, workflow="x-v1")
    refused(["label", "split@v1"], "description: x", "labels belong to the function, not to one version: give `split`")


# ── doctor ───────────────────────────────────────────────────────────────────

def checks(store, capsys, code=0) -> list[tuple[str, str, str]]:
    out = run(["doctor", *at(store)], capsys, code=code)
    return [(c["check"], c["status"], c["text"]) for c in out["checks"]]


def test_doctor_on_a_sound_catalog(saved, capsys):
    got = checks(saved, capsys)
    assert got[0][:2] == ("folder", "ok") and got[0][2].endswith("(from --catalog-dir), format 2, writable")
    assert got[-1] == ("summary", "ok", f"{len(saved.function_names())} functions and 2 workflows; nothing damaged or broken")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_doctor_not_writable(saved, capsys, tmp_path):
    saved.root.chmod(0o555)
    try:
        folder = checks(saved, capsys, code=1)[0]
    finally:
        saved.root.chmod(0o755)
    assert folder[:2] == ("folder", "fail") and "**not writable**: Gate 4 cannot approve a new version (it reserves the " \
        "number in the catalog) and Gate 5 cannot save" in folder[2]
    r = doctor.Report()
    saved.root.chmod(0o555)
    try:
        doctor.check_catalog(r, str(saved.root), {}, None)
    finally:
        saved.root.chmod(0o755)
    assert r.rows[0]["status"] == "fail" and "Gate 4 cannot approve a new version" in r.rows[0]["message"]


def test_doctor_damaged_versions_and_broken_links_are_warnings(saved, capsys):
    main = saved.function_dir("map") / "v1" / "main.py"
    main.chmod(0o644)
    main.write_text(main.read_text() + "\n# changed\n")
    shutil.rmtree(saved.function_dir("reduce"), onerror=lambda f, p, e: (writable(Path(p).parent), f(p)))
    writable(saved.root / "functions")
    got = checks(saved, capsys)  # exit 0: nothing fails
    assert ("damaged", "warn") in {g[:2] for g in got} and any("Reuse and rebuild leave it out" in g[2] for g in got)
    links = [g[2] for g in got if g[0] == "links"]
    assert any("workflows/mapreduce-wordcount/v1: step map:" in t for t in links)
    assert any("step reduce: function reduce@v1 is no longer in the catalog. It cannot be rebuilt" in t for t in links)
    assert all(g[1] != "fail" for g in got)


def test_doctor_unknown_step_kind(saved, capsys):
    uses = saved.workflow_dir("mapreduce-wordcount") / "v1" / "uses.json"
    uses.chmod(0o644)
    data = json.loads(uses.read_text())
    data["steps"][0]["kind"] = "container"
    uses.write_text(json.dumps(data))
    got = [g for g in checks(saved, capsys) if g[0] == "links"]
    assert got == [("links", "warn", "workflows/mapreduce-wordcount/v1: step generate_text is of a kind this version of "
                                     "CURATE does not know ('container')")]


def _reserve(store, name, n, **r):
    folder = store.workflow_dir(name) / CS.RESERVED / f"v{n}"
    folder.mkdir(parents=True)
    (folder / "reservation.json").write_text(json.dumps(r))


def test_doctor_reservations_are_reported_never_called_safe(saved, capsys, tmp_path):
    project = tmp_path / "wordcount"
    _reserve(saved, "mapreduce-wordcount", 3, project=str(project), session="20261201-000000-aaaa",
             reserved_at="2026-12-01T00:00:00+00:00")
    _reserve(saved, "mapreduce-wordcount", 4, project=str(tmp_path / "gone"), session="s", reserved_at="2026-12-01T00:00:00+00:00")
    _reserve(saved, "mapreduce-wordcount", 1, project=str(project), session="s", reserved_at="2026-12-01T00:00:00+00:00")
    (saved.workflow_dir("brand-new") / CS.RESERVED / "v1").mkdir(parents=True)  # unreadable, and no version at all
    got = [g for g in checks(saved, capsys) if g[0] == "reservations"]
    text_ = "\n".join(g[2] for g in got)
    assert ("reservations", "warn") in {g[:2] for g in got}
    assert f"mapreduce-wordcount v3 is reserved for {project}, session 20261201-000000-aaaa, " in text_
    assert "days ago; nothing is published under it. (that session folder is no longer there.) It may still be used: " \
           "doctor does not decide. A number is not reused; gaps are fine" in text_
    assert "(that project folder is no longer there.)" in text_
    assert "mapreduce-wordcount v1 is published; its reservation was left by a save that stopped" in text_
    assert "workflows/brand-new/reserved/v1 cannot be read" in text_
    assert "safe" not in text_.lower() and "delete" not in text_.lower()


def hold_lock(root: Path):
    """Another process holding the catalog's lock, as a save does."""
    proc = subprocess.Popen([sys.executable, "-c", "import fcntl,sys;f=open(sys.argv[1],'a');"
                             "fcntl.flock(f,fcntl.LOCK_EX);print('ready',flush=True);sys.stdin.read()",
                             str(root / CS.LOCK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    return proc


def test_doctor_lock_and_leftovers(saved, capsys):
    (saved.root / CS.TMP).mkdir()
    (saved.root / CS.TMP / "abc").write_text("x")
    got = {g[0]: g for g in checks(saved, capsys)}
    assert got[".tmp"][1] == "warn" and "has 1 leftover(s), the newest from 0 min ago, and no save is running" in got[".tmp"][2]
    assert "lock" not in got
    proc = hold_lock(saved.root)
    try:
        got = {g[0]: g for g in checks(saved, capsys)}
    finally:
        proc.communicate("")
    assert got["lock"] == ("lock", "ok", "a save is in progress (the catalog's lock is held)")
    assert got[".tmp"][1] == "ok" and "of the save in progress" in got[".tmp"][2]


def test_doctor_does_not_create_the_lock_file(saved, capsys):
    (saved.root / CS.LOCK).unlink()
    checks(saved, capsys)
    assert not (saved.root / CS.LOCK).exists() and K.lock_held(saved.root) is False


def test_a_save_that_starts_during_the_lock_test_still_succeeds(saved):
    fd = os.open(saved.root / CS.LOCK, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # doctor, in the middle of its test
    done = []
    worker = threading.Thread(target=lambda: done.append(CS.Store(saved.root, lock_timeout=5).relabel_workflow(
        "mapreduce-wordcount", "Saved while doctor looked.")))
    worker.start()
    time.sleep(0.2)
    os.close(fd)  # doctor lets go at once
    worker.join(10)
    assert done == [True] and saved.workflow_labels("mapreduce-wordcount")["description"] == "Saved while doctor looked."
    # many tests while saves run: every save succeeds
    stop = threading.Event()
    tester = threading.Thread(target=lambda: [K.lock_held(saved.root) for _ in iter(stop.is_set, True)])
    tester.start()
    try:
        for i in range(20):
            assert CS.Store(saved.root, lock_timeout=5).relabel_workflow("mapreduce-wordcount", f"text {i}")
    finally:
        stop.set()
        tester.join()


def test_doctor_older_layout_and_labels_are_information(saved, capsys):
    shutil.copy(next(E2.glob("functions/*.json")), saved.root / "functions")
    fj = saved.function_dir("split") / "function.json"
    data = json.loads(fj.read_text())
    data["latest"] = 7
    fj.write_text(json.dumps(data))
    got = {g[0]: g for g in checks(saved, capsys)}
    assert got["older layout"] == ("older layout", "ok", f"{saved.root} also has 1 function of the older layout; they are not read.")
    assert got["labels"] == ("labels", "ok", "function.json of split says latest 7; the folders say 1 (put right by the next save)")


def test_doctor_py_shows_the_catalog_rows(saved, monkeypatch):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv not on PATH")
    (saved.root / CS.TMP).mkdir()
    (saved.root / CS.TMP / "abc").write_text("x")
    r = doctor.Report()
    doctor.check_catalog_contents(r, uv, str(saved.root), {}, None)
    assert [(x["group"], x["check"], x["status"]) for x in r.rows] == [("catalog", ".tmp", "warn")]
    r = doctor.Report()
    doctor.check_catalog_contents(r, None, str(saved.root), {}, None)
    assert [(x["check"], x["status"]) for x in r.rows] == [("contents", "warn")]
    r = doctor.Report()
    doctor.check_catalog_contents(r, uv, str(saved.root / "none"), {}, None)
    assert r.rows == []


# ── read commands change nothing; a held lock does not stop them ─────────────

def test_read_commands_change_nothing_and_do_not_wait_for_the_lock(saved, capsys):
    (saved.root / CS.TMP).mkdir()
    proc = hold_lock(saved.root)
    try:
        before = checksums(saved.root)
        for argv in (["where"], ["list"], ["show", "split"], ["show", "mapreduce-wordcount-v1"],
                     ["search", "--query", "count words"], ["search", "--query", "plot", "--keywords"], ["doctor"]):
            started = time.monotonic()
            run([*argv, *at(saved)], capsys)
            assert time.monotonic() - started < 5, argv
        assert checksums(saved.root) == before
    finally:
        proc.communicate("")


def test_init_creates_an_empty_catalog(tmp_path, capsys):
    out = run(["init", "--catalog-dir", str(tmp_path / "new")], capsys)
    assert (tmp_path / "new" / CS.MARKER).is_file() and (tmp_path / "new" / "functions").is_dir()
    assert out["lines"][-1] == "Ready (functions/ and workflows/ are there)."


# ── the skill ────────────────────────────────────────────────────────────────

def test_the_older_catalog_code_is_gone():
    scripts = PLUGIN / "scripts"
    assert not (scripts / "catalog.py").exists() and not (scripts / "migrate_catalog.py").exists()
    assert not (PLUGIN / "migrations").exists()
    for p in scripts.glob("*.py"):
        assert not re.search(r"^\s*(import catalog\b(?!_)|from catalog import|import migrate_catalog)", p.read_text(), re.M), p


def test_curate_catalog_skill_commands_run_as_documented(saved, tmp_path):
    """Every `catalog_cmd.py …` row of the skill's table, with the settings flag appended exactly as the
    skill says (single quotes, unsubstituted as under --plugin-dir), parses and runs in sh."""
    text_ = (PLUGIN / "skills" / "curate-catalog" / "SKILL.md").read_text()
    assert "Bash(uv run --quiet ${CLAUDE_PLUGIN_ROOT}/scripts/catalog_cmd.py *)" in text_
    assert "disable-model-invocation: true" in text_ and "catalog.py" not in text_.replace("catalog_cmd.py", "")
    rows = re.findall(r"`(catalog_cmd\.py [^`]+)`", text_)
    assert {r.split()[1] for r in rows} == {"where", "list", "show", "search", "init", "label", "export", "import",
                                            "rebuild"}
    assert "Not here yet" not in text_
    assert "catalog-label.txt" not in text_ and "`.curate/" not in text_.split("## Which catalog")[0]
    work = tmp_path / "plain-folder"  # not a CURATE project
    work.mkdir()
    label = tmp_path / "curate-label-abc.txt"
    label.write_text("keywords: split, chunks\n")
    fill = {"<the label file>": str(label), "<query>": "count words", "<name>": "split", " [--functions \\| --workflows]": " --workflows",
            "<dir>": str(tmp_path / "exported"), "<that file>": str(tmp_path / "choices.txt"),
            "<workflow-id>": "mapreduce-wordcount-v1", "<project>": str(tmp_path / "rebuilt-into")}
    (tmp_path / "choices.txt").write_text("")
    suffix = " --config-catalog-dir '${user_config.catalog_dir}'"
    order = {"export": 0, "import": 1}
    for row in sorted(rows, key=lambda r: order.get(r.split()[1], -1)):
        cmd = row
        for k, v in fill.items():
            cmd = cmd.replace(k, v)
        line = f'"{sys.executable}" "{PLUGIN}/scripts/catalog_cmd.py" {cmd.split(" ", 1)[1]}{suffix}'
        proc = subprocess.run(["sh", "-c", line], capture_output=True, text=True, timeout=60, cwd=work,
                              env={**os.environ, "CURATE_CATALOG_DIR": str(saved.root)})
        assert proc.returncode == 0, (row, proc.stdout, proc.stderr)
        assert json.loads(proc.stdout)["ok"] is True, row
    assert saved.function_labels("split")["keywords"] == ["split", "chunks"]
    assert not (work / ".curate").exists() and sorted(p.name for p in work.iterdir()) == []  # nothing left there
    bad = subprocess.run(["sh", "-c", f'"{sys.executable}" "{PLUGIN}/scripts/catalog_cmd.py"{suffix} where'],
                         capture_output=True, text=True)
    assert bad.returncode == 2  # flags before the subcommand are rejected


def test_every_catalog_command_in_the_readme_is_in_the_skill():
    readme = (PLUGIN / "README.md").read_text()
    section = readme[readme.index("## Catalog"):readme.index("### Or just ask your catalog")]
    used = set(re.findall(r"`/curate-skills:curate-catalog (\w+)", section))
    skill = (PLUGIN / "skills" / "curate-catalog" / "SKILL.md").read_text()
    rows = {r.split()[1] for r in re.findall(r"`(catalog_cmd\.py [^`]+)`", skill)}
    assert used == {"where", "list", "show", "search", "label", "export", "import", "rebuild"}
    assert used <= rows
    assert "`/curate-skills:curate-doctor`" in section
    for line in ("This code runs as you", "No version, description or keywords you already have are changed",
                 "--workflows mapreduce-wordcount-v2", "/curate-skills:wda-finalize --session <session_id>"):
        assert line in section.replace("\n", " ") or line in section, line
