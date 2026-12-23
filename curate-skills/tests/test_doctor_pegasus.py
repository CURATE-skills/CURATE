"""doctor.py --pegasus: settings, IR tools, and the host checks (local or over ssh). No test runs
Pegasus, HTCondor, Docker or ssh: commands go through a fake doctor._run."""
from argparse import Namespace
from pathlib import Path

import pytest

import doctor
import envfile

PLUGIN = Path(__file__).resolve().parents[1]


def rows(r):
    return {x["check"]: (x["status"], x["message"]) for x in r.rows if x["group"] == "pegasus"}


class FakeHost:
    """Answers doctor._run: commands are matched by a substring of the shell command."""

    def __init__(self, answers=None, ssh_ok=True, shared=False, err="ssh: connect to host maxwell port 22: Connection refused"):
        self.calls, self.ssh_ok, self.shared, self.err = [], ssh_ok, shared, err
        self.answers = {"true": (0, "", ""), "pegasus-version": (0, "5.1.3\n", ""),
                        "import Pegasus.api": (0, "", ""), "condor_q": (0, "", ""),
                        "docker info": (0, "29.2.1\n", ""), "curate-images": (0, "", "")}
        self.answers.update(answers or {})

    def __call__(self, cmd, timeout=60, **kw):
        self.calls.append(cmd)
        if cmd[:3] == ["ssh", "-O", "check"]:
            return (0, "", "Master running (pid=1)\n") if self.shared else (
                255, "", 'No ControlPath specified for "-O" command\n')
        if cmd[0] == "ssh" and not self.ssh_ok:
            return 255, "", self.err
        command = cmd[-1]
        for key, ans in self.answers.items():
            if key == command or (key != "true" and key in command):
                return ans
        raise AssertionError(f"unexpected command {cmd}")


def test_settings_defaults_and_local():
    s = doctor.pegasus_settings({})
    assert s == {"host": None, "runtime": "docker"}  # no image setting (step 10)
    assert doctor.pegasus_settings({"CURATE_PEGASUS_HOST": "local"})["host"] is None
    assert doctor.pegasus_settings({"CURATE_PEGASUS_HOST": " maxwell "})["host"] == "maxwell"


@pytest.mark.parametrize("env,needle", [
    ({"CURATE_PEGASUS_HOST": "-oProxyCommand=evil"}, "not an ssh host name"),
    ({"CURATE_PEGASUS_HOST": "a host"}, "not an ssh host name"),
    ({"CURATE_PEGASUS_RUNTIME": "podman"}, "use docker (the default)"),
    ({"CURATE_PEGASUS_RUNTIME": "singularity"}, "only the Docker runtime is supported"),
])
def test_bad_settings_fail_and_skip_host_checks(monkeypatch, env, needle):
    fake = FakeHost()
    monkeypatch.setattr(doctor, "_run", fake)
    r = doctor.Report()
    s = doctor.pegasus_settings(env)
    assert doctor.check_pegasus_settings(r, s) is False
    status, msg = rows(r)["settings"]
    assert status == "fail" and needle in msg
    assert fake.calls == []


def test_ir_tools_present_in_this_plugin(tmp_path):
    r = doctor.Report()
    doctor.check_ir_tools(r)
    assert rows(r)["IR tools"][0] == "ok"
    r = doctor.Report()
    doctor.check_ir_tools(r, tmp_path)
    status, msg = rows(r)["IR tools"]
    assert status == "fail" and "curate_ir/backends/pegasus_backend.py" in msg


def test_local_host_all_ok(monkeypatch):
    fake = FakeHost()
    monkeypatch.setattr(doctor, "_run", fake)
    r = doctor.Report()
    doctor.check_pegasus_host(r, doctor.pegasus_settings({}))
    got = rows(r)
    assert list(got) == ["pegasus-version", "Pegasus Python API", "HTCondor", "container runtime", "image folder"]
    assert all(s == "ok" for s, _ in got.values())
    assert got["pegasus-version"][1] == "Pegasus 5.1.3" and "Docker 29.2.1" in got["container runtime"][1]
    assert "usable by this user" in got["container runtime"][1] and "~/curate-images/ is writable" in got["image folder"][1]
    (images,) = [c for c in fake.calls if "curate-images" in c[-1]]
    assert images[-1] == doctor.IMAGES_WRITABLE and "mkdir" not in images[-1]  # read-only: creates nothing
    assert all(c[:2] == ["sh", "-c"] for c in fake.calls)  # nothing over ssh
    assert any("pegasus-config --python" in c[-1] for c in fake.calls)


def test_remote_host_runs_everything_over_batch_ssh(monkeypatch):
    fake = FakeHost()
    monkeypatch.setattr(doctor, "_run", fake)
    r = doctor.Report()
    doctor.check_pegasus_host(r, doctor.pegasus_settings({"CURATE_PEGASUS_HOST": "maxwell"}))
    got = rows(r)
    assert list(got) == ["ssh", "pegasus-version", "Pegasus Python API", "HTCondor", "container runtime", "image folder"]
    assert all(s == "ok" for s, _ in got.values()) and "on maxwell" in got["HTCondor"][1]
    assert "~/curate-images/ on maxwell is writable" in got["image folder"][1]
    assert fake.calls[0] == ["ssh", "-O", "check", "maxwell"]  # before the login: that may open a connection
    for c in fake.calls[1:]:
        assert c[:6] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "maxwell"]


def test_unreachable_host_stops_early(monkeypatch):
    fake = FakeHost(ssh_ok=False)
    monkeypatch.setattr(doctor, "_run", fake)
    r = doctor.Report()
    doctor.check_pegasus_host(r, doctor.pegasus_settings({"CURATE_PEGASUS_HOST": "maxwell"}))
    got = rows(r)
    assert got["ssh"][0] == "fail" and "Connection refused" in got["ssh"][1] and "ssh maxwell true" in got["ssh"][1]
    assert got["pegasus"][0] == "fail" and len(fake.calls) == 2  # the connection check and the login


def ssh_row(monkeypatch, **kw):
    monkeypatch.setattr(doctor, "_run", FakeHost(**kw))
    r = doctor.Report()
    doctor.check_pegasus_host(r, {"host": "maxwell", "runtime": "docker"})
    return rows(r)["ssh"]


def test_the_ssh_line_says_how_the_login_works(monkeypatch):
    assert ssh_row(monkeypatch) == ("ok", "maxwell reachable (key-based, no prompt)")
    status, msg = ssh_row(monkeypatch, shared=True)
    assert status == "ok" and "shared connection (ControlMaster)" in msg and "key-based" not in msg
    assert msg.endswith("log in once with: ssh maxwell true")


@pytest.mark.parametrize("err,login", [
    ("me@maxwell: Permission denied (publickey,keyboard-interactive).", True),
    ("Host key verification failed.", True),
    ("ssh: Could not resolve hostname maxwell: nodename nor servname provided", False)])
def test_without_a_connection_doctor_says_to_log_in_once(monkeypatch, err, login):
    status, msg = ssh_row(monkeypatch, ssh_ok=False, err=err)
    assert status == "fail" and err in msg and "key-based" not in msg
    assert ("No shared connection is open: log in once with: ssh maxwell true" in msg) is login
    assert login or "Check that `ssh maxwell true` works" in msg
    assert "times out" not in msg


def test_doctor_explains_a_timeout_through_a_jump_host(monkeypatch):
    err = "Connection timed out during banner exchange\nConnection to UNKNOWN port 65535 timed out"
    status, msg = ssh_row(monkeypatch, ssh_ok=False, err=err)
    assert status == "fail" and "Connection to UNKNOWN port 65535 timed out" in msg
    assert ("No shared connection is open: log in once with: ssh maxwell true; if that also times out, check your "
            "network or whether maxwell is up. Run it in a terminal") in msg


@pytest.mark.parametrize("key,answer,check", [
    ("pegasus-version", (127, "", "sh: pegasus-version: not found"), "pegasus-version"),
    ("import Pegasus.api", (1, "", "ModuleNotFoundError: No module named 'yaml'"), "Pegasus Python API"),
    ("condor_q", (1, "", "Failed to fetch ads from schedd"), "HTCondor"),
    ("docker info", (1, "", "permission denied while trying to connect to the Docker daemon"),
     "container runtime"),
])
def test_each_failure_is_reported(monkeypatch, key, answer, check):
    monkeypatch.setattr(doctor, "_run", FakeHost({key: answer}))
    r = doctor.Report()
    doctor.check_pegasus_host(r, doctor.pegasus_settings({}))
    status, msg = rows(r)[check]
    assert status == "fail" and answer[2].split(":")[-1].strip() in msg


def test_an_image_folder_that_cannot_be_written_fails(monkeypatch):
    monkeypatch.setattr(doctor, "_run", FakeHost({"curate-images": (1, "", "")}))
    r = doctor.Report()
    doctor.check_pegasus_host(r, doctor.pegasus_settings({}))
    status, msg = rows(r)["image folder"]
    assert status == "fail" and "cannot be written by this user" in msg


@pytest.mark.parametrize("where", ["env", "file"])
def test_an_old_image_setting_is_one_warning_and_nothing_fails(core_ok, tmp_path, where):
    f = tmp_path / ".env"
    f.write_text("CURATE_PEGASUS_IMAGE=docker:///me/img:1\n" if where == "file" else "")
    core_ok.setattr(envfile, "default_path", lambda: f)
    core_ok.setattr(doctor, "_run", FakeHost())
    env = {"CURATE_PEGASUS_IMAGE": "docker:///me/img:1"} if where == "env" else {}
    r = doctor.run_checks(_args(), env=env, claude_dir=tmp_path)  # any doctor run, not only --pegasus
    warns = [x for x in r.rows if x["check"] == "CURATE_PEGASUS_IMAGE"]
    assert len(warns) == 1 and warns[0]["status"] == "warn" and not r.failed()
    assert warns[0]["message"].startswith("CURATE_PEGASUS_IMAGE is no longer used; the base image is chosen at Gate 2")
    assert ("set in the environment" if where == "env" else f"set in {f}") in warns[0]["message"]
    assert "docker:///me/img:1" not in warns[0]["message"]  # names and sources only, never the value
    r = doctor.run_checks(_args(pegasus=True), env=dict(env), claude_dir=tmp_path)
    assert len([x for x in r.rows if x["check"] == "CURATE_PEGASUS_IMAGE"]) == 1 and not r.failed()


def test_old_pegasus_is_a_warning(monkeypatch):
    monkeypatch.setattr(doctor, "_run", FakeHost({"pegasus-version": (0, "4.9.3\n", "")}))
    r = doctor.Report()
    doctor.check_pegasus_host(r, doctor.pegasus_settings({}))
    assert rows(r)["pegasus-version"][0] == "warn"


def _args(**kw):
    return Namespace(**{"deploy": False, "online": False, "pegasus": False, "plugin_root": None,
                        "catalog_dir": None, "config_catalog_dir": None, "json": False, **kw})


@pytest.fixture
def core_ok(monkeypatch):
    monkeypatch.setattr(doctor, "check_uv", lambda r: None)
    for fn in ("check_hook_python", "check_uv_envs", "check_foreground", "check_loaded_once", "check_catalog",
               "check_catalog_contents", "check_gitignore"):
        monkeypatch.setattr(doctor, fn, lambda r, *a, **k: None)
    return monkeypatch


def test_run_checks_only_with_flag_and_reads_settings_file(core_ok, tmp_path):
    fake = FakeHost()
    core_ok.setattr(doctor, "_run", fake)
    r = doctor.run_checks(_args(), env={}, claude_dir=tmp_path)
    assert rows(r) == {} and fake.calls == []
    f = tmp_path / ".env"
    f.write_text("CURATE_PEGASUS_HOST=maxwell\nCURATE_PEGASUS_RUNTIME=docker\n")
    core_ok.setattr(envfile, "default_path", lambda: f)
    env = {}
    r = doctor.run_checks(_args(pegasus=True), env=env, claude_dir=tmp_path)
    got = rows(r)
    assert got["settings"][0] == "ok" and "ssh host maxwell" in got["settings"][1]
    assert got["ssh"][0] == "ok" and fake.calls[0][0] == "ssh"
    assert env["CURATE_PEGASUS_HOST"] == "maxwell"  # filled from the file, as for deploy
    # A missing settings file is fine for Pegasus: every setting has a default.
    core_ok.setattr(envfile, "default_path", lambda: tmp_path / "none.env")
    r = doctor.run_checks(_args(pegasus=True), env={}, claude_dir=tmp_path)
    assert not [x for x in r.rows if x["check"] == "settings file"]
    assert rows(r)["settings"][0] == "ok" and not r.failed()


def test_cli_flag(core_ok, capsys):
    core_ok.setattr(doctor, "_run", FakeHost())
    assert doctor.main(["--pegasus"]) == 0
    out = capsys.readouterr().out
    assert "pegasus  pegasus-version" in out and "Pegasus 5.1.3" in out
