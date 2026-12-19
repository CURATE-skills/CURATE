"""A workflow version in the new catalog (catalog_store.py, step 13): what is stored, and the version rebuilt
from it. The version Gate 4 published in the project (workflows/<name>-v<N>/) is stored as

  workflow.yml, inputs.yml   byte for byte
  approved.json              the project's approved.json without the functions' code, plus "stored_from"
                             (the project, the session, when): what the version was approved with
  uses.json                  {"format": 1, "steps": [{"kind": "function", "step", "name", "version",
                             "code_hash", "spec_hash"}, ...]}: the catalog function version each step uses

so the code is kept once, in the functions. rebuild() puts the version back together (its functions/ from
each linked version's main.py, approved.json with the code again) and checks it: the same bytes as the
project's approved.json and the same version hash.

Kinds of step: only "function" now. Others may come later (a step that is a sub-workflow, a container
tool, code kept in approved.json); a kind this version does not know is refused, never skipped.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import function_hash
import ids
from catalog_store import DamagedVersion, Store, StoreError, project_key, where_from

USES_FORMAT = 1
KINDS = ("function",)


class NotStorable(Exception):
    """The session's version cannot be stored in the catalog (the reason is for the user)."""


def approved_bytes(approved: dict) -> bytes:
    """approved.json as ids.publish writes it."""
    return (json.dumps(approved, indent=2, sort_keys=True) + "\n").encode()


def code_files(workflow_yml: bytes) -> dict[str, str]:
    """{step: its code file in the version folder} from workflow.yml (hints curate:function code)."""
    import yaml
    doc = yaml.safe_load(workflow_yml.decode("utf-8")) or {}
    out = {}
    for step, body in (doc.get("steps") or {}).items():
        code = (((body or {}).get("hints") or {}).get("curate:function") or {}).get("code")
        if code:
            out[step] = code
    return out


def published(state: dict) -> dict:
    """The version Gate 4 published, read from the project and checked: {"name", "version", "workflow_id",
    "files": {workflow.yml, inputs.yml}, "approved", "code": {step: code}, "code_files": {step: path}}.
    NotStorable if there is none, or it cannot be stored as it is."""
    import execution as X
    wid = state.get("workflow_id")
    if not wid:
        raise NotStorable("no published version to store (Gate 4 approval publishes it)")
    name, version = ids.parse_workflow_id(wid)
    vdir = Path(state.get("version_dir") or "")
    if not (vdir / "workflow.yml").is_file():
        raise NotStorable(f"the version {wid} is missing ({vdir})")
    if ids.version_hash(vdir) != state.get("version_hash"):
        raise NotStorable(f"the version {wid} changed after it was published ({vdir})")
    try:
        approved = X.approved_from_version(vdir, wid)
    except X.ExecutionError as e:
        raise NotStorable(str(e)) from e
    if approved is None:
        raise NotStorable(f"{wid} was published before versions carried approved.json; it cannot be stored without "
                          "its code (the older layout still keeps it)")
    files = {"workflow.yml": (vdir / "workflow.yml").read_bytes()}
    if (vdir / "inputs.yml").is_file():
        files["inputs.yml"] = (vdir / "inputs.yml").read_bytes()
    paths = code_files(files["workflow.yml"])
    nodes = {n["name"]: n for n in approved["spec"].get("nodes") or []}
    if set(paths) != set(nodes):
        raise NotStorable(f"{wid}: the steps of workflow.yml ({', '.join(sorted(paths))}) are not those of its approved "
                          f"spec ({', '.join(sorted(nodes))})")
    extra = sorted(p.relative_to(vdir).as_posix() for p in vdir.rglob("*") if p.is_file()
                   and p.relative_to(vdir).parts[0] not in ids.VERSION_SKIP
                   and not ids.OS_METADATA.search(p.relative_to(vdir).as_posix())
                   and p.relative_to(vdir).as_posix() not in {*files, *paths.values()})
    if extra:
        raise NotStorable(f"{wid} has files the catalog does not keep: {', '.join(extra)}")
    code = {}
    for step, rel in paths.items():
        text = (vdir / rel).read_bytes()
        if text != (nodes[step].get("code") or "").encode("utf-8"):
            raise NotStorable(f"{wid}: {rel} is not the code its approved spec has for step {step}")
        code[step] = nodes[step]["code"]
    return {"name": name, "version": version, "workflow_id": wid, "files": files, "approved": approved,
            "code": code, "code_files": paths}


def uses(pub: dict, catalog_functions: dict) -> list[dict]:
    """uses.json's steps, in the spec's order, from the session's catalog_functions (what each step was saved as).
    NotStorable if a step was not saved as exactly its approved code and interface."""
    out = []
    for node in pub["approved"]["spec"]["nodes"]:
        step = node["name"]
        got = catalog_functions.get(step) or {}
        if not got:
            raise NotStorable(f"step {step} is not saved in the catalog as a function")
        if (got.get("code_hash"), got.get("spec_hash")) != (function_hash.code_hash(node.get("code") or ""),
                                                            function_hash.spec_hash(node)):
            raise NotStorable(f"step {step} was saved as {got.get('name')}@v{got.get('version')} with other code or "
                              "another interface than the published version has")
        out.append({"kind": "function", "step": step, "name": got["name"], "version": got["version"],
                    "code_hash": got["code_hash"], "spec_hash": got["spec_hash"]})
    return out


def without_code(approved: dict) -> dict:
    spec = {**approved["spec"], "nodes": [{k: v for k, v in n.items() if k != "code"} for n in approved["spec"]["nodes"]]}
    return {**approved, "spec": spec}


def files_to_store(pub: dict, steps: list[dict], project, session: str | None) -> dict[str, bytes]:
    stored_from = {"project": project_key(project) if project else None, "session": session,
                   "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    return {**pub["files"], "approved.json": approved_bytes({**without_code(pub["approved"]), "stored_from": stored_from}),
            "uses.json": (json.dumps({"format": USES_FORMAT, "steps": steps}, indent=2) + "\n").encode()}


def rebuild(store: Store, name: str, version: int, dest) -> Path:
    """Put workflow `name` v`version` back together in the new folder `dest`, as the project published it:
    workflow.yml, inputs.yml, functions/ (each step's linked main.py) and approved.json with the code. Checked:
    each function version (its hashes and the ones uses.json recorded), the spec (spec_sha256), the content
    hash and inputs.yml. StoreError (DamagedVersion, LinkProblem) if anything does not match."""
    from execution import spec_sha256
    got = store.get_workflow(name, version)
    where = f"workflow {name} v{version}"
    if got["uses"].get("format") != USES_FORMAT:
        raise DamagedVersion(f"{where}: uses.json is format {got['uses'].get('format')!r}; this version of CURATE reads "
                             f"format {USES_FORMAT}")
    steps = got["uses"].get("steps") or []
    unknown = sorted({str(u.get("kind")) for u in steps} - set(KINDS))
    if unknown:
        raise DamagedVersion(f"{where} has steps of a kind this version of CURATE does not know: {', '.join(unknown)}")
    store.check_uses(steps)
    paths = code_files(got["files"]["workflow.yml"])
    approved = {k: v for k, v in got["approved"].items() if k != "stored_from"}
    by_step = {u["step"]: u for u in steps}
    nodes = []
    code: dict[str, str] = {}
    for n in approved["spec"]["nodes"]:
        u = by_step.get(n["name"])
        if u is None or n["name"] not in paths:
            raise DamagedVersion(f"{where}: step {n['name']} has no function in uses.json or no code file in workflow.yml")
        code[n["name"]] = store.get_function(u["name"], u["version"])["code"]
        nodes.append({**n, "code": code[n["name"]]})
    approved["spec"] = {**approved["spec"], "nodes": nodes}
    if spec_sha256(approved["spec"]) != approved.get("spec_sha256"):
        raise DamagedVersion(f"{where}: the spec rebuilt from its functions is not the approved one (spec_sha256)")
    dest = Path(dest)
    dest.mkdir(parents=True)
    for f in ("workflow.yml", "inputs.yml"):
        if f in got["files"]:
            (dest / f).write_bytes(got["files"][f])
    for step, rel in paths.items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_bytes(code[step].encode("utf-8"))
    (dest / ids.APPROVED).write_bytes(approved_bytes(approved))
    if ids.draft_content_hash(dest) != approved.get("content_hash"):
        raise DamagedVersion(f"{where}: the rebuilt version does not have its content hash")
    if "inputs_sha256" in approved and approved["inputs_sha256"] != ids.inputs_sha256(dest):
        raise DamagedVersion(f"{where}: inputs.yml is not the one it was approved with")
    return dest


def plan(store: Store, state: dict, pub: dict, code_hashes: dict[str, str], project=None) -> dict:
    """Would the version be saved, or is it already there, or refused because another is (or another project
    holds its number)? Writes nothing. `code_hashes`: {step: code hash} of the published code."""
    try:
        there = store.workflow_versions(pub["name"])
        held = store.workflow_reservations(pub["name"]).get(pub["version"])
    except StoreError as e:
        return {"status": "refused", "reason": str(e)}
    if pub["version"] not in there:
        if held is not None and (project is None or held.get("project") != project_key(project)):
            from catalog_store import held_by
            return {"status": "refused", "reason": f"{pub['workflow_id']} is reserved in the catalog {held_by(held)}"}
        return {"status": "save", "seen": store.seen_workflow(pub["name"])}
    try:
        old = store.get_workflow(pub["name"], pub["version"])
    except StoreError as e:
        return {"status": "refused", "reason": str(e)}
    mine = [(n["name"], "function", code_hashes[n["name"]]) for n in pub["approved"]["spec"]["nodes"]]
    theirs = [(u.get("step"), u.get("kind"), u.get("code_hash")) for u in old["uses"].get("steps") or []]
    if all(old["files"].get(f) == pub["files"].get(f) for f in ("workflow.yml", "inputs.yml")) and mine == theirs:
        return {"status": "same", "seen": store.seen_workflow(pub["name"]), "from": where_from(old["approved"])}
    return {"status": "refused", "reason": f"{pub['workflow_id']} is already in the catalog {where_from(old['approved'])} "
                                           "with other content; a version is never overwritten"}
