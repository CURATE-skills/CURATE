"""Runs: one deploy of an approved workflow version, with the target's bundle built from it.

  <project>/workflows/<workflow-id>/runs/<run-id>/state.json       the run's state
  <project>/workflows/<workflow-id>/runs/<run-id>/bundle/          the builder's output
  <project>/workflows/<workflow-id>/runs/<run-id>/manifest.json    ids.write_manifest

A run is opened by a session's Gate 4 (or "Start this run?"), and belongs to it,
or by `--start-at deploy --workflow <id>` / `--from-run`, and stands alone (runstate.py says how
their states fit together).

A run is "versioned" once emit wrote its draft (phase 6c on); Gate 4 approval publishes the draft as
a version, and every bundle is built from that version folder, never from the spec. The FaaSr
bundle is built when Gate 4 (or "Start this run?") chooses FaaSr; the Pegasus folder is built by
pegasus_deploy.py prepare (it needs the input files). Before approval, Gate 4 previews both targets
by building them in memory from the draft.

Runs approved before versions (no draft; their bundle came from the old emit) are no longer
deployed (phase 8): PRE_VERSION says what to do instead.
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent / "curate_ir"))
import ids  # noqa: E402


PRE_VERSION = ("this session was approved before workflow versions (its bundle came from the old emit, removed "
               "in phase 8), so it cannot be deployed; start a new session from it with --start-at emit --from-run "
               "{run_id} and approve Gate 4 again")


def pre_version(s: dict) -> str:
    return PRE_VERSION.format(run_id=s.get("run_id") or "<run_id>")


class ExecutionError(Exception):
    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or [message]


def is_versioned(s: dict) -> bool:
    return bool(s.get("workflow_id") or s.get("draft_dir"))


def project_of(s: dict, run) -> Path:
    return Path(s.get("project_dir") or Path(run).resolve().parent.parent.parent)


def gate4_ids(s: dict, run) -> tuple[str | None, str | None]:
    """(the workflow id the FaaSr deployment and the Pegasus workflow are named after, the id they get
    instead if the user drops the workflow as a duplicate at Gate 4). Once Gate 4 published: (its id,
    None). Before: a provisional id, the one Gate 4 would publish now (the next number after the
    project's versions and the catalog's versions and reservations): Gate 4 takes and reserves the real
    one when it is approved, which differs if another project or session takes this one first. And the
    existing version Gate 4 keeps on "drop" (the latest duplicate). (None, None) if unknown."""
    if s.get("workflow_id"):
        return s["workflow_id"], None
    if not s.get("spec"):
        return None, None
    try:
        import catalog_store
        name = s.get("workflow_name") or ids.slug(s["spec"]["name"])
        store = catalog_store.Store(Path(s["catalog_dir"]).expanduser()) if s.get("catalog_dir") else None
        plan = ids.plan_publish(source_dir(s, run), name, project_of(s, run), store=store)
        project = project_of(s, run)
        mine = store and store.held_for(name, project, s.get("run_id"), lambda n: set(ids.versions(n, project=project)))
    except Exception:  # noqa: BLE001 — a preview only; Gate 4 itself decides
        return None, None
    return (mine["workflow_id"] if mine else plan["workflow_id"]), (plan["duplicates"][-1] if plan["duplicates"] else None)


def stale_draft(s: dict) -> str | None:
    """Why the draft no longer matches the spec (it was changed after emit), or None."""
    if s.get("version_dir") or not s.get("draft_spec_hash"):
        return None
    from runstate import spec_hash  # not spec.py: that would pull spec's whole import tree in
    if s["draft_spec_hash"] != spec_hash(s.get("spec")):
        return (f"the workflow draft was built from an earlier version of the spec; run /curate-skills:curate-emit "
                f"--session {s.get('run_id')} again")
    return None


def source_dir(s: dict, run) -> Path:
    """The published version once Gate 4 approved; before that the draft (for previews)."""
    if s.get("version_dir"):
        return Path(s["version_dir"])
    if (why := stale_draft(s)):
        raise ExecutionError(why)
    return Path(s.get("draft_dir") or ids.draft_dir(run))


def load_workflow(folder: Path, *, deploy: bool = False):
    """The validated workflow. With deploy=True (what a deploy builds from), a version published
    before curate:name (8e8c9f9) is refused: without curate:name the builders would generate file
    names without the spec's file names and extensions (a function's savefig would write the wrong
    file), and versions are never edited, so it needs a new version."""
    from cwl.validate import validate
    inputs = folder / "inputs.yml"
    wf, errors, _ = validate(folder / "workflow.yml", inputs if inputs.is_file() else None)
    if errors:
        raise ExecutionError("the workflow does not validate: " + " | ".join(errors))
    if deploy and any(not port.name for st in wf.steps.values() for port in st.op_outputs.values()):
        raise ExecutionError(
            f"{wf.identifier or folder.name} was published before curate:name, so its generated file names would lose the "
            "spec's file names and extensions; it cannot be deployed. Generate a new version: "
            "--start-at emit --from-run <run_id> (the session that published it), and approve Gate 4 again.")
    return wf


def _spec(s: dict):
    from curate_models import WorkflowSpec
    return WorkflowSpec.model_validate(s["spec"])


def faasr_built(s: dict, run) -> dict:
    """The FaaSr bundle in memory (cwl_faasr.build). The compute-server and data-store labels come from the
    user's settings (emit.faasr_labels), never from the spec. A run of a published version (its spec is the
    version's approved.json, outside the version hash) takes the workflow name and folder from the workflow ID;
    deploy names the deployment and the run's S3 folder after it anyway. A session's own Gate 4 build keeps its
    spec's name and folder (they name the external inputs Gate 4 shows)."""
    import cwl_faasr
    import emit
    import runstate
    spec = _spec(s)
    if runstate.is_execution(s):
        name = folder = s.get("workflow_name") or ids.slug(spec.name)
    else:
        name, folder = spec.name, spec.folder
    try:
        labels = emit.faasr_labels()
    except ValueError as e:
        raise ExecutionError(str(e)) from e
    try:
        return cwl_faasr.build(load_workflow(source_dir(s, run), deploy=True), name, folder, labels["compute_target"],
                               labels["data_store"])
    except cwl_faasr.BuildError as e:
        raise ExecutionError("cannot be built for FaaSr: " + " | ".join(e.problems), e.problems) from e


def pegasus_built(s: dict, run, name: str) -> dict:
    import cwl_pegasus
    try:
        return cwl_pegasus.build(load_workflow(source_dir(s, run), deploy=True), name)
    except cwl_pegasus.BuildError as e:
        raise ExecutionError("cannot run on Pegasus: " + " | ".join(e.problems), e.problems) from e


SCHEMA_VERSION = 2
# What a run's state copies from the run that opened it (the approved version).
VERSION_FIELDS = ("workflow_name", "workflow_id", "workflow_version", "version_dir", "version_hash",
                  "workflow_content_hash")


def reserve_execution(project, wid: str) -> tuple[str, Path]:
    """A new run id of version `wid` and its folder (created, empty)."""
    while True:
        rid = ids.new_run_id()
        d = ids.execution_dir(project, wid, rid)
        try:
            d.mkdir(parents=True)
            return rid, d
        except FileExistsError:
            continue


def record(wid: str, rid: str, d: Path, target: str) -> dict:
    return {"run_id": rid, "reference": ids.reference(wid, rid), "dir": str(d), "target": target,
            "bundle_dir": str(d / "bundle")}


def new_execution(s: dict, run, target: str) -> dict:
    """The run a deploy uses. A standalone run is its own; a session
    opens a new one of its approved version, with a state.json that links it back (runstate.py)."""
    import runstate
    wid = s.get("workflow_id")
    if not wid:
        raise ExecutionError("no approved version: Gate 4 approval publishes it")
    if runstate.is_execution(s):
        return record(wid, s["run_id"], Path(run).resolve(), target)
    rid, d = reserve_execution(project_of(s, run), wid)
    rec = record(wid, rid, d, target)
    runstate.write_json_atomic(d / "state.json", {
        "schema_version": SCHEMA_VERSION, "kind": "execution", "run_id": rid, "reference": rec["reference"],
        "created": _now(), "project_dir": str(project_of(s, run)),
        **{k: s.get(k) for k in VERSION_FIELDS},
        "session": {"session_id": s.get("run_id"), "dir": str(Path(run).resolve())},
        "deploy_choice": "yes" if target == "faasr" else target,
        "execution": rec, "deploy": None, "monitor": None, **({"pegasus": None} if target == "pegasus" else {})})
    return rec


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── the approved spec of a version ───────────────────────────────────────────

def spec_sha256(spec: dict) -> str:
    import hashlib
    import json
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def approved_from_version(version_dir: Path, wid: str) -> dict | None:
    """The version's approved.json, checked, or None if the version has none (published before it).
    approved.json is outside the version hash, so it is checked on every read: it must name this
    version, record its content hash, hold the spec whose hash it records, and that spec must build
    exactly this version. Raises ExecutionError otherwise: an edited
    approved.json never changes what gets built. inputs.yml must be the published one too (not
    checked for a version published before its hash was recorded)."""
    a = ids.read_approved(version_dir)
    if a is None:
        if (Path(version_dir) / ids.APPROVED).exists():
            raise ExecutionError(f"{wid}/{ids.APPROVED} cannot be read; it was changed after publishing")
        return None
    actual = ids.draft_content_hash(version_dir)
    problems = []
    if a.get("workflow_id") != wid:
        problems.append(f"it names {a.get('workflow_id')!r}, not {wid}")
    if a.get("content_hash") != actual:
        problems.append("its content hash is not the version's")
    if not isinstance(a.get("spec"), dict) or a.get("spec_sha256") != spec_sha256(a.get("spec") or {}):
        problems.append("its spec is not the one it recorded (spec_sha256)")
    else:
        import spec_cwl
        from curate_models import WorkflowSpec
        try:
            built = spec_cwl.build(WorkflowSpec.model_validate(a["spec"]))
            rebuilt = spec_cwl.content_hash(built["workflow"], built["functions"])
        except Exception as e:  # noqa: BLE001 — any failure means it is not the approved spec
            rebuilt = f"(cannot be built: {e})"
        if rebuilt != actual:
            problems.append("its spec does not build this version")
    if problems:
        raise ExecutionError(f"{wid}/{ids.APPROVED} does not match the version ({'; '.join(problems)}): it was "
                             "changed after publishing, so it is not used. Restore it, or deploy from the session that "
                             "approved the version: --start-at deploy --from-run <run_id>")
    if "inputs_sha256" in a and a["inputs_sha256"] != ids.inputs_sha256(version_dir):
        raise ExecutionError(f"{wid}: this version's inputs.yml was edited; versions can't change, make a new version")
    return a


def approved_spec(project, wid: str, version_dir: Path, from_run: Path | None = None) -> tuple[dict, str]:
    """(spec, where it came from) for deploying version `wid` again: the version's approved.json
    (checked: approved_from_version); for a version published before it, the latest Gate 4 approval
    of `from_run` if given, else of the session in this project that published the version."""
    a = approved_from_version(version_dir, wid)
    if a is not None:
        return a["spec"], f"{wid}/{ids.APPROVED}"
    import json
    cands = [from_run] if from_run else []
    cands += ids.session_dirs(project)
    for d in cands:
        try:
            st = json.loads((d / "state.json").read_text())
        except (OSError, ValueError):
            continue
        if st.get("workflow_id") != wid or (d != from_run and st.get("version_reused")):
            continue
        snaps = sorted((d / "history").glob("*-gate4-approve.json"))
        for snap in reversed(snaps):
            data = json.loads(snap.read_text())
            if data.get("workflow_id") == wid and data.get("spec"):
                return data["spec"], f"session {st.get('run_id')}, history/{snap.name}"
    raise ExecutionError(f"{wid} has no approved.json (it was published before versions carried one) and no "
                         f"session in {ids.sessions_root(project)} approved it; start from the session that did: "
                         "--start-at deploy --from-run <session_id>")


def build_faasr(s: dict, run) -> dict:
    """Write the FaaSr bundle of the approved version and its manifest; returns the execution record."""
    import cwl_faasr
    built = faasr_built(s, run)
    ex = new_execution(s, run, "faasr")
    cwl_faasr.write(built, ex["bundle_dir"])
    m = ids.write_manifest(ex["dir"], s["version_hash"], "faasr")
    return {**ex, "bundle_hash": m["bundle_hash"], "curate_version": m["curate_version"]}


def finish_pegasus(s: dict, ex: dict) -> dict:
    """After pegasus_deploy prepare wrote the folder (inputs copied in): the manifest."""
    m = ids.write_manifest(ex["dir"], s["version_hash"], "pegasus")
    return {**ex, "bundle_hash": m["bundle_hash"], "curate_version": m["curate_version"]}


def check(s: dict) -> str | None:
    """Deploy's check of an execution bundle: built from the approved version, unchanged since."""
    ex = s.get("execution") or {}
    if not ex.get("dir"):
        return "this run has no execution bundle (it is built when Gate 4 or \"Start this run?\" chooses a target)"
    try:
        ids.check_manifest(ex["dir"], s.get("version_hash") or "")
    except (ids.IdError, OSError) as e:
        return f"{e}; approve Gate 4 again to rebuild it"
    return None
