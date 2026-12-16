"""scripts/catalog_store.py: the catalog's folders, versions, lock and atomic writes (step 13)."""
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "scripts"))
import catalog  # noqa: E402
import catalog_store as CS  # noqa: E402
import function_hash as H  # noqa: E402
import scratch  # noqa: E402
from curate_models import FunctionSpec, IOSpec  # noqa: E402

CODE = "def main(inputs, outputs, params):\n    print('é')\n"
FN = FunctionSpec(name="compare", description="Compare one variable.", rank=3, code=CODE,
                  inputs=[IOSpec(name="daily_{rank}.csv", type="csv", description="One station.", read="all")],
                  outputs=[IOSpec(name="summary_{rank}.csv", type="csv")],
                  dependencies=["pandas", "NumPy"], secrets=["TOKEN", "API_KEY"])


def fn(**update) -> FunctionSpec:
    return FN.model_copy(update=update)


@pytest.fixture
def store(tmp_path):
    return CS.Store(tmp_path / "cat")


def tree(root: Path) -> dict[str, str]:
    """Every file and folder under root, with each file's hash."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            for p in sorted(root.rglob("*"))}


# ── saving and reading ───────────────────────────────────────────────────────

def test_round_trip(store):
    assert store.save_function(FN, workflow="winter-v2", keywords=["compare", "weather"]) == \
        {"name": "compare", "version": 1, "created": True}
    d = store.root / "functions" / "compare"
    assert sorted(p.name for p in d.iterdir()) == ["function.json", "v1"]
    assert sorted(p.name for p in (d / "v1").iterdir()) == ["main.py", "meta.json", "spec.json"]
    got = store.get_function("compare")
    assert (got["name"], got["version"], got["code"]) == ("compare", 1, CODE)
    created = got["meta"].pop("created")
    assert created.endswith("+00:00")
    assert got["meta"] == {"packages": ["numpy", "pandas"], "workflow": "winter-v2",
                           "spec_hash": H.spec_hash(FN), "code_hash": H.code_hash(CODE)}
    assert got["spec"] == {
        "description": "Compare one variable.",
        "inputs": [{"slot": "input1", "gets": "list", "type": "csv", "kind": "file", "read": "all",
                    "description": "One station.", "example_file": "daily_{rank}.csv"}],
        "outputs": [{"slot": "output1", "gets": "one", "type": "csv", "kind": "file", "read": None,
                     "description": "", "example_file": "summary_{rank}.csv"}],
        "params": {"ranked": True, "example_rank": 3}, "secrets": ["API_KEY", "TOKEN"]}
    assert store.function_labels("compare") == {"name": "compare", "description": "Compare one variable.",
                                                "keywords": ["compare", "weather"], "latest": 1}
    assert store.function_names() == ["compare"] and store.latest_version("compare") == 1
    assert store.has_version("compare", 1) and not store.has_version("compare", 2)


def test_what_is_stored_is_enough_to_build_the_function_again(store):
    store.save_function(FN)
    got = store.get_function("compare")
    again = FunctionSpec(**CS.stored_function("compare", got["spec"], got["meta"]), code=got["code"])
    assert again == fn(dependencies=["numpy", "pandas"], secrets=["API_KEY", "TOKEN"])
    assert store.save_function(again)["created"] is False


@pytest.mark.parametrize("code", [CODE.replace("\n", "\r\n"), CODE.rstrip("\n"), CODE.replace(":\n", ":  \r\n"),
                                  "﻿" + CODE], ids=["crlf", "no-final-newline", "mixed", "bom"])
def test_the_code_is_kept_byte_for_byte(store, code):
    store.save_function(fn(code=code))
    assert (store.root / "functions/compare/v1/main.py").read_bytes() == code.encode("utf-8")
    assert store.get_function("compare")["code"] == code
    assert store.save_function(FN) == {"name": "compare", "version": 2, "created": True}  # other bytes: other code


def test_identical_code_and_interface_reuse_the_version(store):
    store.save_function(FN, keywords=["a"])
    before = tree(store.root)
    same = fn(description="Other words.", rank=12, dependencies=["numpy", "PANDAS"], source="adapt",
              inputs=[FN.inputs[0].model_copy(update={"name": "other_{rank}.csv"})])
    assert store.save_function(same, workflow="other-v1", keywords=["b"]) == \
        {"name": "compare", "version": 1, "created": False}
    assert tree(store.root) == before  # nothing at all is written, the description included


def test_changed_code_or_interface_makes_the_next_version(store):
    store.save_function(FN)
    v1 = tree(store.root / "functions/compare/v1")
    assert store.save_function(fn(code=CODE + "# v2\n"))["version"] == 2
    assert store.save_function(fn(dependencies=["pandas"]))["version"] == 3
    assert tree(store.root / "functions/compare/v1") == v1
    assert store.function_versions("compare") == [1, 2, 3] and store.function_labels("compare")["latest"] == 3
    assert store.get_function("compare", 2)["code"].endswith("# v2\n")


def test_an_older_identical_version_is_reused_and_latest_stays(store):
    store.save_function(FN)
    store.save_function(fn(code=CODE + "# v2\n"))
    assert store.save_function(FN) == {"name": "compare", "version": 1, "created": False}
    assert store.latest_version("compare") == store.function_labels("compare")["latest"] == 2


def test_ten_versions_are_ordered_by_number(store):
    for i in range(1, 11):
        assert store.save_function(fn(code=CODE + f"# {i}\n"))["version"] == i
    assert store.latest_version("compare") == 10


def test_a_new_version_brings_its_description_unless_it_was_edited_by_hand(store):
    path = store.root / "functions/compare/function.json"
    store.save_function(FN, keywords=["first"])
    store.save_function(fn(code=CODE + "# 2\n", description="Second."), keywords=["second"])
    labels = json.loads(path.read_text())
    assert (labels["description"], labels["keywords"], labels["latest"]) == ("Second.", ["first"], 2)
    path.write_text(json.dumps({**labels, "description": "Mine.", "note": "kept"}))
    store.save_function(fn(code=CODE + "# 3\n", description="Third."))
    labels = json.loads(path.read_text())
    assert (labels["description"], labels["note"], labels["latest"]) == ("Mine.", "kept", 3)
    assert store.get_function("compare", 3)["spec"]["description"] == "Third."


def test_refusals_write_nothing(store):
    for bad, why in ((fn(code=None), "has no code"), (fn(code=" \n"), "has no code")):
        with pytest.raises(CS.StoreError, match=why):
            store.save_function(bad)
    with pytest.raises(ValueError, match="only plain pip package names"):
        store.save_function(fn(dependencies=["numpy==1.26"]))
    assert not store.root.exists()
    store.save_function(FN)
    (store.root / "functions/compare/function.json").write_text("{broken")
    with pytest.raises(CS.StoreError, match="function.json cannot be read"):
        store.save_function(fn(code=CODE + "# 2\n"))
    assert store.function_versions("compare") == [1]


def test_reading_creates_nothing_and_names_what_is_missing(store):
    assert store.function_names() == [] and store.latest_version("compare") is None
    with pytest.raises(CS.StoreError, match="no function compare$"):
        store.get_function("compare")
    assert not store.root.exists()
    store.save_function(FN)
    with pytest.raises(CS.StoreError, match="no function compare@v7"):
        store.get_function("compare", 7)


# ── damaged versions ─────────────────────────────────────────────────────────

def edit(store, version: int, file: str, change) -> None:
    """Change a file of compare@v<version> by hand: JSON through `change(data)`, else its text."""
    f = store.root / "functions/compare" / f"v{version}" / file
    f.chmod(0o644)
    if file.endswith(".json"):
        data = json.loads(f.read_text())
        change(data)
        f.write_text(json.dumps(data))
    else:
        f.write_text(change(f.read_text()))


DAMAGE = {
    "code": ("main.py", lambda t: t + "# edited\n", r"its code differs\)"),
    "type": ("spec.json", lambda d: d["inputs"][0].update(type="json"), r"its spec differs\)"),
    "read": ("spec.json", lambda d: d["inputs"][0].update(read="own"), r"its spec differs\)"),
    "gets": ("spec.json", lambda d: d["inputs"][0].update(gets="one"), r"its spec differs\)"),
    "ranked": ("spec.json", lambda d: d["params"].update(ranked=False), r"its spec differs\)"),
    "secrets": ("spec.json", lambda d: d["secrets"].append("OTHER"), r"its spec differs\)"),
    "slot-removed": ("spec.json", lambda d: d["outputs"].clear(), r"its spec differs\)"),
    "field-removed": ("spec.json", lambda d: d.pop("params"), r"its spec differs\)"),
    "packages": ("meta.json", lambda d: d["packages"].append("scipy"), r"its spec differs\)"),
    "pinned": ("meta.json", lambda d: d.update(packages=["numpy==1.26"]), r"its spec differs\)"),
    "no-hash": ("meta.json", lambda d: d.pop("code_hash"), "the code_hash in .* is not one"),
    "newer-hash": ("meta.json", lambda d: d.update(spec_hash="v9:sha256:" + "0" * 64), "the spec_hash in .* is not one"),
}


@pytest.mark.parametrize("file, change, why", DAMAGE.values(), ids=DAMAGE)
def test_a_damaged_version_is_refused_and_harms_nothing_else(store, file, change, why):
    store.save_function(FN)
    store.save_function(fn(code=CODE + "# 2\n"))
    store.save_function(fn(name="other"))
    edit(store, 1, file, change)
    with pytest.raises(CS.DamagedVersion, match=f"function compare@v1 .*{why}"):
        store.get_function("compare", 1)
    # listing and the other versions and functions
    assert store.function_names() == ["compare", "other"] and store.get_function("compare")["version"] == 2
    got, warnings = store.read_all()
    assert [(f["name"], f["version"]) for f in got] == [("compare", 2), ("other", 1)]
    assert len(warnings) == 1 and warnings[0].startswith("skipped: function compare@v1 ")
    # new code is still the next version
    assert store.save_function(fn(code=CODE + "# 3\n")) == {"name": "compare", "version": 3, "created": True}


@pytest.mark.parametrize("case", ["code", "type", "packages"])
def test_reusing_a_damaged_version_is_refused(store, case):
    file, change, why = DAMAGE[case]
    store.save_function(FN)
    edit(store, 1, file, change)
    before = tree(store.root)
    with pytest.raises(CS.DamagedVersion, match=f"compare@v1 .*{why}"):
        store.save_function(FN)
    assert tree(store.root) == before


def test_code_and_spec_both_changed_says_so(store):
    store.save_function(FN)
    for case in ("code", "type"):
        edit(store, 1, *DAMAGE[case][:2])
    with pytest.raises(CS.DamagedVersion, match="its code and spec differ"):
        store.get_function("compare")


def test_labels_and_example_names_may_be_edited(store):
    store.save_function(FN)
    edit(store, 1, "spec.json", lambda d: d.update(description="Better words."))
    edit(store, 1, "spec.json", lambda d: d["inputs"][0].update(example_file="x_{rank}.csv", description="Other."))
    edit(store, 1, "spec.json", lambda d: d["params"].update(example_rank=12))
    assert store.get_function("compare")["spec"]["description"] == "Better words."


@pytest.mark.parametrize("file", ["main.py", "spec.json", "meta.json"])
@pytest.mark.parametrize("how", ["missing", "broken"])
def test_the_latest_version_unreadable(store, file, how):
    """Not replaced by an older one silently; the next version is still saved, and is then the latest."""
    store.save_function(FN)
    store.save_function(fn(code=CODE + "# 2\n"))
    f = store.root / "functions/compare/v2" / file
    f.unlink()
    if how == "broken":
        f.write_text("{")
    with pytest.raises(CS.DamagedVersion, match="function compare@v2 "):
        store.get_function("compare")
    assert [f["version"] for f in store.read_all()[0]] == [1]
    assert store.save_function(fn(code=CODE + "# 3\n", description="Third."))["version"] == 3
    assert store.get_function("compare")["version"] == store.function_labels("compare")["latest"] == 3


def test_read_all_warns_about_names_that_differ_only_by_case(store, monkeypatch):
    store.save_function(FN)
    real = CS.Store.function_dir

    def clash(self, name):  # two such folders can only exist on a disk that tells them apart
        if name == "compare":
            raise CS.StoreError("Compare and 'compare' differ only by upper and lower case")
        return real(self, name)
    store.save_function(fn(name="other"))
    monkeypatch.setattr(CS.Store, "function_dir", clash)
    got, warnings = store.read_all()
    assert [f["name"] for f in got] == ["other"] and "differ only by" in warnings[0]


def test_versions_saved_with_format_1_are_still_read_after_a_new_format(store, monkeypatch):
    store.save_function(FN)
    monkeypatch.setattr(H, "SPEC_FORMAT", 2)
    monkeypatch.setattr(H, "CODE_FORMAT", 2)
    assert store.get_function("compare")["meta"]["spec_hash"].startswith("v1:")
    edit(store, 1, *DAMAGE["type"][:2])
    with pytest.raises(CS.DamagedVersion, match="its spec differs"):
        store.get_function("compare")


# ── names ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["Compare", "comp-are", "a b", "", "../x", ".tmp", "é", "compare\n", None])
def test_names_are_lower_case_letters_digits_and_underscores(store, name):
    with pytest.raises(CS.StoreError, match="must be lower-case"):
        store.save_function({**FN.model_dump(), "name": name})
    assert not store.root.exists()


def test_a_folder_that_differs_only_by_case_is_refused(store):
    """Made by hand, or on another disk: on a disk that ignores case it would be the same folder."""
    (store.root / "functions" / "Compare" / "v1").mkdir(parents=True)
    for use in (lambda: store.save_function(FN), lambda: store.get_function("compare")):
        with pytest.raises(CS.StoreError, match="differ only by upper and lower case"):
            use()
    assert store.function_names() == []
    assert sorted(p.name for p in (store.root / "functions").iterdir()) == ["Compare"]


# ── never overwritten ────────────────────────────────────────────────────────

def test_publish_never_overwrites_a_version(store):
    dest = store.workflow_dir("winter-weather") / "v1"
    with store.lock():
        store.publish(dest, {"workflow.yml": b"one\n", "sub/a.txt": b"a"})
        with pytest.raises(CS.VersionExists, match="never overwritten"):
            store.publish(dest, {"workflow.yml": b"two\n"})
    assert (dest / "workflow.yml").read_bytes() == b"one\n" and (dest / "sub/a.txt").read_bytes() == b"a"
    assert store.versions_in(store.workflow_dir("winter-weather")) == [1]
    with pytest.raises(CS.StoreError, match="needs its lock"):
        store.publish(dest.with_name("v2"), {"workflow.yml": b"x"})
    with pytest.raises(CS.StoreError, match="workflow name"):
        store.workflow_dir("Winter_Weather")


def test_a_version_that_appears_during_the_write_is_not_overwritten(store, monkeypatch):
    """Something that ignores the lock: the rename itself still refuses."""
    real = os.rename

    def late(src, dst):
        Path(dst).mkdir(parents=True)
        (Path(dst) / "theirs").write_text("x")
        real(src, dst)
    monkeypatch.setattr(CS.os, "rename", late)
    with pytest.raises(CS.VersionExists):
        store.save_function(FN)
    assert [p.name for p in (store.root / "functions/compare/v1").iterdir()] == ["theirs"]


# ── interrupted writes: a process killed at each step ────────────────────────

def killed(store, where: str, **update) -> None:
    """Save in another process that dies (no cleanup) at os.<where>."""
    code = ("import os, sys\nsys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
            "import catalog_store as CS\nfrom test_catalog_store import fn\n"
            f"CS.os.{where} = lambda *a: os._exit(9)\n"
            f"CS.Store(sys.argv[3]).save_function(fn(**{update!r}))\n")
    p = subprocess.run([sys.executable, "-c", code, str(PLUGIN / "scripts"), str(PLUGIN / "tests"), str(store.root)],
                       capture_output=True, text=True)
    assert p.returncode == 9, p.stderr


def test_killed_before_the_first_version_is_in_place(store):
    store.init()
    killed(store, "rename")
    assert list((store.root / CS.TMP).iterdir())  # what it left
    assert store.function_names() == [] and store.function_versions("compare") == []
    assert store.save_function(FN) == {"name": "compare", "version": 1, "created": True}
    assert not (store.root / CS.TMP).exists()


def test_killed_before_the_next_version_is_in_place(store):
    store.save_function(FN)
    before = store.get_function("compare")
    killed(store, "rename", code=CODE + "# 2\n")
    assert store.function_versions("compare") == [1] and store.get_function("compare") == before
    assert store.save_function(fn(code=CODE + "# 3\n"))["version"] == 2
    assert store.get_function("compare")["code"].endswith("# 3\n")


def test_killed_between_the_version_and_its_labels(store):
    """The version is there and complete; the next save, also an identical one, puts function.json right."""
    store.init()
    path = store.root / "functions/compare/function.json"
    killed(store, "replace")
    assert store.latest_version("compare") == 1 and not path.exists()
    assert store.function_labels("compare")["description"] == FN.description
    assert store.save_function(FN, keywords=["k"])["created"] is False
    assert json.loads(path.read_text())["keywords"] == ["k"]
    killed(store, "replace", code=CODE + "# 2\n", description="Second.")
    assert json.loads(path.read_text())["latest"] == 1 and store.function_labels("compare")["latest"] == 2
    store.save_function(FN)
    labels = json.loads(path.read_text())
    assert (labels["latest"], labels["description"]) == (2, "Second.")


def test_an_error_during_a_write_leaves_no_temp_and_frees_the_lock(store, monkeypatch):
    def full(*a):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(CS.os, "rename", full)
        with pytest.raises(OSError, match="No space"):
            store.save_function(FN)
    assert not (store.root / CS.TMP).exists()
    assert store.save_function(FN)["version"] == 1


# ── two writers ──────────────────────────────────────────────────────────────

def together(store, tmp_path, n: int, same: bool) -> list[dict]:
    """n processes that start saving at the same moment."""
    code = ("import json, sys, time\nfrom pathlib import Path\nsys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
            "import catalog_store as CS\nfrom test_catalog_store import CODE, fn\n"
            "go, i = Path(sys.argv[4]), sys.argv[5]\n"
            f"f = fn(code=CODE + ('' if {same} else f'# {{i}}\\n'))\n"
            "(go / f'ready-{i}').touch()\n"
            "while not (go / 'go').exists():\n    time.sleep(0.001)\n"
            "print(json.dumps(CS.Store(sys.argv[3]).save_function(f, workflow=i)))\n")
    go = tmp_path / "go"
    go.mkdir()
    ps = [subprocess.Popen([sys.executable, "-c", code, str(PLUGIN / "scripts"), str(PLUGIN / "tests"), str(store.root),
                            str(go), str(i)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
          for i in range(n)]
    deadline = time.time() + 60
    while len(list(go.glob("ready-*"))) < n and time.time() < deadline:
        time.sleep(0.01)
    (go / "go").touch()
    out = []
    for p in ps:
        o, e = p.communicate(timeout=60)
        assert p.returncode == 0, e
        out.append(json.loads(o))
    return out


def test_writers_saving_the_same_new_function_make_one_version(store, tmp_path):
    got = together(store, tmp_path, 6, same=True)
    assert sorted(g["created"] for g in got) == [False] * 5 + [True] and {g["version"] for g in got} == {1}
    assert store.function_versions("compare") == [1] and store.get_function("compare")["code"] == CODE
    assert not (store.root / CS.TMP).exists()


def test_writers_saving_different_code_each_get_their_own_version(store, tmp_path):
    got = together(store, tmp_path, 6, same=False)
    assert sorted(g["version"] for g in got) == [1, 2, 3, 4, 5, 6] and all(g["created"] for g in got)
    codes = {store.get_function("compare", v)["code"] for v in range(1, 7)}
    assert codes == {CODE + f"# {i}\n" for i in range(6)} and store.function_labels("compare")["latest"] == 6


@pytest.fixture
def holder(store):
    """Another process that holds the catalog's lock, with a write in progress, until it reads a line."""
    store.save_function(FN)
    code = ("import sys\nsys.path.insert(0, sys.argv[1])\nimport catalog_store as CS\n"
            "s = CS.Store(sys.argv[2])\nwith s.lock():\n    s._tmp().write_text('x')\n"
            "    print('held', flush=True)\n    sys.stdin.readline()\n")
    p = subprocess.Popen([sys.executable, "-c", code, str(PLUGIN / "scripts"), str(store.root)],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline() == "held\n"
    yield p
    p.kill()
    p.wait()


@pytest.mark.parametrize("timeout", [0, 0.2])
def test_a_save_gives_up_when_the_lock_stays_held(store, holder, timeout):
    before, start = tree(store.root), time.monotonic()
    with pytest.raises(CS.CatalogBusy) as e:
        CS.Store(store.root, lock_timeout=timeout).save_function(fn(code=CODE + "# 2\n"))
    assert timeout <= time.monotonic() - start < timeout + 5
    path = (store.root / CS.LOCK).resolve()
    assert str(e.value) == (
        f"the catalog is busy: waited {timeout} s for its lock, {path}, which another process holds. Nothing was saved. "
        f"To see which process: lsof {path}  Try again when it is done, or set CURATE_LOCK_TIMEOUT to wait longer (seconds)")
    assert tree(store.root) == before  # no version, no temp of ours, and the holder's temp untouched
    holder.communicate("\n", timeout=30)
    assert not (store.root / CS.TMP).exists() and store.function_versions("compare") == [1]


@pytest.mark.skipif(not shutil.which("lsof"), reason="no lsof here")
def test_the_command_in_the_message_names_the_holder(store, holder):
    with pytest.raises(CS.CatalogBusy) as e:
        CS.Store(store.root, lock_timeout=0).save_function(FN)
    command = str(e.value).split("which process: ")[1].split("  Try again")[0]
    out = subprocess.run(command, shell=True, capture_output=True, text=True).stdout
    assert [line.split()[1] for line in out.splitlines()[1:]] == [str(holder.pid)]


@pytest.mark.parametrize("how", ["finishes", "is killed"])
def test_a_waiting_save_goes_on_when_the_lock_is_released_in_time(store, holder, how):
    with pytest.raises(CS.CatalogBusy):  # it is held now
        CS.Store(store.root, lock_timeout=0).save_function(FN)

    def release():
        if how == "is killed":
            return holder.kill()
        holder.stdin.write("\n")
        holder.stdin.flush()
    threading.Timer(0.1, release).start()
    assert CS.Store(store.root, lock_timeout=2).save_function(fn(code=CODE + "# 2\n")) == \
        {"name": "compare", "version": 2, "created": True}
    assert not (store.root / CS.TMP).exists()


def test_the_wait_is_30_s_or_the_environments(store, holder, monkeypatch):
    monkeypatch.delenv("CURATE_LOCK_TIMEOUT", raising=False)
    assert store._timeout() == 30
    monkeypatch.setenv("CURATE_LOCK_TIMEOUT", "0.1")
    with pytest.raises(CS.CatalogBusy, match=r"waited 0\.1 s"):
        store.save_function(FN)
    assert CS.Store(store.root, lock_timeout=5)._timeout() == 5  # the caller's goes first


@pytest.mark.parametrize("value", ["soon", "-1", "inf", "nan"])
def test_a_wait_that_is_not_a_number_of_seconds_is_refused(store, monkeypatch, value):
    monkeypatch.setenv("CURATE_LOCK_TIMEOUT", value)
    with pytest.raises(CS.StoreError, match="CURATE_LOCK_TIMEOUT.* must be a number of seconds"):
        store.save_function(FN)
    assert not store.root.exists()


def test_reading_never_takes_the_lock(store, holder, monkeypatch):
    def flock(*a):
        raise AssertionError("a read took the lock")
    monkeypatch.setattr(CS.fcntl, "flock", flock)
    monkeypatch.setattr(CS.Store, "lock", flock)
    store.check_format()
    assert store.function_names() == ["compare"] and store.function_versions("compare") == [1]
    assert store.latest_version("compare") == 1 and store.has_version("compare", 1)
    assert store.function_labels("compare")["latest"] == 1 and store.get_function("compare")["code"] == CODE
    assert len(store.read_all()[0]) == 1 and CS.old_entries(store.root)["total"] == 0


def test_a_folder_that_cannot_be_locked_says_so(store, monkeypatch):
    def no_locks(*a):
        raise OSError(errno.ENOLCK, "No locks available")
    monkeypatch.setattr(CS.fcntl, "flock", no_locks)
    with pytest.raises(CS.StoreError, match="cannot be locked .*No locks available.*nothing was saved"):
        store.save_function(FN)
    assert store.function_names() == []


# ── the marker, and the older layout in the same folder ──────────────────────

def test_the_marker(store):
    store.init()
    assert json.loads((store.root / CS.MARKER).read_text())["format"] == 2
    assert sorted(p.name for p in store.root.iterdir()) == [CS.MARKER, CS.LOCK, "functions", "workflows"]
    (store.root / CS.MARKER).write_text('{"format": 3}')
    for use in (store.function_names, lambda: store.save_function(FN), lambda: store.get_function("compare")):
        with pytest.raises(CS.StoreError, match="catalog of format 3"):
            use()
    assert list((store.root / "functions").iterdir()) == []


def test_beside_the_older_layout(tmp_path):
    root = tmp_path / "cat"
    shutil.copytree(PLUGIN / "tests/fixtures/catalog-e2-mapreduce", root)
    (root / "versions" / "old-v1").mkdir(parents=True)
    (root / "versions" / "old-v1" / "workflow.yml").write_text("x")
    (root / "reservations.json").write_text("{}")
    (root / ".backup-20261123T004029Z" / "functions").mkdir(parents=True)
    (root / ".backup-20261123T004029Z" / "functions" / "a.json").write_text("{}")
    old = tree(root)
    want = {"functions": 5, "workflows": 1, "versions": 1, "reservations": 1, "total": 8}
    store = CS.Store(root)
    assert CS.old_entries(root) == want and store.function_names() == []
    cat = catalog.Catalog(root)
    for e in cat.functions.values():
        assert store.save_function(e.function_spec)["created"]
    assert store.function_names() == ["generate_text", "map", "reduce", "shuffle", "split"]
    new = tree(root)
    assert {k: new.get(k) for k in old} == old and CS.old_entries(root) == want
    again = catalog.Catalog(root)  # and the older code still reads only its own files
    assert (again.functions, again.workflows) == (cat.functions, cat.workflows)
    assert CS.old_entries(tmp_path / "none")["total"] == 0


# ── the MGA's write check, and deleting by hand ──────────────────────────────

def test_the_mga_write_check_reads_the_new_folders(store, tmp_path):
    """scratch.py hashes every file of the catalog before and after a function is generated."""
    store.save_function(FN)
    session = tmp_path / "s"
    (session / "functions" / "n").mkdir(parents=True)
    state = {"catalog_dir": str(store.root), "project_dir": str(tmp_path / "project")}
    before = scratch.manifest(session, "n", state)["catalog"]
    root = store.root.resolve()
    assert sorted(str(Path(p).relative_to(root)) for p in before) == [  # everything but the lock
        ".curate-catalog", "functions/compare/function.json", "functions/compare/v1/main.py",
        "functions/compare/v1/meta.json", "functions/compare/v1/spec.json"]
    store.get_function("compare"), store.function_names(), store.function_labels("compare")
    assert store.save_function(FN)["created"] is False  # takes the lock, writes nothing
    assert scratch.manifest(session, "n", state)["catalog"] == before
    store.save_function(fn(code=CODE + "# 2\n"))  # a real change is seen, as in the older layout
    assert scratch.manifest(session, "n", state)["catalog"] != before


def test_a_function_can_be_deleted_by_hand_without_chmod(store):
    store.save_function(FN)
    d = store.root / "functions" / "compare"
    assert not (d / "v1" / "main.py").stat().st_mode & 0o222
    p = subprocess.run(["rm", "-rf", str(d)], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert (p.returncode, p.stderr) == (0, "") and not d.exists()
    assert store.function_names() == [] and store.save_function(FN)["version"] == 1
