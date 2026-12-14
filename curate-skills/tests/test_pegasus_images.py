"""Step 10, stage 3: pegasus_backend.py image, with a fake docker (no Docker, network or host)."""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import cwl_pegasus as CP
from test_step_images import built_of, three

BACKENDS = Path(__file__).resolve().parents[1] / "curate_ir" / "backends"
sys.path.insert(0, str(BACKENDS))
import pegasus_backend as PB  # noqa: E402
import pegasus_images as PI  # noqa: E402

BASE = "python:3.13-slim"
PULL_ERROR = "Error response from daemon: manifest for nosuch/base:1 not found: manifest unknown"


class FakeDocker:
    """docker as the image command calls it. Records every call; behaviour set per test."""

    def __init__(self, present=(BASE,), pull_fails=False, build_out="", build_code=0, build_delay=0.0,
                 import_fail=(), python_ok=True, pip_ok=True, save="ok", raise_on=None, tags=(),
                 step_missing=None, step_error=None, load_fails=False):
        self.present, self.pull_fails = set(present), pull_fails
        self.build_out, self.build_code, self.build_delay = build_out, build_code, build_delay
        self.import_fail, self.python_ok, self.pip_ok = set(import_fail), python_ok, pip_ok
        self.save, self.raise_on = save, raise_on
        self.tags, self.step_missing, self.step_error = set(tags), dict(step_missing or {}), step_error
        self.load_fails = load_fails
        self.calls, self.lock = [], threading.Lock()

    def count(self, verb):
        return sum(1 for c in self.calls if c[1] == verb)

    def __call__(self, argv, timeout):
        assert argv[0] == "docker" and timeout > 0
        with self.lock:
            self.calls.append(argv)
        verb = argv[1]
        if self.raise_on == verb:
            raise subprocess.TimeoutExpired(argv, timeout)
        if verb == "image" and "--format" in argv:
            return 0, '["python@sha256:' + "d" * 64 + '"]\n', ""
        if verb == "image":
            known = self.present | self.tags
            return (0, "[{}]", "") if argv[-1] in known else (1, "", "Error: No such image")
        if verb == "load":
            if self.load_fails:
                return 1, "", "Error: archive/tar: invalid tar header"
            tar = Path(argv[-1])
            self.tags.add(f"curate-env:{tar.stem}")
            return 0, f"Loaded image: curate-env:{tar.stem}\n", ""
        if verb == "pull":
            if self.pull_fails:
                return 1, "", PULL_ERROR
            self.present.add(argv[-1])
            return 0, "pulled", ""
        if verb == "build":
            assert "--pull" not in argv
            time.sleep(self.build_delay)
            if self.build_code == 0:
                self.tags.add(argv[3])
            return self.build_code, "Step 1/2 : FROM x\n" + self.build_out, ""
        if verb == "run" and "-v" in argv:  # a step's code imported in its image
            assert argv[argv.index("-v") + 1].endswith("/functions:/curate/functions:ro") and "--network" in argv
            assert argv[argv.index("--entrypoint") + 2] in self.tags, "the tag must exist before it runs"
            step = Path(argv[-1]).stem
            if step in self.step_missing:
                return 3, f"CURATE_MISSING {self.step_missing[step]}\n", ""
            if self.step_error == step:
                return 1, "", "Traceback (most recent call last):\n  ...\nSyntaxError: invalid syntax"
            return 0, "CURATE_IMPORTED\n", ""
        if verb == "run":
            if not self.python_ok:
                return 127, "", 'exec: "python3": executable file not found in $PATH'
            pkgs = json.loads(argv[-2])
            res = {"python": "3.13.1", "pip": self.pip_ok, "pip_error": "" if self.pip_ok else "No module named pip",
                   "freeze": "".join(f"{p}==1.0\n" for p in pkgs),
                   "imports": {p: ({"ok": False, "module": p.replace("-", "_"),
                                    "error": f"{p.replace('-', '_')}: ImportError: libGL.so.1: cannot open"}
                                   if p in self.import_fail else {"ok": True, "module": p}) for p in pkgs}}
            return 0, "some output\nCURATE_CHECK " + json.dumps(res) + "\n", ""
        if verb == "save":
            out = Path(argv[argv.index("-o") + 1])
            if self.save == "ok":
                out.write_text("TAR")
                return 0, "", ""
            out.write_text("PARTIAL")  # the daemon died halfway
            if self.save == "crash":
                raise KeyboardInterrupt
            return 1, "", "Error response from daemon: write: no space left on device"
        raise AssertionError(f"unexpected docker call {argv}")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def folder(tmp_path):
    """A bundle with two images: s0 and s1 share [pandas, requests]; s2 has none."""
    out = CP.write_folder(tmp_path / "bundle", built_of(tmp_path, three()))
    return out


def wf_of(folder):
    return PB.load(folder / "workflow.yml")


def run(monkeypatch, folder, fake, **kw):
    monkeypatch.setattr(PI, "RUN", fake)
    return PI.build_all(wf_of(folder), where="maxwell", **kw)


def hashes(folder):
    st = wf_of(folder)["_meta"]["images"]["steps"]
    return st["s0"], st["s2"]


# ── a, d, f: reuse and build ──

def test_a_tar_that_exists_is_reused_without_calling_docker(monkeypatch, home, folder):
    root = home / "curate-images"
    root.mkdir()
    for h in hashes(folder):
        (root / f"{h}.tar").write_text("old")
    fake = FakeDocker(tags={f"curate-env:{h}" for h in hashes(folder)})
    r = run(monkeypatch, folder, fake)
    assert r["ok"], r
    assert {c[1] for c in fake.calls} == {"image", "run"}  # no pull, build or save: only the step checks
    assert {h: i["source"] for h, i in r["images"].items()} == {h: "reused" for h in hashes(folder)}
    pkgs, none = hashes(folder)
    assert r["steps"] == {"s0": {"image_hash": pkgs, "image_source": "reused", "base_image": BASE},
                          "s1": {"image_hash": pkgs, "image_source": "reused", "base_image": BASE},
                          "s2": {"image_hash": none, "image_source": "reused", "base_image": BASE}}


def test_a_missing_image_is_built_checked_and_saved(monkeypatch, home, folder):
    fake = FakeDocker()
    r = run(monkeypatch, folder, fake)
    assert r["ok"], r
    pkgs, none = hashes(folder)
    root = home / "curate-images"
    assert r["root"] == str(root.resolve())
    assert r["images"][pkgs] == {"tar": str(root.resolve() / f"{pkgs}.tar"), "steps": ["s0", "s1"],
                                 "packages": ["pandas", "requests"], "base": BASE, "source": "built"}
    assert r["images"][none]["steps"] == ["s2"] and r["images"][none]["source"] == "built"
    for h in (pkgs, none):
        assert (root / f"{h}.tar").read_text() == "TAR"
        assert (root / f"{h}.Dockerfile").read_text() == (folder / "images" / h / "Dockerfile").read_text()
        assert (root / f"{h}.freeze").read_text().startswith("# base image: python@sha256:" + "d" * 64)
        assert "docker build -t curate-env:" + h in (root / f"{h}.log").read_text()
    assert "pandas==1.0\nrequests==1.0\n" in (root / f"{pkgs}.freeze").read_text()
    assert sorted(p.name for p in root.iterdir() if ".tmp-" in p.name) == []
    verbs = [c[1] for c in fake.calls]
    builds = [c for c in fake.calls if c[1] == "build"]
    assert [c[2:4] for c in builds] == [["-t", f"curate-env:{h}"] for h in sorted((pkgs, none))]
    assert builds[0][-1] == str(folder / "images" / sorted((pkgs, none))[0])
    assert verbs.count("save") == 2 and verbs.count("load") == 0
    assert {st: i["image_source"] for st, i in r["steps"].items()} == {"s0": "built", "s1": "built", "s2": "built"}


def test_built_and_saved_are_separate_steps(monkeypatch, home, folder):
    """Build + tag (build_image) and delivery (save_tar) are separate functions: a registry push can
    replace save_tar later."""
    assert callable(PI.build_image) and callable(PI.save_tar)
    fake = FakeDocker()
    run(monkeypatch, folder, fake)
    order = [c[1] for c in fake.calls]
    assert order.index("build") < order.index("run") < order.index("save")
    step_runs = [i for i, c in enumerate(fake.calls) if c[1] == "run" and "-v" in c]
    assert len(step_runs) == 3 and min(step_runs) > max(i for i, c in enumerate(fake.calls) if c[1] == "save")


# ── c: the base ──

def test_a_present_base_is_not_pulled(monkeypatch, home, folder):
    fake = FakeDocker(present=(BASE,))
    assert run(monkeypatch, folder, fake)["ok"]
    assert fake.count("pull") == 0


def test_a_missing_base_is_pulled_once(monkeypatch, home, folder):
    fake = FakeDocker(present=())
    assert run(monkeypatch, folder, fake)["ok"]
    assert fake.count("pull") == 1 and ["docker", "pull", BASE] in fake.calls


def test_a_base_that_cannot_be_pulled_stops_with_the_message(monkeypatch, home, folder):
    fake = FakeDocker(present=(), pull_fails=True)
    r = run(monkeypatch, folder, fake)
    assert not r["ok"]
    assert r["error"].startswith(f"maxwell couldn't download base image {BASE}. Only public registry images are "
                                 "supported.")
    assert fake.count("build") == 0 and not list((home / "curate-images").glob("*.tar"))
    assert r["error"].endswith(f"supported. (docker pull: {PULL_ERROR})")  # docker's own words, in the message
    lines = failed_log(home, r).splitlines()
    assert re.fullmatch(r"# time: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}", lines[0])
    assert lines[1] == f"# base image: {BASE}" and lines[2] == f"# failed: {r['error']}"
    assert [l for l in lines[3:] if l] == [f"$ docker image inspect {BASE}", "Error: No such image",
                                           f"$ docker pull {BASE}", PULL_ERROR]


def failed_log(home, r) -> str:
    return (home / "curate-images" / f"{r['failed']}.log").read_text()


def test_other_failures_before_the_build_are_logged_too(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(present=(), raise_on="pull"))  # the deadline passes during the pull
    log = failed_log(home, r)
    assert "safe to run launch again" in r["error"] and f"# failed: {r['error']}" in log
    assert log.rstrip().endswith(f"$ docker pull {BASE}")

    def no_docker(argv, timeout):
        raise FileNotFoundError(2, "No such file or directory", "docker")
    r = run(monkeypatch, folder, no_docker)
    assert not r["ok"] and r["error"].startswith("docker could not be started on maxwell: ")
    assert f"# failed: {r['error']}" in failed_log(home, r)
    (folder / "images" / r["failed"] / "Dockerfile").unlink()
    r = run(monkeypatch, folder, FakeDocker())
    assert "Dockerfile is missing" in r["error"] and f"# failed: {r['error']}" in failed_log(home, r)


def test_a_launch_that_works_replaces_the_failed_log(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(present=(), pull_fails=True))
    assert "# failed:" in failed_log(home, r)
    assert run(monkeypatch, folder, FakeDocker(present=()))["ok"]
    log = failed_log(home, r)
    assert "# failed:" not in log and f"$ docker pull {BASE}\npulled" in log and "$ docker build" in log


# ── e: what runs in the image ──

def test_an_import_failure_stops_and_names_package_module_and_steps(monkeypatch, home, folder):
    fake = FakeDocker(import_fail=("requests",))
    r = run(monkeypatch, folder, fake)
    pkgs, _ = hashes(folder)
    assert not r["ok"] and r["failed"] == pkgs
    assert r["error"] == (f"package requests is installed in image {pkgs} (steps s0, s1) but `import requests` fails: "
                          "requests: ImportError: libGL.so.1: cannot open")
    assert not (home / "curate-images" / f"{pkgs}.tar").exists()
    assert (home / "curate-images" / f"{pkgs}.log").is_file()  # the log is kept for the user


def test_a_base_without_python_or_pip_is_refused(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(python_ok=False))
    assert not r["ok"] and r["error"].startswith("python3 does not run in image") and "needs Python 3 and pip" in r["error"]
    r = run(monkeypatch, folder, FakeDocker(pip_ok=False))
    assert not r["ok"] and r["error"].startswith("pip does not run in image") and "No module named pip" in r["error"]


def test_an_externally_managed_base_is_said_plainly(monkeypatch, home, folder):
    out = ("error: externally-managed-environment\n\n× This environment is externally managed\n"
           "╰─> To install Python packages system-wide, try apt install python3-xyz\n")
    r = run(monkeypatch, folder, FakeDocker(build_out=out, build_code=1))
    assert not r["ok"]
    assert r["error"] == (f"pip in base image {BASE} refuses to install packages: its Python is externally managed "
                          "(PEP 668). Choose a base whose pip may install, such as python:3.13-slim, at Gate 2 "
                          "(a new version).")


def test_any_other_build_failure_shows_the_end_of_the_build_log(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(build_out="ERROR: No matching distribution found for nosuchpkg\n",
                                            build_code=1))
    assert not r["ok"] and "failed on maxwell" in r["error"] and "No matching distribution found" in r["error"]


def check_script(pkgs):
    """The real check, run with this Python (the image's python3 in production)."""
    p = subprocess.run([sys.executable, "-c", PI.CHECK_SCRIPT, json.dumps(pkgs), json.dumps(PI.IMPORT_NAMES)],
                       capture_output=True, text=True)
    line = next(l for l in p.stdout.splitlines() if l.startswith("CURATE_CHECK "))
    return json.loads(line[len("CURATE_CHECK "):])


def test_import_names_come_from_the_image_first_then_the_table_then_dashes():
    res = check_script(["pyyaml", "scikit-learn", "my-missing-pkg"])
    assert res["pip"] is True and res["python"] and "freeze" in res
    # pyyaml is installed here: packages_distributions() says its module is yaml
    assert res["imports"]["pyyaml"] == {"ok": True, "module": "yaml"}
    # not installed: the table names the module, so the error names sklearn, not scikit_learn
    assert res["imports"]["scikit-learn"]["ok"] is False and res["imports"]["scikit-learn"]["module"] == "sklearn"
    # unknown everywhere: "-" -> "_"
    assert res["imports"]["my-missing-pkg"]["module"] == "my_missing_pkg"
    assert PI.IMPORT_NAMES["beautifulsoup4"] == "bs4" and PI.IMPORT_NAMES["pillow"] == "PIL"


# ── every step, every launch: its code imports in its image ──

def test_an_undeclared_import_stops_the_launch(monkeypatch, home, folder):
    fake = FakeDocker(step_missing={"s2": "pandas"})
    r = run(monkeypatch, folder, fake)
    assert not r["ok"]
    assert r["error"] == "step s2 imports pandas, which isn't in its image; declare it and make a new version"


def test_the_import_check_also_runs_for_reused_images(monkeypatch, home, folder):
    root = home / "curate-images"
    root.mkdir()
    for h in hashes(folder):
        (root / f"{h}.tar").write_text("old")
    fake = FakeDocker(tags={f"curate-env:{h}" for h in hashes(folder)}, step_missing={"s0": "scipy"})
    r = run(monkeypatch, folder, fake)
    assert not r["ok"] and r["error"].startswith("step s0 imports scipy, which isn't in its image")
    assert fake.count("build") == 0


def test_code_that_fails_on_import_for_another_reason(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(step_error="s1"))
    assert not r["ok"] and r["error"].startswith("step s1: its code fails when imported in its image")
    assert "SyntaxError" in r["error"]


def test_a_pruned_tag_is_loaded_back_from_the_tar_before_the_check(monkeypatch, home, folder):
    root = home / "curate-images"
    root.mkdir()
    for h in hashes(folder):
        (root / f"{h}.tar").write_text("TAR")
    fake = FakeDocker(tags=())  # docker image prune removed curate-env:*
    r = run(monkeypatch, folder, fake)
    assert r["ok"], r
    loads = [c for c in fake.calls if c[1] == "load"]
    assert sorted(c[-1] for c in loads) == sorted(str(root.resolve() / f"{h}.tar") for h in hashes(folder))
    assert all(i["loaded_from_tar"] and i["source"] == "reused" for i in r["images"].values())
    assert fake.count("build") == 0
    r = run(monkeypatch, folder, FakeDocker(tags=(), load_fails=True))
    assert not r["ok"] and r["error"].startswith("docker load -i ") and "invalid tar header" in r["error"]


def test_the_import_script_reports_the_missing_top_level_module(tmp_path):
    code = tmp_path / "step.py"
    code.write_text("import os\nimport nosuchmod_xyz.sub\n\ndef main(inputs, outputs, params):\n    raise SystemExit(9)\n")
    p = subprocess.run([sys.executable, "-c", PI.IMPORT_SCRIPT, str(code)], capture_output=True, text=True)
    assert p.returncode == 3 and p.stdout.strip() == "CURATE_MISSING nosuchmod_xyz"
    code.write_text("import json\n\ndef main(inputs, outputs, params):\n    raise SystemExit(9)\n")  # main not called
    p = subprocess.run([sys.executable, "-c", PI.IMPORT_SCRIPT, str(code)], capture_output=True, text=True)
    assert p.returncode == 0 and p.stdout.strip() == "CURATE_IMPORTED"


# ── b, g: one build per hash, and the deadline ──

def test_two_concurrent_launches_build_each_image_once(monkeypatch, home, folder):
    fake = FakeDocker(build_delay=0.4)
    monkeypatch.setattr(PI, "RUN", fake)
    monkeypatch.setattr(PI, "LOCK_POLL", 0.05)
    results = []

    def launch():
        results.append(PI.build_all(wf_of(folder), where="maxwell"))

    threads = [threading.Thread(target=launch) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r["ok"] for r in results), results
    assert fake.count("build") == 2  # two images, each built once
    for h in hashes(folder):
        assert sorted(r["images"][h]["source"] for r in results) == ["built", "reused"]


def test_a_crash_mid_save_leaves_no_tar(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(save="fail"))
    root = home / "curate-images"
    assert not r["ok"] and "docker save of image" in r["error"] and "no space left" in r["error"]
    assert not list(root.glob("*.tar")) and not list(root.glob(".*.tmp-*"))
    with pytest.raises(KeyboardInterrupt):  # killed halfway: the partial file is removed on the way out
        run(monkeypatch, folder, FakeDocker(save="crash"))
    assert not list(root.glob("*.tar")) and not list(root.glob(".*.tmp-*"))
    r = run(monkeypatch, folder, FakeDocker())  # the next launch builds it properly
    assert r["ok"] and len(list(root.glob("*.tar"))) == 2


def test_temp_files_older_than_a_deadline_are_removed_under_the_lock(monkeypatch, home, folder):
    root = home / "curate-images"
    root.mkdir()
    h = sorted(hashes(folder))[0]
    old, new = root / f".{h}.tar.tmp-111", root / f".{h}.tar.tmp-222"
    old.write_text("PARTIAL")
    new.write_text("PARTIAL")
    past = time.time() - PI.DEFAULT_TIMEOUT - 60
    os.utime(old, (past, past))
    assert run(monkeypatch, folder, FakeDocker())["ok"]
    assert not old.exists() and new.exists()  # a recent one may belong to a save still running


def test_a_timeout_says_the_build_may_still_be_running(monkeypatch, home, folder):
    r = run(monkeypatch, folder, FakeDocker(raise_on="build"))
    assert not r["ok"] and r["error"] == "the build may still be running on maxwell; it's safe to run launch again"
    assert not list((home / "curate-images").glob("*.tar"))


def test_waiting_for_another_launchs_lock_ends_at_the_deadline(monkeypatch, home, folder):
    import fcntl
    root = home / "curate-images"
    root.mkdir()
    first = sorted(hashes(folder))[0]
    held = open(root / f"{first}.lock", "a")
    fcntl.flock(held, fcntl.LOCK_EX)  # another launch is building it
    monkeypatch.setattr(PI, "LOCK_POLL", 0.05)
    fake = FakeDocker()
    try:
        r = run(monkeypatch, folder, fake, timeout=0.3)
    finally:
        held.close()
    assert not r["ok"] and r["error"] == "the build may still be running on maxwell; it's safe to run launch again"
    assert fake.count("build") == 0


def test_images_go_to_the_real_home_of_the_user_running_it(tmp_path, monkeypatch, folder):
    real = tmp_path / "data" / "alice"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "link"))
    r = run(monkeypatch, folder, FakeDocker())
    assert r["root"] == str(real.resolve() / "curate-images")
    assert all(i["tar"].startswith(str(real.resolve())) for i in r["images"].values())


# ── the command line ──

def test_the_image_command_refuses_a_folder_prepared_before_step_images(tmp_path, folder):
    import yaml
    doc = yaml.safe_load((folder / "workflow.yml").read_text())
    del doc["metadata"]["curate.images"]
    (folder / "workflow.yml").write_text(yaml.safe_dump(doc))
    p = subprocess.run([sys.executable, str(BACKENDS / "pegasus_backend.py"), "image", str(folder / "workflow.yml"),
                        "--where", "maxwell"], capture_output=True, text=True, env={**os.environ, "HOME": str(tmp_path)})
    assert p.returncode == 1, p.stderr
    out = json.loads(p.stdout)
    assert out["ok"] is False and "prepared before step images" in out["error"]


def test_other_commands_still_need_work(folder):
    p = subprocess.run([sys.executable, str(BACKENDS / "pegasus_backend.py"), "status", str(folder / "workflow.yml")],
                       capture_output=True, text=True)
    assert p.returncode == 2 and "status needs --work" in p.stderr
