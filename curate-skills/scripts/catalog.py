# /// script
# requires-python = "==3.13.*"
# dependencies = ["pydantic==2.11.7", "cwl-utils==0.47", "pyyaml==6.0.2"]
# ///
# Copyright (c) 2026 Nolan Cutler. MIT License; see NOTICE.
# Derived from CURATE-prototype src/faasr_agents/catalog/store.py,
# src/faasr_agents/catalog/workflow_store.py and src/faasr_agents/orchestrator.py
# (_do_save) (commit 3fd5c16092ddf97a28bc3b83088e23e7f1b0f140). See scripts/VENDORED.md.
"""CURATE module catalog, the older layout: Gate 5's save into it, until it is removed (step 13, commit 11).
The catalog commands (where, init, list, show, search, label, doctor) are catalog_cmd.py, on the new
catalog; they never read this layout.

Catalog dir, first match wins:
  --catalog-dir  >  run's pinned state.catalog_dir (--run)  >  $CURATE_CATALOG_DIR
  >  --config-catalog-dir (plugin setting)  >  ~/.curate/catalog
Layout: <dir>/functions/<uuid>.json and <dir>/workflows/<uuid>.json.

Usage (prints JSON {"ok": ...}; exit 0 ok, 1 check failed, 2 bad input):
  catalog.py save-functions (--run DIR [--only-verified] | --spec FILE) [--dry-run]
  catalog.py save-workflow  (--run DIR | --spec FILE) [--dry-run] [--workflow-id ID]
                            (with --run: the version Gate 4 published, from the run's state)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import shutil
import uuid
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

from plain_contract import is_plain
from curate_models import (
    CATALOG_EXCLUDED_SPEC_FIELDS,
    CatalogEntry,
    WorkflowEntry,
    WorkflowSpec,
)

DEFAULT_CATALOG_DIR = Path.home() / ".curate" / "catalog"
VERIFIED_STATUSES = {"passed", "reused"}


class InputError(Exception):
    pass


# ── catalog dir resolution ───────────────────────────────────────────────────

def _usable(value: Optional[str]) -> bool:
    # a flag, the environment or the run's pinned value (the plugin setting: settings.plugin_value)
    return bool(value and value.strip() and "${" not in value)


def resolve_catalog_dir(catalog_dir: Optional[str] = None, session: Optional[str] = None,
                        config_dir: Optional[str] = None) -> tuple[Path, str]:
    if _usable(catalog_dir):
        return Path(catalog_dir).expanduser().resolve(), "--catalog-dir"
    if session:
        state_path = Path(session) / "state.json"
        if state_path.exists():
            pinned = json.loads(state_path.read_text()).get("catalog_dir")
            if _usable(pinned):
                return Path(pinned).expanduser().resolve(), "run state"
    env = os.environ.get("CURATE_CATALOG_DIR")
    if _usable(env):
        return Path(env).expanduser().resolve(), "CURATE_CATALOG_DIR"
    import settings
    cfg = settings.plugin_value(config_dir, "catalog_dir")
    if cfg:
        return Path(cfg).expanduser().resolve(), "plugin setting"
    return DEFAULT_CATALOG_DIR, settings.NOT_FILLED if (config_dir or "").strip() else "default"


# ── loading (from catalog/store.py, workflow_store.py) ───────────────────────

def _load_entry_file(p: Path):
    """Parse one catalog or workflow entry file; None if it isn't one."""
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if "workflow_spec" in data:
        try:
            return WorkflowEntry.model_validate(data)
        except ValidationError:
            return None
    if "function_spec" in data:
        # Recover code from a companion .py if the JSON has none (original's migration path).
        if not data["function_spec"].get("code"):
            py_file = p.with_suffix(".py")
            if py_file.exists():
                lines = py_file.read_text().splitlines()
                start = next((i for i, l in enumerate(lines) if not l.startswith("#")), 0)
                data["function_spec"]["code"] = "\n".join(lines[start:]).strip()
        try:
            return CatalogEntry.model_validate(data)
        except ValidationError:
            return None
    return None


class Catalog:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.fn_dir = self.root / "functions"
        self.wf_dir = self.root / "workflows"
        self.functions: dict[str, CatalogEntry] = {}
        self.workflows: dict[str, WorkflowEntry] = {}
        for d, store, kind in ((self.fn_dir, self.functions, CatalogEntry),
                               (self.wf_dir, self.workflows, WorkflowEntry)):
            if d.is_dir():
                for p in sorted(d.glob("*.json")):
                    e = _load_entry_file(p)
                    if isinstance(e, kind):
                        store[e.id] = e

    def init(self) -> None:
        self.fn_dir.mkdir(parents=True, exist_ok=True)
        self.wf_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(text)
        tmp.replace(path)

    def save_function(self, entry: CatalogEntry) -> None:
        self.functions[entry.id] = entry
        self._write(self.fn_dir / f"{entry.id}.json", entry.model_dump_json(
            indent=2, exclude={"function_spec": CATALOG_EXCLUDED_SPEC_FIELDS}))

    def save_workflow(self, entry: WorkflowEntry) -> None:
        self.workflows[entry.id] = entry
        self._write(self.wf_dir / f"{entry.workflow_id or entry.id}.json", entry.model_dump_json(
            indent=2, exclude={"workflow_spec": {"nodes": {"__all__": CATALOG_EXCLUDED_SPEC_FIELDS}}}))

    def workflow_by_name(self, name: str) -> Optional[WorkflowEntry]:
        """The latest version of the workflow with this spec name (an older entry without an ID last)."""
        hits = [e for e in self.workflows.values() if e.workflow_spec.name == name]
        return max(hits, key=lambda e: e.version or 0, default=None)


# ── search query (from agents/fca.py) ────────────────────────────────────────

def node_query(node) -> str:
    """Query for one workflow node, as built in agents/fca.py."""
    name_tokens = node.name.replace("_", " ")
    return (f"{name_tokens} {node.description} {' '.join(i.name for i in node.inputs)} "
            f"{' '.join(o.name for o in node.outputs)}")


# ── save (from orchestrator.py _do_save) ─────────────────────────────────────

def load_run(session: Optional[str], spec_file: Optional[str]) -> tuple[WorkflowSpec, dict]:
    if spec_file:
        data, state = json.loads(Path(spec_file).read_text()), {}
    elif session:
        state = _run_state(session)
        data = state.get("spec")
        if not data:
            raise InputError(f"{session}/state.json has no 'spec' yet")
    else:
        raise InputError("pass --run DIR or --spec FILE")
    try:
        return WorkflowSpec.model_validate(data), state
    except ValidationError as e:
        raise InputError(f"invalid WorkflowSpec:\n{e}") from e


def save_functions(cat: Catalog, spec: WorkflowSpec, state: dict, only_verified: bool,
                   dry_run: bool = False) -> dict:
    stored, skipped = [], []
    mga = state.get("mga") or {}
    existing_codes = {e.function_spec.code.strip() for e in cat.functions.values()
                      if e.function_spec.code}
    for node in spec.nodes:
        if not node.code:
            skipped.append({"name": node.name, "reason": "no code"})
            continue
        if only_verified and (mga.get(node.name) or {}).get("status") not in VERIFIED_STATUSES:
            skipped.append({"name": node.name, "reason": "not verified"})
            continue
        if not is_plain(node.code):
            skipped.append({"name": node.name, "reason": "not a plain function (older FaaSr style): "
                                                          "only plain main(inputs, outputs, params) code is stored"})
            continue
        # Only new/adapted implementations enter this older layout. A verbatim reuse
        # came from the new catalog layout and is not copied here; byte-identical
        # code (cached copies, re-saves) is skipped.
        if node.source == "catalog":
            skipped.append({"name": node.name, "reason": "reused from the catalog: not copied into the older layout"})
            continue
        if node.code.strip() in existing_codes:
            skipped.append({"name": node.name, "reason": "already in catalog"})
            continue
        entry = CatalogEntry(
            id=str(uuid.uuid4()),
            function_spec=node,
            keywords=node.name.split("_") + node.description.lower().split()[:5],
            provenance=f"workflow:{spec.name}",
        )
        if not dry_run:
            cat.save_function(entry)
        stored.append({"name": node.name, "id": None if dry_run else entry.id,
                       "keywords": entry.keywords})
        existing_codes.add(node.code.strip())
    return {"ok": True, "dry_run": dry_run, "stored": stored, "skipped": skipped}


def _content_hash(spec: WorkflowSpec) -> Optional[str]:
    try:
        import spec_cwl
        built = spec_cwl.build(spec)
        return spec_cwl.content_hash(built["workflow"], built["functions"])
    except Exception:  # noqa: BLE001 — a spec CWL cannot express is still stored, without a hash
        return None


def _store_version_folder(cat: Catalog, wid: str, version_dir) -> Optional[str]:
    """<catalog>/versions/<workflow-id>/: the published folder (workflow.yml, inputs.yml,
    functions/; never runs/), so another project can use this exact version."""
    if not version_dir or not (Path(version_dir) / "workflow.yml").is_file():
        return None
    dest = cat.root / "versions" / wid
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = Path(version_dir)
        shutil.copytree(src, dest, ignore=lambda d, names: ["runs"] if Path(d) == src else [])
    return str(dest)


def version_source(cat: Catalog, wid: str, tmp: Path) -> Optional[Path]:
    """The catalog's folder of a version; for an entry saved without one, the folder rebuilt from its
    spec (spec_cwl) into `tmp` (the caller checks it against the entry's content hash)."""
    stored = cat.root / "versions" / wid
    if (stored / "workflow.yml").is_file():
        return stored
    entry = next((e for e in cat.workflows.values() if e.workflow_id == wid), None)
    if entry is None:
        return None
    import spec_cwl
    try:
        return spec_cwl.write(spec_cwl.build(entry.workflow_spec), tmp / wid)
    except Exception:  # noqa: BLE001 — a spec CWL cannot express has no folder
        return None


def save_workflow(cat: Catalog, spec: WorkflowSpec, dry_run: bool = False, workflow_id: Optional[str] = None,
                  content_hash: Optional[str] = None, version_dir=None) -> dict:
    """Store the version Gate 4 published (`workflow_id`, <name>-v<N>, from the session's state), so the
    catalog entry and the version folder always have the same ID and version: the catalog never
    numbers a workflow itself, and a version is never updated in place. The duplicate question was
    answered at Gate 4; a version already in the catalog (the same content) is not stored twice."""
    import ids
    old_style = [n.name for n in spec.nodes if n.code and not is_plain(n.code)]
    if old_style:
        return {"ok": False, "error": f"not saved: step(s) {', '.join(old_style)} are not plain functions "
                                      "(older FaaSr style); only plain workflows are stored"}
    if not workflow_id:
        if dry_run:
            return {"ok": True, "dry_run": True, "workflow_id": None, "version": None, "duplicates": [],
                    "note": "no version is published yet (Gate 4 publishes it)"}
        return {"ok": False, "error": "this session has no published workflow version (Gate 4 approval publishes it; "
                                      "runs approved before versions existed need Gate 4 approved again)"}
    name, version = ids.parse_workflow_id(workflow_id)
    ch = content_hash or _content_hash(spec)
    there = next((e for e in cat.workflows.values() if e.workflow_id == workflow_id), None)
    result = {"workflow_id": workflow_id, "version": version, "content_hash": ch,
              "duplicates": sorted(e.workflow_id or e.id for e in cat.workflows.values()
                                   if ch and e.content_hash == ch and e.workflow_id != workflow_id)}
    if there is not None:
        if ch and there.content_hash == ch:
            if not dry_run:
                _store_version_folder(cat, workflow_id, version_dir)
            return {"ok": True, "dry_run": dry_run, "stored": False, "already_in_catalog": True, **result}
        return {"ok": False, **result,
                "error": f"{workflow_id} is already in the catalog with other content; a version is never updated"}
    if dry_run:
        return {"ok": True, "dry_run": True, **result}
    entry = WorkflowEntry(
        id=str(uuid.uuid4()), workflow_spec=spec, workflow_id=workflow_id, version=version, content_hash=ch,
        keywords=spec.name.replace("-", " ").split() + spec.description.lower().split()[:5],
        provenance="user request", usage_count=0)
    cat.save_workflow(entry)
    folder = _store_version_folder(cat, workflow_id, version_dir)
    return {"ok": True, "stored": True, "id": entry.id, "version_folder": folder, **result}


# ── import / export ──────────────────────────────────────────────────────────

def deployed_run_problem(state: dict) -> Optional[str]:
    """A deployed run is saved only after its monitor result is success, or success with an
    unconfirmed match that the user accepted at Gate 5. A Pegasus run needs success."""
    if state.get("deploy_choice") == "pegasus" and state.get("pegasus"):
        result = (state.get("monitor") or {}).get("result")
        return None if result == "success" else (
            f"the Pegasus run has not been confirmed to work (monitor result {result or 'none'}); nothing is saved")
    if state.get("deploy_choice") != "yes" or not state.get("deploy"):
        return None
    mon = state.get("monitor") or {}
    if mon.get("result") == "success":
        return None
    if mon.get("result") == "success_unconfirmed":
        return None if mon.get("accepted") else (
            "the deployed run's Actions runs were matched by time only; the user has to accept that at "
            "Gate 5 (monitor.py accept-unconfirmed) before anything is saved")
    return (f"the deployed run has not been confirmed to work (monitor result {mon.get('result') or 'none'}); "
            "nothing is saved")


# ── CLI ──────────────────────────────────────────────────────────────────────

def _run_state(session) -> dict:
    """The run's state; a session's with its current execution's records (runstate.load)."""
    import runstate
    return runstate.load(session)


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--catalog-dir")
    common.add_argument("--config-catalog-dir", help="plugin setting value; empty = unset")
    import runstate
    runstate.add_session_flag(common)

    p = argparse.ArgumentParser(prog="catalog.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("save-functions", parents=[common])
    sp.add_argument("--spec")
    sp.add_argument("--only-verified", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("save-workflow", parents=[common])
    sp.add_argument("--spec")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--workflow-id", help="the version Gate 4 published (<name>-v<N>); default: the session's")
    args = p.parse_args(argv)
    import runstate  # --session: an id, <workflow-id>/<run-id> or a folder
    if runstate.resolve_args(args, "session"):
        return 2

    try:
        root, source = resolve_catalog_dir(args.catalog_dir, args.session, args.config_catalog_dir)
        result = run_command(args, root)
        result.setdefault("catalog_dir", str(root))
        result.setdefault("catalog_dir_source", source)
    except (InputError, OSError, json.JSONDecodeError) as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def run_command(args, root: Path) -> dict:
    cat = Catalog(root)
    cmd = args.cmd
    if cmd in ("save-functions", "save-workflow") and args.session and _run_state(args.session).get("kind") == "execution":
        raise InputError("this is a run (an execution): it deployed a version that the session which approved it published "
                         "(and saved); nothing is saved from it")
    if cmd in ("save-functions", "save-workflow") and args.session and not args.dry_run:
        problem = deployed_run_problem(_run_state(args.session))
        if problem:
            raise InputError(problem)
    if cmd == "save-functions":
        if args.only_verified and not args.session:
            raise InputError("--only-verified needs --run (stub-test status lives in state.json)")
        spec, state = load_run(args.session, args.spec)
        return save_functions(cat, spec, state, args.only_verified, args.dry_run)
    if cmd == "save-workflow":
        spec, state = load_run(args.session, args.spec)
        state = state or {}
        return save_workflow(cat, spec, args.dry_run, args.workflow_id or state.get("workflow_id"),
                             state.get("workflow_content_hash"), state.get("version_dir"))
    raise InputError(f"unknown command {cmd}")


if __name__ == "__main__":
    sys.exit(main())
