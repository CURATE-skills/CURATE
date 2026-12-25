"""Step 13, commit 10c: approved.json is outside the version hash, so a deploy takes nothing from its deploy
fields. One field at a time is edited (with its spec_sha256 recomputed, as anyone editing it could), and each
edit is either refused or has no effect on the FaaSr bundle, the deployment, its folders or its secrets."""
import json
from pathlib import Path

import pytest

import catalog_store as CS
import catalog_workflow as W
import deploy as D
import emit
import execution as X
import ids
import runstate
import spec as S
from conftest import call, ok

E2 = Path(__file__).parent / "fixtures" / "catalog-e2-export"
WID = "mapreduce-word-count-v1"


def project_with_version(tmp_path, edit=None) -> Path:
    project = tmp_path / "project"
    vdir = W.rebuild(CS.Store(E2), "mapreduce-word-count", 1, project / "workflows" / WID)
    ids.adopt_workflows_root(project)
    if edit:
        a = json.loads((vdir / "approved.json").read_text())
        edit(a)
        a["spec_sha256"] = X.spec_sha256(a["spec"])
        (vdir / "approved.json").write_text(json.dumps(a, indent=2, sort_keys=True) + "\n")
    return project


def deployed_as(tmp_path, capsys, edit=None):
    """(the bundle as deploy would upload it, its secret names) for a new run of the version; or the refusal."""
    project = project_with_version(tmp_path, edit)
    code, out = call(S, ["start", "--at", "deploy", "--workflow", WID, "--project-dir", str(project)], capsys)
    if code:
        return out["error"]
    s = runstate.read_state(Path(out["run"]))
    wf = X.faasr_built(s, Path(out["run"]))["workflow"]
    copy_wf, targets, s3 = D.deploy_copy(wf, WID, "RUN", "user", "repo", "main")
    return {"bundle": copy_wf, "secrets": D.required_secret_names(wf), "targets": targets,
            "s3": [{k: t[k] for k in ("store", "prefix", "kind")} for t in s3]}


def top(key, value):
    return lambda a: a["spec"].__setitem__(key, value)


def node(i, key, value):
    return lambda a: a["spec"]["nodes"][i].__setitem__(key, value)


NO_EFFECT = {
    "spec.name": top("name", "other_name"),
    "spec.folder": top("folder", "other-workflows-data"),
    "spec.compute_target": top("compute_target", "SomeoneElse"),
    "spec.data_store": top("data_store", "OtherBucket"),
    "spec.description": top("description", "changed"),
    "spec.assumptions": top("assumptions", ["changed"]),
    "node description": node(1, "description", "changed"),
    "node source": node(1, "source", "catalog"),
    "node catalog_id": node(1, "catalog_id", "split@v9"),
    "node origin_kind": node(1, "origin_kind", "catalog"),
    "node user_model_mode": node(1, "user_model_mode", "adapt"),
    "node tests": node(1, "tests", "raise SystemExit('tests ran')\n"),
    "workflow_name": lambda a: a.__setitem__("workflow_name", "other"),
    "session, approved_at": lambda a: a.update(session="x", approved_at="y"),
}
REFUSED = {
    "node packages": node(1, "dependencies", ["pandas"]),
    "node secrets": node(1, "secrets", ["API_KEY"]),
    "node rank": node(2, "rank", 7),
    "node code": node(1, "code", "def main(inputs, outputs, params):\n    pass\n"),
}


@pytest.mark.parametrize("field", NO_EFFECT)
def test_an_edited_deploy_or_origin_field_changes_nothing_that_is_deployed(field, tmp_path, capsys):
    baseline = deployed_as(tmp_path / "base", capsys)
    got = deployed_as(tmp_path / "edited", capsys, NO_EFFECT[field])
    assert isinstance(got, dict), got
    assert got == baseline
    assert baseline["secrets"] == ["GH_PAT", "S3_AccessKey", "S3_SecretKey"]
    assert set(baseline["bundle"]["ComputeServers"]) == {"GH"} and set(baseline["bundle"]["DataStores"]) == {"S3"}
    assert {a["Arguments"]["folder"] for a in baseline["bundle"]["ActionList"].values()} == {f"{WID}/RUN"}


@pytest.mark.parametrize("field", REFUSED)
def test_an_edited_field_that_reaches_the_workflow_is_refused(field, tmp_path, capsys):
    got = deployed_as(tmp_path, capsys, REFUSED[field])
    assert isinstance(got, str) and "does not match the version" in got and "its spec does not build this version" in got


def test_the_labels_come_from_the_settings(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FAASR_COMPUTE_TARGET", "MyGH")
    monkeypatch.setenv("FAASR_DATA_STORE", "MyStore")
    got = deployed_as(tmp_path, capsys, top("compute_target", "SomeoneElse"))
    assert got["secrets"] == ["MyGH_PAT", "MyStore_AccessKey", "MyStore_SecretKey"]
    assert set(got["bundle"]["ComputeServers"]) == {"MyGH"} and got["bundle"]["DefaultDataStore"] == "MyStore"
    monkeypatch.setenv("FAASR_DATA_STORE", "my store!")
    with pytest.raises(ValueError, match="FAASR_DATA_STORE"):
        emit.faasr_labels()


def test_a_version_never_seeds_a_session_so_its_origins_never_reach_reuse(tmp_path, capsys):
    """approved.json's spec enters only a deploy run: --workflow starts nothing else, a deploy run can't go back
    before deploy, and --from-file / --from-bundle don't take a version folder or its approved.json. A session's
    origin_kind "catalog" is set only by its own reuse decisions (every step is decided: spec.decide_node)."""
    project = project_with_version(tmp_path, node(1, "origin_kind", "catalog"))
    vdir = project / "workflows" / WID
    for at in ("resolve", "generate"):
        code, out = call(S, ["start", "--at", at, "--workflow", WID, "--project-dir", str(project), "--dry-run"], capsys)
        assert code and "use it with --start-at deploy" in out["error"]
    code, out = call(S, ["start", "--at", "generate", "--from-file", str(vdir / "approved.json"), "--project-dir",
                         str(project), "--dry-run", "--existing-code", "keep"], capsys)
    assert code and "is not a valid WorkflowSpec" in out["error"]
    code, out = call(S, ["start", "--at", "generate", "--from-bundle", str(vdir), "--project-dir", str(project),
                         "--dry-run", "--existing-code", "keep"], capsys)
    assert code and "is not a curate bundle" in out["error"]
    run = ok(S, ["start", "--at", "deploy", "--workflow", WID, "--project-dir", str(project)], capsys)["run"]
    code, out = call(S, ["begin", "--session", run, "--stage", "reuse"], capsys)
    assert "it only deploys" in json.dumps(out)


def test_the_tests_field_is_never_run(tmp_path, monkeypatch):
    """A node's `tests` (Python test source) is not run by a session's stub test or a rebuild's (which uses the
    same stubtest.run_stubtest); generate's agent writes and runs its own checks, not this field."""
    import stubtest
    from test_catalog_rebuild import catalog_with_peek, peek_session
    marker = tmp_path / "MARK"
    session, nd = peek_session(tmp_path, catalog_with_peek(tmp_path), {})
    s = json.loads((session / "state.json").read_text())
    s["spec"]["nodes"][0]["tests"] = f"open({str(marker)!r}, 'w').write('ran')\n"
    (session / "state.json").write_text(json.dumps(s))
    assert stubtest.run_stubtest(session, "peek", "strict")["ok"]
    assert not marker.exists()
    scripts = Path(__file__).parents[1] / "scripts"
    readers = [p.name for p in scripts.glob("*.py") if '"tests"' in p.read_text() or ".tests" in p.read_text()]
    assert sorted(readers) == ["runstate.py", "spec.py"]  # excluded from hashes and views only


def earlier_run(project, rid, labels, registered=True):
    runs = project / "workflows" / WID / "runs"
    d = runs / rid
    (d / "bundle").mkdir(parents=True)
    servers, store = labels
    (d / "bundle" / "workflow.json").write_text(json.dumps({"ComputeServers": {servers: {}}, "DefaultDataStore": store}))
    (d / "state.json").write_text(json.dumps({
        "run_id": rid, "execution": {"bundle_dir": str(d / "bundle")},
        "deploy": {"deploy_name": WID, "steps": {"register": {"ok": registered}}}}))


def test_a_label_change_from_the_last_deployment_names_both_values_the_setting_and_what_happens(tmp_path):
    project = tmp_path / "p"
    earlier_run(project, "20261201-000000-aaaa", ("OldGH", "S3"))
    s = {"run_id": "20261224-000000-bbbb", "run_dir": str(project / "workflows" / WID / "runs" / "20261224-000000-bbbb"),
         "workflow_id": WID}
    msg = D.label_change(s, {"ComputeServers": {"GH": {}}, "DefaultDataStore": "S3"}, WID)
    assert "registered by run 20261201-000000-aaaa" in msg
    assert "compute target 'OldGH' → 'GH' (FAASR_COMPUTE_TARGET; secret OldGH_PAT → GH_PAT)" in msg
    assert "data store" not in msg.split("Nothing was changed")[0]
    first, rest = msg.split("To use the new labels instead")
    assert "Safest: set FAASR_COMPUTE_TARGET=OldGH and FAASR_DATA_STORE=S3" in first
    assert "the deployment and every earlier run stay as they are" in first and "teardown" not in first
    assert f"/curate-skills:curate-deploy --teardown --workflow {WID} --all" in rest
    assert "deletes the deployment and every run's payload and logs" in rest
    assert "keep them (the default), download them first, or delete them" in rest
    assert f"download-outputs --run {WID}/<run-id>" in rest and "Local run folders are never deleted" in rest
    assert "keep their results" not in msg
    assert D.label_change(s, {"ComputeServers": {"OldGH": {}}, "DefaultDataStore": "S3"}, WID) is None
    earlier_run(project, "20261202-000000-cccc", ("Other", "S3"), registered=False)  # never registered: not counted
    assert "registered by run 20261201-000000-aaaa" in D.label_change(s, {"ComputeServers": {"GH": {}},
                                                                         "DefaultDataStore": "S3"}, WID)


def test_the_label_message_matches_what_teardown_all_does():
    """What the message promises is what teardown_version does: it asks keep / delete / download for the
    outputs (keep is the default), deletes everything else it lists, and never touches local run folders."""
    import inspect
    src = inspect.getsource(D.teardown_version)
    assert "keep outputs / delete all / download" in src and 'kept = out_objs if outputs == "keep" else []' in src
    assert set(D.OUTPUT_CHOICES) >= {"keep", "delete", "download"}
    assert '"--outputs", default="keep"' in inspect.getsource(D.main)


def test_start_this_run_says_where_a_faasr_run_goes(tmp_path, capsys, monkeypatch):
    project = project_with_version(tmp_path)
    out = ok(S, ["start", "--at", "deploy", "--workflow", WID, "--project-dir", str(project), "--dry-run"], capsys)
    line = next(x for x in S.start_summary("deploy", out).splitlines() if x.startswith("- FaaSr:"))
    assert line == ("- FaaSr: repo <FAASR_GH_USERNAME not set>/<FAASR_ACTION_REPO not set> (branch main) · data store S3: "
                    "bucket <FAASR_S3_BUCKET not set> at the AWS default endpoint · "
                    f"folder {WID}/<run id>/ · secrets GH_PAT, S3_AccessKey, S3_SecretKey")
    for k, v in {"FAASR_GH_USERNAME": "alice", "FAASR_ACTION_REPO": "faasr-actions", "FAASR_S3_BUCKET": "data",
                 "FAASR_S3_ENDPOINT": "https://s3.example.org", "CURATE_DEPLOY_NAME_SUFFIX": "-a"}.items():
        monkeypatch.setenv(k, v)
    out = ok(S, ["start", "--at", "deploy", "--workflow", WID, "--project-dir", str(project)], capsys)
    line = next(x for x in S.start_summary("deploy", out).splitlines() if x.startswith("- FaaSr:"))
    assert line == ("- FaaSr: repo alice/faasr-actions (branch main) · data store S3: bucket data at "
                    f"https://s3.example.org · folder {WID}-a/{out['run_id']}/ · secrets GH_PAT, S3_AccessKey, S3_SecretKey")


FAASR_NAMES = ("FAASR_GH_USERNAME", "FAASR_ACTION_REPO", "FAASR_ACTION_BRANCH", "FAASR_S3_BUCKET", "FAASR_S3_ENDPOINT",
               "CURATE_DEPLOY_NAME_SUFFIX", "FAASR_COMPUTE_TARGET", "FAASR_DATA_STORE")


def test_settings_only_in_the_settings_file_reach_start_this_run_and_the_bundle(tmp_path, capsys, monkeypatch):
    """Checks on maxwell: "Start this run?" said the repo and bucket were not set although ~/.config/curate/.env
    set them (spec.py never read the file; only deploy.py and monitor.py load it). The labels a bundle is built
    with were read the same way. Now both read the environment, else the file, and the environment is unchanged."""
    import envfile
    for v in FAASR_NAMES:
        monkeypatch.delenv(v, raising=False)
    f = tmp_path / "settings.env"
    f.write_text("FAASR_GH_USERNAME=alice\nexport FAASR_ACTION_REPO='faasr-actions'\nFAASR_S3_BUCKET=\"data\"\n"
                 "FAASR_S3_ENDPOINT=https://s3.example.org\nFAASR_COMPUTE_TARGET=MyGH\nFAASR_DATA_STORE=MyStore\n")
    monkeypatch.setattr(envfile, "default_path", lambda: f)
    project = project_with_version(tmp_path)
    out = ok(S, ["start", "--at", "deploy", "--workflow", WID, "--project-dir", str(project)], capsys)
    line = next(x for x in out["summary"].splitlines() if x.startswith("- FaaSr:"))
    assert line == ("- FaaSr: repo alice/faasr-actions (branch main) · data store MyStore: bucket data at "
                    f"https://s3.example.org · folder {WID}/{out['run_id']}/ · secrets MyGH_PAT, MyStore_AccessKey, "
                    "MyStore_SecretKey")
    labels = emit.faasr_labels()
    assert (labels["compute_target"], labels["data_store"]) == ("MyGH", "MyStore")
    assert labels["source"] == {"compute_target": "FAASR_COMPUTE_TARGET in the settings file",
                                "data_store": "FAASR_DATA_STORE in the settings file"}
    s = runstate.load(Path(out["run"]))
    built = X.faasr_built(s, Path(out["run"]))
    assert set(built["workflow"]["ComputeServers"]) == {"MyGH"} and built["workflow"]["DefaultDataStore"] == "MyStore"
    assert not any(v in __import__("os").environ for v in FAASR_NAMES)  # read, never loaded into the environment
    monkeypatch.setenv("FAASR_DATA_STORE", "EnvStore")  # the environment still wins
    assert emit.faasr_labels()["data_store"] == "EnvStore"
