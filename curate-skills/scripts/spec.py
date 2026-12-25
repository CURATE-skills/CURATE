# /// script
# requires-python = "==3.13.*"
# dependencies = ["pydantic==2.11.7", "rank-bm25==0.2.2", "boto3==1.37.11", "cwl-utils==0.47", "pyyaml==6.0.2", "pegasus-wms.api==5.1.3"]
# ///
# Copyright (c) 2026 Nolan Cutler. MIT License; see NOTICE.
# Partly derived from CURATE-prototype src/faasr_agents/agents/wca.py,
# agents/fca.py and faasr/context_dir.py (commit 3fd5c16092ddf97a28bc3b83088e23e7f1b0f140):
# the functions marked in their section headers are adapted copies. The rest is
# new code for curate-skills. See scripts/VENDORED.md ("Ported and new code").
"""Run state and workflow-spec operations for the /curate gate loop.

State lives in <project>/.curate/runs/<run_id>/state.json. Claude writes
work/skeleton.json, work/candidates.json and work/resolved.json; this script
validates and merges them. Every command prints JSON {"ok": ...};
exit 0 ok, 1 check failed / needs attention, 2 bad input.

  spec.py init --request-file F [--user-model P]... [--context-file P]...
               [--catalog-dir D] [--config-catalog-dir D]
               [--mga-retries N] [--config-mga-retries N]
               [--project-dir D]
  spec.py runs [--project-dir D]
  spec.py preflight
  spec.py status          --run R
  spec.py prompt-context  --run R --stage skeleton|mca|resolve [--k 5]
  spec.py skeleton        --run R --json work/skeleton.json
  spec.py apply-candidates --run R --json work/candidates.json
  spec.py merge-resolved  --run R --json work/resolved.json
  spec.py check           --run R
  spec.py toposort        --run R
  spec.py approve         --run R --gate 1|2|3|4
  spec.py directive       --run R --gate 1|2|3|4|emit --text T [--structural true|false]
  spec.py set-cap         --run R --max N
  spec.py set-stage       --run R --stage S        (low level: stop, tests)
  spec.py import          --stage S --from FILE [--candidates F] [--functions DIR]
                          [--existing-code keep|rewrite|ignore] [--review] [init flags]
  spec.py start           --at S (--from-run ID | --from-bundle DIR | --from-file F | --sketch-file F)
                          [--existing-code …] [--dry-run] [init flags]   (new run; source untouched)
  spec.py next            --run R
  spec.py require         --run R --stage S
  spec.py begin           --run R --stage S [--rewind --confirmed]
  spec.py end             --run R --stage generate
  spec.py show            --run R --gate 1|2|3|4
  spec.py summary         --run R
"""
from __future__ import annotations

import argparse
import ast
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sys
import textwrap
from collections import deque
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "curate_ir"))
import catalog as catalog_mod
import catalog_reuse
import function_hash
import catalog_store
from cwl import base as BASE  # noqa: E402  (the workflow's base image)
from curate_models import (
    ContextFile,
    DataFlowEdge,
    DateRange,
    FunctionSpec,
    IOSpec,
    UserModel,
    WorkflowEdge,
    WorkflowSpec,
    clean_dependencies,
)
from emit import external_inputs
from plain_contract import is_plain
import runstate
from runstate import node_basis, obj_hash, spec_hash

SCHEMA_VERSION = 2
DEFAULT_MGA_RETRIES = 3
REUSE_SEARCH_MODES = ("wide", "keywords")  # catalog_search.MODES
DEFAULT_REUSE_SEARCH = "wide"
DEFAULT_STUBTEST_MODE = "strict"
STUBTEST_MODES = ("strict", "parity")
DEFAULT_MAX_ITERATIONS = 5
STAGES = ("skeleton", "gate1", "reuse", "resolve", "gate2", "generate", "gate3",
          "emit", "gate4", "deploy", "monitor", "finalize", "done", "stopped")
# Stage skills, in pipeline order, with the run `stage` values each one owns.
PIPELINE = (
    ("skeleton", ("skeleton", "gate1"), "curate-skeleton"),
    ("reuse", ("reuse",), "curate-reuse"),
    ("resolve", ("resolve", "gate2"), "curate-resolve"),
    ("generate", ("generate", "gate3"), "curate-generate"),
    ("emit", ("emit", "gate4"), "curate-emit"),
    ("deploy", ("deploy",), "curate-deploy"),
    ("monitor", ("monitor",), "curate-monitor"),
    ("finalize", ("finalize",), "wda-finalize"),
)
STAGE_NAMES = tuple(p[0] for p in PIPELINE)
PLUGIN = "curate-skills"
FINAL_MGA = {"passed", "failed", "external_only", "reused", "reused_failed"}
SOURCE_TAGS = {"catalog": "[catalog]", "adapt": "[adapt]", "cached": "[cached]",
               "user_provided": "[User Provided Model]", "new": "[new]"}


class InputError(Exception):
    pass


class NeedsChoice(InputError):
    """A decision only the user can make; the caller should ask, then rerun with it."""

    def __init__(self, message: str, choice: str, options: dict, **extra):
        super().__init__(message)
        self.details = {"needs_choice": choice, "options": options, **extra}


EXISTING_CODE_OPTIONS = {
    "keep": "Keep your code as it is: each function is only stub-tested; no subagents run.",
    "rewrite": "Rewrite: a subagent regenerates each function, starting from your code.",
    "ignore": "Ignore: drop your code and generate every function from scratch.",
}


# ── state I/O ────────────────────────────────────────────────────────────────

def load_state(session: str | Path) -> dict:
    path = Path(session) / "state.json"
    if not path.exists():
        raise InputError(f"{path} not found — is --run a session (or run) folder or id?")
    state = runstate.load(session)  # a session's current execution records included
    if state.get("schema_version", 1) < SCHEMA_VERSION:
        raise InputError(f"{path} was made by curate-skills v1 (schema_version "
                         f"{state.get('schema_version', 1)}); continue it with the v1 plugin "
                         "(the curate-v1 worktree), or start a new run")
    return state


def save_state(session: str | Path, state: dict) -> None:
    runstate.save(session, state)


def spec_of(data: Optional[dict]) -> Optional[WorkflowSpec]:
    return WorkflowSpec.model_validate(data) if data else None


def dump(spec: Optional[WorkflowSpec]) -> Optional[dict]:
    return json.loads(spec.model_dump_json()) if spec is not None else None


def read_json_file(path: str) -> object:
    p = Path(path)
    if not p.exists():
        raise InputError(f"{p} not found")
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        raise InputError(f"{p} is not valid JSON: {e}") from e


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def snapshot_history(session: Path, state: dict, label: str) -> None:
    hist = session / "history"
    hist.mkdir(exist_ok=True)
    n = len(list(hist.glob("*.json"))) + 1
    (hist / f"{n:03d}-{label}.json").write_text(json.dumps(state, indent=2) + "\n")


# ── settings resolution (flag > env > plugin setting > default) ─────────────

def resolve_setting(flag, env_var: str, config, default, cast):
    """flag > env_var > plugin setting > default (settings.resolve; a placeholder the skill passed
    unfilled is not a value)."""
    import settings
    key = next((k for k, v in settings.ENV.items() if v == env_var), env_var)
    try:
        return settings.resolve(flag, key, config, default, cast, env_var=env_var)
    except ValueError as e:
        raise InputError(str(e)) from e


def _retries(v: str) -> int:
    n = int(v)
    if n < 0:
        raise ValueError("must be >= 0")
    return n


def _search_mode(v: str) -> str:
    v = v.strip().lower()
    if v not in REUSE_SEARCH_MODES:
        raise ValueError(f"must be one of {', '.join(REUSE_SEARCH_MODES)}")
    return v


def reuse_search(flag, config) -> tuple[str, str]:
    """How reuse searches the catalog: wide (default) or keywords. Pinned in the session at init."""
    return resolve_setting(flag, "CURATE_REUSE_SEARCH", config, DEFAULT_REUSE_SEARCH, _search_mode)


def reuse_search_of(s: dict) -> str:
    """The session's search mode; sessions from before the setting search wide."""
    return s.get("reuse_search") or DEFAULT_REUSE_SEARCH


def reuse_store(s: dict) -> "catalog_store.Store":
    return catalog_store.Store(Path(s["catalog_dir"]).expanduser())


def stubtest_mode() -> tuple[str, str]:
    """strict, unless a developer sets CURATE_STUBTEST_MODE=parity (the original CURATE's
    behaviour, kept for comparisons). Not a user setting: no flag, no plugin setting."""
    try:
        return resolve_setting(None, "CURATE_STUBTEST_MODE", None, DEFAULT_STUBTEST_MODE, _mode)
    except InputError as e:
        raise InputError(f"CURATE_STUBTEST_MODE: {e}") from e


def shown_settings(settings: dict) -> dict:
    """The settings to tell the user: the stub-test mode only when it is not the default."""
    return {k: v for k, v in settings.items()
            if k != "stubtest_mode" or v.get("value") != DEFAULT_STUBTEST_MODE}


def _mode(v: str) -> str:
    if v not in STUBTEST_MODES:
        raise ValueError(f"must be one of {STUBTEST_MODES}")
    return v


# ── init / runs ──────────────────────────────────────────────────────────────

def _snake(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", name).strip("_").lower()
    if not s or s[0].isdigit():
        s = "fn_" + s
    return s


def _module_doc(path: Path) -> str:
    try:
        return (ast.get_docstring(ast.parse(path.read_text())) or "").strip()
    except (SyntaxError, OSError, UnicodeDecodeError):
        return ""


def cmd_init(args) -> dict:
    request = Path(args.request_file).read_text().strip() if args.request_file else ""
    if not request:
        raise InputError("the request file is empty")
    _, _, out = _new_run(args, request)
    return out


def _new_run(args, request: str, run_id_hint: str = "") -> tuple[Path, dict, dict]:
    """Create a run directory and its initial state (shared by init and import)."""
    project = Path(args.project_dir or ".").resolve()

    user_models = []
    for raw in args.user_model or []:
        p = Path(raw).expanduser().resolve()
        if not p.is_file() or p.suffix != ".py":
            raise InputError(f"user model {raw} must be an existing .py file")
        user_models.append(UserModel(name=_snake(p.stem), path=str(p), description=_module_doc(p)))
    names = [m.name for m in user_models]
    if len(set(names)) != len(names):
        raise InputError(f"user models need distinct file names, got {names}")
    context_files = []
    for raw in args.context_file or []:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise InputError(f"context file {raw} not found")
        context_files.append(ContextFile(name=p.name, path=str(p)))

    catalog_dir, catalog_source = catalog_store.resolve_catalog_dir(
        args.catalog_dir, None, args.config_catalog_dir)
    retries, retries_source = resolve_setting(
        args.mga_retries, "CURATE_MGA_RETRIES", args.config_mga_retries, DEFAULT_MGA_RETRIES, _retries)
    mode, mode_source = stubtest_mode()
    search, search_source = reuse_search(getattr(args, "reuse_search", None), getattr(args, "config_reuse_search", None))

    import ids  # run IDs are YYYYMMDD-HHMMSS-<4 hex> (CWL IR brief, "Workflow and run IDs")
    run_id = ids.new_run_id()
    while ids.session_dir(project, run_id) or (ids.sessions_root(project) / run_id).exists():
        run_id = ids.new_run_id()
    session = ids.sessions_root(project) / run_id
    (session / "work").mkdir(parents=True)

    state = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "created": _now(),
        "project_dir": str(project),
        "run_dir": str(session),
        "catalog_dir": str(catalog_dir),
        "mga_max_retries": retries,
        "stubtest_mode": mode,
        "reuse_search": search,
        "user_request": request,
        "user_models": [m.model_dump() for m in user_models],
        "context_files": [c.model_dump() for c in context_files],
        "stage": "skeleton",
        "iteration": 0,
        "max_iterations": DEFAULT_MAX_ITERATIONS,
        "revision_directives": [],
        "feedback": None,
        "code_feedback": None,
        "structural_change": None,
        "skeleton_draft": None,
        "spec": None,
        "prior_spec": None,
        "spec_is_seed": None,
        "enriched_spec": None,
        "enriched_basis": None,
        "spec_basis": None,
        "candidates": [],
        "repairs": [],
        "mga": {},
        "validation": None,
        "draft_dir": None,
        "workflow_name": None,
        "workflow_lineage": None,
        "history": [],
        "stopped_from": None,
        "begun": None,
    }
    save_state(session, state)
    # "session"/"session_id"; "run"/"run_id" are their old names, kept for old callers
    return session, state, {"ok": True, "session": str(session), "session_id": run_id, "run": str(session), "run_id": run_id,
            "settings": shown_settings({
                "catalog_dir": {"value": str(catalog_dir), "source": catalog_source},
                "mga_max_retries": {"value": retries, "source": retries_source},
                "reuse_search": {"value": search, "source": search_source},
                "stubtest_mode": {"value": mode, "source": mode_source}}),
            "user_models": [m.name for m in user_models],
            "context_files": [c.name for c in context_files]}


FOREGROUND_VAR = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"


def cmd_preflight(args) -> dict:
    """Generation needs curate-mga subagents to run in the foreground.

    In interactive sessions Claude Code runs subagents in the background unless
    CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1, and an idle session does not resume
    on the completion notice. Scripts inherit Claude Code's environment, so the
    variable is visible here exactly when the session has it.
    """
    value = os.environ.get(FOREGROUND_VAR)
    ok = value == "1"
    out = {"ok": ok, FOREGROUND_VAR: value}
    if not ok:
        out["error"] = preflight_error()
    return out


def preflight_error() -> str:
    return (f"{FOREGROUND_VAR} is not set to 1 in this Claude Code session, so curate-mga "
            "subagents would run in the background and the session would stall after each "
            "one. Quit and relaunch with the `curate` shell alias, which sets it: "
            f"alias curate='{FOREGROUND_VAR}=1 claude --plugin-dir <path to curate-skills>' "
            "(see the plugin README). Then resume with /curate --resume <run_id>.")


def cmd_runs(args) -> dict:
    """This project's /curate sessions (.curate/sessions/, and .curate/runs/ from before) and its runs
    (executions: workflows/<workflow-id>/runs/<run-id>/, and .curate/workflows/ from before)."""
    import ids
    project = Path(args.project_dir or ".").resolve()
    sessions = []
    for d in ids.session_dirs(project):
        try:
            s = json.loads((d / "state.json").read_text())
        except (OSError, ValueError):
            continue
        sessions.append({"session": str(d), "session_id": s.get("run_id"), "stage": s.get("stage"),
                         "iteration": s.get("iteration"),
                         "workflow": (s.get("spec") or (s.get("skeleton_draft") or {}).get("spec") or {}).get("name"),
                         "request": (s.get("user_request") or "")[:80],
                         # its current run, if that run keeps its own state; a session from before holds
                         # its run's records itself, and run commands name it by its session id
                         "run": runstate.current_run(s),
                         "deploy": None if runstate.current_run(s) else _faasr_deploy(s, s.get("run_id"))})
    runs = []
    for d in ids.execution_dirs(project):
        try:
            s = json.loads((d / "state.json").read_text())
        except (OSError, ValueError):
            continue
        ses = (s.get("session") or {}).get("session_id")
        runs.append({"run": str(d), "reference": s.get("reference"), "run_id": s.get("run_id"),
                     "workflow_id": s.get("workflow_id"), "target": (s.get("execution") or {}).get("target"),
                     "session": ses, "stage": s.get("stage") if not ses else f"(through session {ses})",
                     "result": (s.get("monitor") or {}).get("result"),
                     "deploy": _faasr_deploy(s, s.get("reference") or s.get("run_id"))})
    return {"ok": True, "sessions": sessions, "runs": runs}


def _faasr_deploy(s: dict, ref: str | None) -> dict | None:
    """A run's FaaSr deployment, for listings: its name, whether it was invoked, when it was torn down
    (None if not), and the --run that deploy.py teardown takes for it (None once torn down). None
    when the run has no FaaSr deploy step done (a Pegasus run, or one that never deployed)."""
    dep = s.get("deploy") or {}
    steps = dep.get("steps") or {}
    if not any((steps.get(x) or {}).get("ok") for x in ("publish", "upload", "register", "invoke")):
        return None
    gone = (dep.get("teardown") or {}).get("ts")
    return {"name": dep.get("deploy_name"), "invoked": bool((steps.get("invoke") or {}).get("ok")),
            "torn_down": gone, "teardown_run": None if gone else ref}


def _need_stage(s: dict) -> None:
    """A run opened by a session has no stages of its own (the session has them). It is named on its own
    when that session is not here (the run was copied from another project) or went on to another run."""
    if runstate.is_execution(s) and "stage" not in s:
        ref, sid = s.get("reference"), (s.get("session") or {}).get("session_id")
        raise InputError(f"run {ref} has no stages of its own: it belongs to session {sid}, which is not in this project "
                         "(was the run copied here?) or now uses another run. `monitor.py status --run "
                         f"{ref}` shows its result; to run the version again: /{PLUGIN}:curate --start-at deploy "
                         f"--workflow {s.get('workflow_id')}")


def cmd_status(args) -> dict:
    s = load_state(args.session)
    _need_stage(s)
    spec = spec_of(s.get("spec"))
    return {"ok": True, "run_id": s["run_id"], "kind": "execution" if runstate.is_execution(s) else "generation",
            "reference": s.get("reference") or (s.get("execution") or {}).get("reference"),
            "stage": s["stage"], "iteration": s.get("iteration"),
            "max_iterations": s.get("max_iterations"), "catalog_dir": s.get("catalog_dir"),
            "mga_max_retries": s.get("mga_max_retries"), "stubtest_mode": s.get("stubtest_mode"),
            "reuse_search": reuse_search_of(s),
            "workflow": spec.name if spec else None,
            "nodes": [n.name for n in spec.nodes] if spec else [],
            "mga": {k: v.get("status") for k, v in (s.get("mga") or {}).items()},
            "draft_dir": s.get("draft_dir"), "workflow_id": s.get("workflow_id"), "validation": s.get("validation"),
            "deploy_choice": s.get("deploy_choice"),
            "auto_emit_retries": auto_emit_retries(s), "next_skill": next_skill(s),
            "stopped_from": s.get("stopped_from"),
            **(resume_commands(s) if s["stage"] == "stopped" else {})}


def auto_emit_retries(s: dict) -> int:
    """Automatic emit→resolve retries since the latest Gate 3 approval."""
    count = 0
    for h in s.get("history") or []:
        if h.get("gate") == 3 and h.get("decision") == "approve":
            count = 0
        elif h.get("gate") == "emit":
            count += 1
    return count


# ── shared prompt sections (agents/wca.py 28-38, 118-163; agents/fca.py) ──────

def accumulated_feedback(state: dict, include_code_feedback: bool = False) -> str:
    """Standing change requests as a bullet list (wca.py _accumulated_feedback)."""
    directives = list(state.get("revision_directives") or [])
    fb = (state.get("feedback") or "").strip()
    if fb and (not directives or directives[-1] != fb):
        directives.append(fb)
    text = "\n".join(f"- {d}" for d in directives)
    cf = (state.get("code_feedback") or "").strip()
    if include_code_feedback and cf and cf not in text:
        text = (text + "\n- " + cf).strip()
    return text


def skeleton_outline(spec: WorkflowSpec) -> str:
    lines = []
    for n in spec.nodes:
        rank = f" rank={n.rank}" if (n.rank or 1) > 1 else ""
        lines.append(f"  - {n.name}{rank}: {(n.description or '').strip()}")
    edges = ", ".join(f"{e.from_node}->{e.to_node}" for e in spec.edges)
    body = "\n".join(lines) + (f"\n  edges: {edges}" if edges else "")
    return ("Current workflow being revised (apply the requested change; keep "
            "everything else identical):\n" + body + "\n")


def user_models_section(models: list[dict]) -> str:
    if not models:
        return ""
    lines = [f"  - {m['name']}: {(m.get('description') or '(user-provided script/function)').strip()[:120]}"
             for m in models]
    return ("User-provided functions (guaranteed steps — each MUST be a node with this EXACT "
            "snake_case name; the MGA will turn the attached code into a plain function):\n"
            + "\n".join(lines) + "\n")


def context_files_section(files: list[dict]) -> str:
    if not files:
        return ""
    lines = [f"  - {c['name']}" + (f": {c['description'].strip()[:120]}" if c.get("description") else "")
             for c in files]
    return ("User-provided reference files (background material — papers, I/O examples, "
            "datasets; NOT nodes, do not add a node for them):\n" + "\n".join(lines) + "\n")


def _strip_code(spec_dict: dict) -> dict:
    out = dict(spec_dict)
    out["nodes"] = [{k: v for k, v in n.items() if k not in ("code", "tests")} for n in spec_dict["nodes"]]
    return out


def candidates_text(summary: list[dict]) -> str:
    """wca.py _fca_candidates_text."""
    def _io(c):
        return f"inputs=[{', '.join(c['inputs']) or '—'}] outputs=[{', '.join(c['outputs']) or '—'}]"
    return "\n".join(f"  {c['name']}: [{c['source'].upper()}] — {c['description'][:80]}\n      {_io(c)}"
                     for c in summary)


def cmd_prompt_context(args) -> dict:
    s = load_state(args.session)
    if args.stage == "skeleton":
        draft = s.get("skeleton_draft") or {}
        existing = spec_of(s.get("spec"))
        acc = accumulated_feedback(s)
        out = {
            "user_request": s["user_request"],
            "feedback_section": ("Standing change requests to incorporate (apply ALL — later items "
                                 "override earlier ones on conflict):\n" + acc + "\n") if acc else "",
            "current_workflow_section": skeleton_outline(existing) if existing and existing.nodes else "",
            "user_models_section": user_models_section(s["user_models"]),
            "context_files_section": context_files_section(s["context_files"]),
        }
        if draft.get("refinement"):
            out["refinement"] = draft["refinement"]
            out["previous_draft"] = draft.get("raw")
        return {"ok": True, "stage": "skeleton", **out}

    spec = spec_of(s.get("spec"))
    if spec is None:
        raise InputError("no approved skeleton yet (run approve --gate 1)")
    if args.stage in ("reuse", "mca"):
        ctx = f"{spec.name}: {(spec.description or '').strip()}".strip().rstrip(":").strip()
        if s["user_request"].strip():
            ctx += f"\nOriginal user request (verbatim): {s['user_request'].strip()}"
        if s["context_files"]:
            ctx += ("\nUser-provided reference files available to the implementer: "
                    + ", ".join(c["name"] for c in s["context_files"]))
        prior = {n.name: n for n in (spec_of(s.get("prior_spec")).nodes if s.get("prior_spec") else [])
                 if n.code}
        user_models = {m["name"]: m for m in s["user_models"]}
        store, mode, warnings = reuse_store(s), reuse_search_of(s), []
        try:
            note = catalog_reuse.catalog_note(store)
            matches = {n.name: catalog_reuse.search_lines(store, catalog_reuse.node_query(n), args.k, mode, warnings)
                       for n in spec.nodes}
        except catalog_store.StoreError as e:  # a newer format, or a folder that cannot be read
            raise InputError(f"the catalog {store.root} cannot be searched: {e}") from e
        nodes = []
        for n in spec.nodes:
            p = prior.get(n.name)
            nodes.append({
                "name": n.name, "description": n.description, "rank": n.rank,
                "inputs": [{"name": i.name, "type": i.type} for i in n.inputs],
                "outputs": [{"name": o.name, "type": o.type} for o in n.outputs],
                "catalog_query": catalog_reuse.node_query(n),
                "catalog_matches": matches[n.name],
                "prior_implementation": None if p is None else {
                    "description": p.description, "inputs": [i.name for i in p.inputs],
                    "outputs": [o.name for o in p.outputs]},
                "user_model": user_models.get(n.name),
            })
        return {"ok": True, "stage": "mca", "workflow_context": ctx or "(not specified)",
                "feedback": accumulated_feedback(s, include_code_feedback=True),
                "catalog_dir": s["catalog_dir"], "reuse_search": mode,
                "catalog_note": note, "catalog_warnings": list(dict.fromkeys(warnings)), "nodes": nodes}

    # resolve
    enriched = s.get("enriched_spec")
    if not enriched:
        raise InputError("no candidates applied yet (run apply-candidates)")
    acc = accumulated_feedback(s, include_code_feedback=True)
    return {"ok": True, "stage": "resolve",
            "today": _dt.date.today().isoformat(),  # what relative phrases ("this winter") are read against
            "workflow_json": _strip_code(enriched),
            "fca_candidates": candidates_text(s["candidates"]),
            "feedback_section": (f"Standing change requests (honor ALL — later items override earlier "
                                 f"ones on conflict):\n{acc}\n\nApply every one of these to the workflow.\n")
                                if acc else "",
            "user_models_section": user_models_section(s["user_models"]),
            "context_files_section": context_files_section(s["context_files"])}


# ── parsing (wca.py _parse_workflow_spec 72-115) ─────────────────────────────

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


PRESENTATION_RX = re.compile(r"layout|panel|plot style|colou?r|legend|title|label|axis|dpi|resolution|"
                             r"file format|formats?\b|\bpng\b|\bpdf\b|\bsvg\b|file name|filename|"
                             r"data source|\burl\b|endpoint|https?://", re.I)


def _clean_lines(items) -> list[str]:
    return [" ".join(str(a).split()) for a in (items or []) if str(a).strip()]


def split_assumptions(raw) -> tuple[list[str], list[str]]:
    """(affects the results, presentation and format). resolve writes
    {"affects_results": [...], "presentation": [...]}; a plain list (older runs) is sorted by
    topic: layout, formats, dpi, file names and data-source URLs are presentation."""
    if isinstance(raw, dict):
        return _clean_lines(raw.get("affects_results")), _clean_lines(raw.get("presentation"))
    lines = _clean_lines(raw)
    pres = [a for a in lines if PRESENTATION_RX.search(a.split("->", 1)[0])]
    return [a for a in lines if a not in pres], pres


def _iospec(node: str, item) -> IOSpec:
    if not isinstance(item, dict):
        return IOSpec(name=str(item))
    try:
        return IOSpec(**item)
    except ValidationError as e:
        bad = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise InputError(f"step {node}, file {item.get('name')!r}: {bad} "
                         "(kind is file or folder; read is own or all)") from None


def parse_workflow_spec(data: dict, skeleton: bool = False, previous_base: str | None = None) -> WorkflowSpec:
    if not isinstance(data, dict):
        raise InputError("expected a JSON object")
    nodes = []
    for n in data.get("nodes", []):
        if not isinstance(n, dict) or not n.get("name"):
            raise InputError(f"every node needs a name, got {n!r}")
        if skeleton:
            inputs, outputs, deps, secrets = [], [], [], []
        else:
            inputs = [_iospec(n["name"], i) for i in n.get("inputs", [])]
            outputs = [_iospec(n["name"], o) for o in n.get("outputs", [])]
            deps = n.get("dependencies", [])
            secrets = n.get("secrets", [])
        nodes.append(FunctionSpec(
            name=n["name"], description=n.get("description", ""),
            inputs=inputs, outputs=outputs, dependencies=deps, secrets=secrets,
            rank=max(1, int(n.get("rank", 1) or 1)),
        ))
    if not nodes:
        raise InputError("the workflow has no nodes")
    names = [n.name for n in nodes]
    bad = [n for n in names if not _IDENT.match(n)]
    if bad:
        raise InputError(f"node names must be Python identifiers (snake_case): {bad}")
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise InputError(f"duplicate node names: {dupes}")
    edges = [WorkflowEdge(**e) for e in data.get("edges", [])]
    unknown = [f"{e.from_node}->{e.to_node}" for e in edges
               if e.from_node not in names or e.to_node not in names]
    if unknown and skeleton:
        raise InputError(f"edges reference unknown nodes: {unknown}")
    data_flow = [DataFlowEdge(**df) for df in data.get("data_flow", [])]
    results, presentation = split_assumptions(data.get("assumptions"))
    ranges = data.get("date_ranges") or []
    if not isinstance(ranges, list) or not all(isinstance(r, dict) for r in ranges):
        raise InputError('"date_ranges" must be a list of {"name", "start", "end", "nodes", "source", "phrase"}')
    try:
        date_ranges = [DateRange(**{k: v for k, v in r.items() if k in DateRange.model_fields}) for r in ranges]
    except ValidationError as e:
        raise InputError(f"a date range is not valid: {e}") from e
    base_image = None
    if data.get("base_image") not in (None, ""):
        base_image, why = BASE.check_base(data["base_image"])
        if why:
            raise InputError(f"{why}. Leave base_image out to "
                             + (f"keep the previous one ({previous_base})." if previous_base
                                else f"use the default ({BASE.DEFAULT_BASE})."))
    return WorkflowSpec(
        name=data.get("name", "workflow"), description=data.get("description", ""),
        nodes=nodes, edges=edges, data_flow=data_flow, assumptions=results,
        presentation_assumptions=presentation,
        date_ranges=date_ranges, resolved_on=data.get("resolved_on") or None, base_image=base_image,
        entry=data.get("entry") or nodes[0].name,
        folder=data.get("folder", "workflow_data"),
        compute_target=data.get("compute_target", "GH"),
        # Infrastructure binding, not a model choice: S3 keeps the payload's credential
        # references, GitHub secret names and local env vars aligned.
        data_store="S3",
    )


# ── DAG repair (wca.py _ensure_reachable 448-546, _prune_transitive_edges 549-610) ──

def ensure_reachable(spec: WorkflowSpec, log: list[str]) -> WorkflowSpec:
    nodes = spec.nodes
    if not nodes:
        return spec
    names = [n.name for n in nodes]
    name_set = set(names)
    edges, dropped = [], []
    for e in spec.edges:
        (edges if e.from_node in name_set and e.to_node in name_set else dropped).append(e)
    for e in dropped:
        log.append(f"dropped edge {e.from_node} → {e.to_node}: references a node that doesn't exist")

    incoming = {e.to_node for e in edges}
    entry = spec.entry if spec.entry in name_set else None
    if entry is None:
        roots = [n for n in names if n not in incoming]
        entry = roots[0] if roots else names[0]

    producers: dict[str, list[str]] = {}
    for df in spec.data_flow:
        if df.from_node in name_set and df.to_node in name_set and df.from_node != df.to_node:
            producers.setdefault(df.to_node, []).append(df.from_node)

    def _adjacency(edge_list):
        adj: dict[str, list[str]] = {n: [] for n in names}
        for e in edge_list:
            if e.from_node in adj and e.to_node in name_set:
                adj[e.from_node].append(e.to_node)
        return adj

    def _reach(start, adj):
        seen, stack = set(), [start]
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(adj.get(cur, []))
        return seen

    added: list[tuple[str, str]] = []
    for _ in range(len(names) + 1):
        adj = _adjacency(edges)
        reachable = _reach(entry, adj)
        orphans = [n for n in names if n not in reachable]
        if not orphans:
            break
        progressed = False
        for orphan in orphans:
            prod = [p for p in producers.get(orphan, []) if p in reachable]
            if prod:
                chosen = prod[0]
            elif not producers.get(orphan):
                chosen = entry
            else:
                continue
            if chosen == orphan or orphan in _reach(chosen, adj):
                continue
            edges.append(WorkflowEdge(from_node=chosen, to_node=orphan))
            added.append((chosen, orphan))
            progressed = True
        if not progressed:
            break
    for frm, to in added:
        log.append(f"added trigger edge {frm} → {to} to keep it reachable")
    if not added and not dropped and entry == spec.entry:
        return spec
    return spec.model_copy(update={"edges": edges, "entry": entry})


def prune_transitive_edges(spec: WorkflowSpec, log: list[str]) -> WorkflowSpec:
    remaining = list(spec.edges)
    if len(remaining) < 2:
        return spec

    def _reaches(start: str, target: str, edge_list) -> bool:
        adj: dict[str, list[str]] = {}
        for e in edge_list:
            if e.condition is None:
                adj.setdefault(e.from_node, []).append(e.to_node)
        seen: set[str] = set()
        stack = list(adj.get(start, []))
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur not in seen:
                seen.add(cur)
                stack.extend(adj.get(cur, []))
        return False

    removed = []
    for edge in list(remaining):
        if edge.condition is not None:
            continue
        without = [e for e in remaining if e is not edge]
        if _reaches(edge.from_node, edge.to_node, without):
            remaining = without
            removed.append(edge)
    for e in removed:
        log.append(f"dropped redundant edge {e.from_node} → {e.to_node}: already ordered by another path")
    return spec.model_copy(update={"edges": remaining}) if removed else spec


def topo_order(spec: WorkflowSpec) -> list[str]:
    """Kahn's algorithm (faasr/context_dir.py bfs_topological_sort 76-110)."""
    graph = {n.name: [] for n in spec.nodes}
    indeg = {n.name: 0 for n in spec.nodes}
    for e in spec.edges:
        if e.from_node in graph and e.to_node in graph:
            graph[e.from_node].append(e.to_node)
            indeg[e.to_node] += 1
    queue = deque(n for n, d in indeg.items() if d == 0)
    order: list[str] = []
    while queue:
        name = queue.popleft()
        order.append(name)
        for s in graph[name]:
            indeg[s] -= 1
            if indeg[s] == 0:
                queue.append(s)
    order.extend(n.name for n in spec.nodes if n.name not in order)
    return order


def ancestors(spec: WorkflowSpec, node: str) -> list[str]:
    """All upstream nodes of `node`, in topological order."""
    parents: dict[str, list[str]] = {}
    for e in spec.edges:
        parents.setdefault(e.to_node, []).append(e.from_node)
    seen, stack = set(), list(parents.get(node, []))
    while stack:
        cur = stack.pop()
        if cur not in seen:
            seen.add(cur)
            stack.extend(parents.get(cur, []))
    return [n for n in topo_order(spec) if n in seen]


# ── skeleton / gate 1 ────────────────────────────────────────────────────────

def cmd_skeleton(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    draft = s.get("skeleton_draft") or {}
    last_good = draft.get("last_good")
    raw_path = Path(args.json)
    raw = raw_path.read_text() if raw_path.exists() else ""
    log: list[str] = []
    try:
        spec = prune_transitive_edges(parse_workflow_spec(read_json_file(args.json), skeleton=True), log)
    except (InputError, ValidationError, TypeError, ValueError) as e:
        msg = (f"Could not parse the revision: {e}. Showing the previous skeleton." if last_good
               else f"Error parsing workflow: {e}")
        s["skeleton_draft"] = {"spec": last_good, "last_good": last_good, "raw": raw,
                               "parse_error": msg, "refinement": None}
        s["stage"] = "gate1" if last_good else "skeleton"
        save_state(session, s)
        return {"ok": False, "error": msg, "kept_previous": bool(last_good)}
    d = dump(spec)
    s["skeleton_draft"] = {"spec": d, "last_good": d, "raw": raw, "parse_error": None, "refinement": None}
    s["stage"] = "gate1"
    save_state(session, s)
    return {"ok": True, "nodes": [n.name for n in spec.nodes], "repairs": log}


# ── candidates (agents/fca.py propose_candidate 199-276; wca.py renames 378-445) ──

def _coerce_iospecs(raw) -> Optional[list[IOSpec]]:
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if isinstance(item, dict) and item.get("name"):
            extra = {k: item[k] for k in ("kind", "read") if item.get(k) is not None}
            out.append(IOSpec(name=item["name"], type=item.get("type", "any"),
                              description=item.get("description", ""), **extra))
        elif isinstance(item, str) and item.strip():
            out.append(IOSpec(name=item.strip()))
    return out or None


def _uniq(*sources) -> list[str]:
    seen: list[str] = []
    for src in sources:
        for raw in src or []:
            v = str(raw).strip()
            if v and v not in seen:
                seen.append(v)
    return seen


def decide_node(node: FunctionSpec, result: dict, prior: Optional[FunctionSpec],
                user_model: Optional[dict], store: "catalog_store.Store", notes: list[str],
                missing: Optional[list[str]] = None) -> FunctionSpec:
    """Map one MCA decision onto a node. A catalog function is read from the new layout by name@version
    (catalog_reuse.load); one that cannot be read makes the step new, with a note (and in `missing`)."""
    if user_model is not None:
        mode = result.get("user_model_mode") or "verbatim"
        if mode not in ("verbatim", "adapt"):
            raise InputError(f"{node.name}: user_model_mode must be verbatim or adapt")
        return node.model_copy(update={
            "source": "user_provided", "user_model_mode": mode, "catalog_id": None,
            "origin_kind": None, "origin_name": None,
            "code": Path(user_model["path"]).read_text(),
            "description": (user_model.get("description") or node.description or "").strip(),
        })

    decision = result.get("decision", "new")
    adapt_from = result.get("adapt_from")
    has_prior = prior is not None and bool(prior.code)

    if decision == "cached" and has_prior and not is_plain(prior.code):
        # Older, FaaSr-style code is never reused verbatim: it seeds a regeneration instead.
        notes.append(f"{node.name}: the cached code is in the older FaaSr style → adapt (regenerated as a "
                     "plain function from it)")
        return prior.model_copy(update={"source": "adapt", "rank": node.rank,
                                        "origin_kind": "cache", "origin_name": prior.name})
    if decision == "cached" and has_prior:
        return prior.model_copy(update={"source": "cached", "rank": node.rank,
                                        "origin_kind": "cache", "origin_name": prior.name})
    if decision == "cached":
        notes.append(f"{node.name}: 'cached' chosen but no prior implementation exists → new")

    if decision == "adapt" and has_prior and (adapt_from == "cached" or not result.get("catalog_id")):
        # catalog_id stays: a step adapted from a catalog function, revised again, still descends from it
        updates = {"source": "adapt", "origin_kind": "cache",
                   "origin_name": prior.name, "rank": node.rank,
                   "description": result.get("adaptation_notes") or result.get("refined_description")
                   or prior.description}
        if (ins := _coerce_iospecs(result.get("updated_inputs"))) is not None:
            updates["inputs"] = ins
        if (outs := _coerce_iospecs(result.get("updated_outputs"))) is not None:
            updates["outputs"] = outs
        return prior.model_copy(update=updates)

    if decision in ("reuse", "adapt"):
        catalog_id = result.get("catalog_id")
        try:
            entry, rec = catalog_reuse.load(store, catalog_id)
        except catalog_reuse.CannotReuse as e:
            entry = None
            notes.append(f"{node.name}: {e} → new")
            if missing is not None:
                missing.append(f"{node.name}: {e}")
        if entry is not None:
            source = "adapt" if decision == "adapt" else "catalog"
            if source == "catalog" and not is_plain(entry.code):
                # Older-style code is never reused verbatim.
                source = "adapt"
                notes.append(f"{node.name}: catalog function {entry.name} is in the older FaaSr "
                             "style → adapt (regenerated as a plain function from it)")
            updates = {
                "source": source, "catalog_id": catalog_reuse.label(rec["name"], rec["version"]),
                "origin_kind": "catalog", "origin_name": entry.name,
                "description": result.get("adaptation_notes") or entry.description,
                "secrets": _uniq(entry.secrets, result.get("required_secrets")),
                # reused as is: exactly the packages stored with it, so its interface is unchanged
                "dependencies": list(entry.dependencies) if source == "catalog"
                else clean_dependencies(entry.dependencies),
                "rank": node.rank,  # rank is topology (from the skeleton), not the catalog item
            }
            if source == "adapt":
                updates["name"] = node.name
                if (ins := _coerce_iospecs(result.get("updated_inputs"))) is not None:
                    updates["inputs"] = ins
                if (outs := _coerce_iospecs(result.get("updated_outputs"))) is not None:
                    updates["outputs"] = outs
            return entry.model_copy(update=updates)
    elif decision not in ("new", "cached"):
        notes.append(f"{node.name}: unknown decision {decision!r} → new")

    return node.model_copy(update={
        "source": "new", "catalog_id": None, "origin_kind": None, "origin_name": None,
        "description": result.get("refined_description") or node.description,
        "dependencies": clean_dependencies(result.get("suggested_dependencies") or node.dependencies),
        "secrets": _uniq(node.secrets, result.get("required_secrets")),
    })


def apply_renames(spec: WorkflowSpec, enriched: list[FunctionSpec], log: list[str]) -> WorkflowSpec:
    orig = [n.name for n in spec.nodes]
    desired = [(c.name or o) for c, o in zip(enriched, orig)]
    renames: dict[str, str] = {}
    final: list[FunctionSpec] = []
    for i, (o, cand) in enumerate(zip(orig, enriched)):
        new = desired[i]
        if new == o:
            final.append(cand)
            continue
        if new in orig[:i] + orig[i + 1:] or new in desired[:i] + desired[i + 1:]:
            final.append(cand.model_copy(update={"name": o, "source": "adapt"}))
            log.append(f"catalog name '{new}' collides with another node — keeping '{o}' as [adapt]")
            continue
        renames[o] = new
        final.append(cand)
    if not renames:
        return spec.model_copy(update={"nodes": final})

    def _r(name):
        return renames.get(name, name)

    for o, n in renames.items():
        log.append(f"node '{o}' reuses catalog '{n}' verbatim — renamed node and its edge references")
    return spec.model_copy(update={
        "nodes": final,
        "edges": [e.model_copy(update={"from_node": _r(e.from_node), "to_node": _r(e.to_node)})
                  for e in spec.edges],
        "data_flow": [d.model_copy(update={"from_node": _r(d.from_node), "to_node": _r(d.to_node)})
                      for d in spec.data_flow],
        "entry": _r(spec.entry),
    })


def candidate_summary(n: FunctionSpec) -> dict:
    return {"name": n.name, "source": n.source, "user_model_mode": n.user_model_mode,
            "catalog_id": n.catalog_id, "origin_kind": n.origin_kind, "origin_name": n.origin_name,
            "description": n.description, "inputs": [i.name for i in n.inputs],
            "outputs": [o.name for o in n.outputs], "dependencies": n.dependencies or [],
            "secrets": n.secrets or []}


def catalog_sources(spec: WorkflowSpec, store: "catalog_store.Store", earlier: dict, notes: list[str]) -> dict:
    """{step: record} for each step that came from a catalog function (catalog_reuse.record): what Gate 5
    compares the step with, to link it unchanged, and takes as its origin. A step chosen from this catalog
    now (origin_kind "catalog") is read from it. A step that kept its catalog_id from before (cached,
    adapted again, or a version from another catalog, e.g. imported) names a version of the catalog it was
    saved in: it counts only if this catalog's version is shown to be that one: an earlier record of this
    session with the same hashes, the step's own code and interface, or a version here that records it as
    its derived_from and has the step's code. Otherwise Gate 5 saves the step by the usual rules."""
    earlier_by_id = {catalog_reuse.label(r["name"], r["version"]): r for r in earlier.values()
                     if isinstance(r, dict) and {"name", "version"} <= set(r)}
    out = {}
    for n in spec.nodes:
        parsed = catalog_reuse.parse(n.catalog_id)
        if parsed is None or parsed[1] is None:  # none, or an id of the older layout
            continue
        try:
            rec = catalog_reuse.load(store, n.catalog_id)[1]
        except catalog_reuse.CannotReuse as e:
            if n.catalog_id in earlier_by_id:
                out[n.name] = earlier_by_id[n.catalog_id]
            else:
                notes.append(f"{n.name}: its origin {n.catalog_id} cannot be read ({e}); Gate 5 saves it by the usual rules")
            continue
        if n.origin_kind == "catalog" or _same_origin(store, n, rec, earlier_by_id.get(n.catalog_id)):
            out[n.name] = rec
        else:
            notes.append(f"{n.name}: its origin {n.catalog_id} is not shown to be this catalog's {n.catalog_id} (it may "
                         "come from another catalog); Gate 5 saves it by the usual rules")
    return out


def _same_origin(store: "catalog_store.Store", n: FunctionSpec, rec: dict, earlier: dict | None) -> bool:
    if earlier and (earlier.get("code_hash"), earlier.get("spec_hash")) == (rec["code_hash"], rec["spec_hash"]):
        return True
    try:
        if function_hash.code_hash(n.code or "") == rec["code_hash"] and function_hash.spec_hash(n) == rec["spec_hash"]:
            return True
        code = function_hash.code_hash(n.code or "")
    except (TypeError, ValueError):
        return False
    label = catalog_reuse.label(rec["name"], rec["version"])
    for got in store.read_all()[0]:
        if got["meta"].get("derived_from") == label and got["meta"].get("code_hash") == code:
            return True
    return False


def adaptation_notes(spec: WorkflowSpec, enriched: WorkflowSpec, by_node: dict) -> dict:
    """{step: note} for each adapted step whose decision had adaptation_notes: what it was asked to change.
    The step's description holds it too until resolve rewrites that; Gate 5 keeps it with the version
    (meta.json change_note), and never takes it as a catalog description."""
    out = {}
    for o, n in zip(spec.nodes, enriched.nodes):
        note = (by_node.get(o.name) or {}).get("adaptation_notes")
        if n.source == "adapt" and isinstance(note, str) and note.strip():
            out[n.name] = note.strip()
    return out


def cmd_apply_candidates(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    spec = spec_of(s.get("spec"))
    if spec is None:
        raise InputError("no approved skeleton yet")
    data = read_json_file(args.json)
    if not isinstance(data, list):
        raise InputError("candidates.json must be a list of per-node decisions")
    by_node = {}
    for item in data:
        if not isinstance(item, dict) or not item.get("node"):
            raise InputError(f"each candidate needs a 'node' field, got {item!r}")
        by_node[item["node"]] = item
    missing = [n.name for n in spec.nodes if n.name not in by_node]
    extra = sorted(set(by_node) - {n.name for n in spec.nodes})
    if missing or extra:
        raise InputError(f"candidates must cover each node exactly once; missing={missing} unknown={extra}")

    prior = {n.name: n for n in (spec_of(s.get("prior_spec")).nodes if s.get("prior_spec") else [])
             if n.code}
    user_models = {m["name"]: m for m in s["user_models"]}
    store = reuse_store(s)
    try:
        store.check_format()
    except catalog_store.StoreError as e:
        raise InputError(f"the catalog {store.root} cannot be read: {e}") from e
    notes: list[str] = []
    unknown: list[str] = []
    enriched = [decide_node(n, by_node[n.name], prior.get(n.name), user_models.get(n.name), store, notes, unknown)
                for n in spec.nodes]
    log: list[str] = []
    if unknown and getattr(args, "strict", False):
        raise InputError("candidates name catalog entries that are not in this session's catalog "
                         f"({s['catalog_dir']}): {unknown}")
    with_candidates = apply_renames(spec, enriched, log)
    summary = [candidate_summary(n) for n in with_candidates.nodes]
    s["catalog_sources"] = catalog_sources(with_candidates, store, s.get("catalog_sources") or {}, notes)
    s["adaptation_notes"] = adaptation_notes(spec, with_candidates, by_node)
    s["enriched_spec"] = dump(with_candidates)
    s["enriched_basis"] = spec_hash(s["spec"])
    s["candidates"] = summary
    s["repairs"] = log
    s["stage"] = "resolve"
    s["begun"] = None
    save_state(session, s)
    return {"ok": True, "candidates": [{k: c[k] for k in ("name", "source", "user_model_mode", "catalog_id",
                                                          "origin_kind", "origin_name")} for c in summary],
            "notes": notes, "repairs": log}


# ── resolve (wca.py _merge_resolved 323-375) ─────────────────────────────────

def merge_resolved(resolved: WorkflowSpec, enriched_nodes: list[FunctionSpec]) -> WorkflowSpec:
    by_name = {n.name: n for n in enriched_nodes}
    final = []
    for node in resolved.nodes:
        c = by_name.get(node.name, node)
        if c.source in ("catalog", "cached"):
            # Packages: the step's own (for a catalog function, exactly those stored with it). Only a step
            # that has none takes resolve's list; for a catalog function that is a change (Gate 5: new version).
            deps = list(c.dependencies) if c.source == "catalog" and c.dependencies else \
                clean_dependencies(c.dependencies or node.dependencies)
            update = {"source": c.source, "catalog_id": c.catalog_id, "origin_kind": c.origin_kind,
                      "origin_name": c.origin_name, "code": c.code, "dependencies": deps,
                      "secrets": c.secrets, "inputs": c.inputs or node.inputs,
                      "outputs": c.outputs or node.outputs}
        elif c.source in ("adapt", "user_provided"):
            update = {"source": c.source, "user_model_mode": c.user_model_mode,
                      "catalog_id": c.catalog_id, "origin_kind": c.origin_kind,
                      "origin_name": c.origin_name, "code": c.code,
                      "dependencies": clean_dependencies(c.dependencies or node.dependencies),
                      "secrets": c.secrets}
        else:
            update = {"source": c.source, "catalog_id": c.catalog_id, "code": c.code,
                      "dependencies": clean_dependencies(c.dependencies or node.dependencies),
                      "secrets": c.secrets}
        final.append(node.model_copy(update=update))
    return resolved.model_copy(update={"nodes": final})


def cmd_merge_resolved(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    enriched = spec_of(s.get("enriched_spec"))
    if enriched is None:
        raise InputError("no candidates applied yet (run apply-candidates)")
    raw = read_json_file(args.json)
    a = raw.get("assumptions") if isinstance(raw, dict) else None
    groups = [a] if isinstance(a, list) else [a.get(k) for k in ("affects_results", "presentation")] \
        if isinstance(a, dict) and set(a) <= {"affects_results", "presentation"} else None
    if not groups or not all(isinstance(g, list) and all(isinstance(x, str) for x in g) for g in groups):
        raise InputError('resolved.json needs "assumptions": {"affects_results": [...], "presentation": '
                         '[...]}, lists of one-line strings "<sketch phrase or topic> -> <reading used>" for '
                         'every interpretation the design relies on that the sketch did not state ([] if '
                         'there are none)')
    try:
        resolved = parse_workflow_spec(raw, previous_base=enriched.base_image)
    except ValidationError as e:
        raise InputError(f"resolved.json is not a valid WorkflowSpec:\n{e}") from e
    names = {n.name for n in resolved.nodes}
    expected = {n.name for n in enriched.nodes}
    if names != expected:
        raise InputError(f"resolved nodes must match the candidates exactly; "
                         f"missing={sorted(expected - names)} unknown={sorted(names - expected)}")
    log: list[str] = []
    spec = prune_transitive_edges(ensure_reachable(merge_resolved(resolved, enriched.nodes), log), log)
    if not _iso_date(spec.resolved_on):  # the reference date the ranges were read against
        spec = spec.model_copy(update={"resolved_on": _dt.date.today().isoformat()})
    if not spec.base_image:  # none named (or it was refused): the one this run had, else the default, written out
        spec = spec.model_copy(update={"base_image": enriched.base_image or BASE.DEFAULT_BASE})
    s["spec"] = dump(spec)
    s["spec_basis"] = spec_hash(s["enriched_spec"])
    s["repairs"] = (s.get("repairs") or []) + log
    s["stage"] = "gate2"
    save_state(session, s)
    problems = check_spec(spec)
    return {"ok": True, "repairs": log, "problems": problems,
            "errors": sum(p["severity"] == "error" for p in problems)}


# ── consistency check ────────────────────────────────────────────────────────

_PLACEHOLDER = re.compile(r"\{([^}]*)\}")


def _file_pattern(name: str) -> re.Pattern:
    return re.compile("^" + re.escape(name).replace(r"\{rank\}", r"\d+") + "$")


def _names_match(a: str, b: str) -> bool:
    return a == b or bool(_file_pattern(a).match(b)) or bool(_file_pattern(b).match(a)) \
        or a.replace("{rank}", "#") == b.replace("{rank}", "#")


def _iso_date(v) -> _dt.date | None:
    try:
        return _dt.date.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


# words in a step's description that suggest it downloads or filters dated data
DATED_RX = re.compile(r"\b(?:1[89]|20)\d\d\b|\b(?:winter|summer|spring|autumn|season(?:al)?|daily|monthly|"
                      r"date range|time series|this (?:week|month|year)|last (?:week|month|year)|"
                      r"january|february|march|april|june|july|august|september|october|november|december)\b",
                      re.I)


def check_date_ranges(spec: WorkflowSpec) -> list[dict]:
    """The spec's date ranges: well formed, on known steps, and within what a source can have on the
    day resolve read them (resolved_on). A step that looks dated but has no range is only a
    warning. Specs resolved before ranges were recorded (no resolved_on) are not checked."""
    out: list[dict] = []

    def add(sev, msg):
        out.append({"severity": sev, "message": msg})

    on = _iso_date(spec.resolved_on)
    if on is None and not spec.date_ranges:
        return out
    names = {n.name for n in spec.nodes}
    seen = set()
    for r in spec.date_ranges:
        label = f"date range {r.name!r}"
        if not _IDENT.match(r.name):
            add("error", f"{label}: the name must be an identifier (it may become a workflow input)")
        if r.name in seen:
            add("error", f"{label} is defined twice")
        seen.add(r.name)
        start, end = _iso_date(r.start), _iso_date(r.end)
        if start is None or end is None:
            add("error", f"{label}: start and end must be ISO dates (YYYY-MM-DD), got {r.start!r} – {r.end!r}")
            continue
        if start > end:
            add("error", f"{label}: starts {r.start}, after its end {r.end}")
        for n in r.nodes:
            if n not in names:
                add("error", f"{label} names unknown step {n!r}")
        if on and start > on:
            add("warning", f"{label} ({r.start} – {r.end}) is entirely after {on.isoformat()}, the day it was "
                           "read: no source can have data for it yet; the run would find none")
        elif on and end > on:
            add("warning", f"{label} ends {r.end}, after {on.isoformat()}, the day it was read: the data can "
                           "stop before the end, or (if the source lags) cover none of it")
    by_name = {n.name: n for n in spec.nodes}
    for name in dict.fromkeys(x for r in spec.date_ranges for x in r.nodes):
        if name in by_name and by_name[name].source == "catalog":
            add("warning", f"{name} uses a date range but is reused as is from the catalog: it may not raise on "
                           "an empty range; choose adapt to apply the rule")
    if on:
        covered = {n for r in spec.date_ranges for n in r.nodes}
        for n in spec.nodes:
            m = DATED_RX.search(n.description or "")
            if m and n.name not in covered:
                add("warning", f"{n.name} mentions {m.group(0)!r} but no date range names it: if it downloads "
                               "or filters dated data, ask for its range to be stated")
    return out


def kept_from(s: dict) -> str | None:
    """The session a run was started from (--start-at … --from-run), whose code it may keep."""
    return next((h.get("from_run") for h in reversed(s.get("history") or [])
                 if h.get("decision") == "copied" and h.get("from_run")), None)


def kept_code_warnings(spec: WorkflowSpec, source: str | None = None) -> dict[str, str]:
    """{step: warning} for steps whose code is kept from a previous session (--existing-code keep)
    and uses dated data: that code may predate the rule that an empty date range raises. A step is
    dated when a range names it, or, for a spec resolved before ranges were recorded, when its
    description looks dated."""
    where = f"session {source}" if source else "an earlier session"
    ranged = {n: r.name for r in spec.date_ranges for n in r.nodes}
    out = {}
    for n in spec.nodes:
        if not (n.source == "cached" and n.origin_kind == "import"):
            continue
        if n.name in ranged:
            out[n.name] = (f"{n.name} uses date range {ranged[n.name]!r} but its code is kept from {where} (generated "
                           "before the rule): it may not raise on an empty range; ask for it to be rewritten to "
                           "apply the rule")
        elif not spec.resolved_on and (m := DATED_RX.search(n.description or "")):
            out[n.name] = (f"{n.name} mentions {m.group(0)!r} and its code is kept from {where} (generated before "
                           "the rule): it may not raise on an empty range; ask for it to be rewritten to apply "
                           "the rule")
    return out


def check_spec(spec: WorkflowSpec, kept_source: str | None = None) -> list[dict]:
    problems: list[dict] = check_date_ranges(spec) + [
        {"severity": "warning", "message": w} for w in kept_code_warnings(spec, kept_source).values()]

    def add(sev, msg):
        problems.append({"severity": sev, "message": msg})

    nodes = {n.name: n for n in spec.nodes}
    for n in spec.nodes:
        if not _IDENT.match(n.name):
            add("error", f"node name {n.name!r} is not a Python identifier")
        for io in n.inputs + n.outputs:
            for ph in _PLACEHOLDER.findall(io.name):
                if ph != "rank":
                    add("error", f"{n.name}: '{io.name}' uses {{{ph}}}; only {{rank}} is allowed")
        if n.rank > 1:
            for o in n.outputs:
                if "{rank}" not in o.name:
                    add("warning", f"{n.name} is a ranked step ({n.rank} ranks) but output '{o.name}' has no "
                                   f"{{rank}}: ranks would overwrite each other")
        if not n.outputs:
            add("warning", f"{n.name} declares no outputs")
    for e in spec.edges:
        for end in (e.from_node, e.to_node):
            if end not in nodes:
                add("error", f"edge {e.from_node} → {e.to_node} references unknown node {end!r}")
    if spec.entry not in nodes:
        add("error", f"entry {spec.entry!r} is not a node")

    targets = {e.to_node for e in spec.edges}
    roots = [n for n in nodes if n not in targets]
    if roots != [spec.entry] and len(nodes) > 1:
        add("error", f"workflow must have exactly one entry ({spec.entry}); nodes with no trigger: {roots}")
    order = topo_order(spec)
    graph = {n: [e.to_node for e in spec.edges if e.from_node == n] for n in nodes}
    pos = {n: i for i, n in enumerate(order)}
    if any(pos.get(t, 0) <= pos[f] for f, ts in graph.items() for t in ts if t in pos):
        add("error", "the workflow contains a cycle")

    def reaches(a, b):
        seen, stack = set(), list(graph.get(a, []))
        while stack:
            cur = stack.pop()
            if cur == b:
                return True
            if cur not in seen:
                seen.add(cur)
                stack.extend(graph.get(cur, []))
        return False

    for df in spec.data_flow:
        if df.from_node not in nodes or df.to_node not in nodes:
            add("error", f"data_flow '{df.file}' references unknown node(s) {df.from_node} → {df.to_node}")
            continue
        if not any(_names_match(o.name, df.file) for o in nodes[df.from_node].outputs):
            add("error", f"data_flow '{df.file}': not among {df.from_node}'s outputs "
                         f"{[o.name for o in nodes[df.from_node].outputs]}")
        if not any(_names_match(i.name, df.file) for i in nodes[df.to_node].inputs):
            add("error", f"data_flow '{df.file}': not among {df.to_node}'s inputs "
                         f"{[i.name for i in nodes[df.to_node].inputs]}")
        if not reaches(df.from_node, df.to_node):
            add("error", f"data_flow '{df.file}': {df.to_node} can run before {df.from_node} "
                         f"(no invocation path)")
    return problems


def cmd_check(args) -> dict:
    s = load_state(args.session)
    spec = spec_of(s.get("spec"))
    if spec is None:
        raise InputError("no spec yet")
    problems = check_spec(spec)
    errors = sum(p["severity"] == "error" for p in problems)
    return {"ok": errors == 0, "problems": problems, "errors": errors}


def cmd_toposort(args) -> dict:
    spec = spec_of(load_state(args.session).get("spec"))
    if spec is None:
        raise InputError("no spec yet")
    return {"ok": True, "order": topo_order(spec),
            "ancestors": {n.name: ancestors(spec, n.name) for n in spec.nodes}}


# ── gate decisions ───────────────────────────────────────────────────────────

def _record(s: dict, gate, decision: str, text: str = "", structural=None) -> None:
    s.setdefault("history", []).append({"gate": gate, "decision": decision, "text": text,
                                        "structural": structural, "ts": _now()})


def cmd_approve(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    g = args.gate
    if runstate.is_execution(s):
        raise InputError(f"{runstate.handle(s)} is a run: it has no Gates 1-4 to approve")
    if getattr(args, "deploy", None) and g != 4:
        raise InputError("--deploy only applies to Gate 4")
    if g == 1:
        draft = s.get("skeleton_draft") or {}
        spec = draft.get("spec")
        if not spec:
            raise InputError("nothing to approve: no valid skeleton draft")
        existing = s.get("spec")
        # Stash genuinely-implemented code before the stripped skeleton replaces it
        # (wca.py 288-296); Gate-2 seeds (spec_is_seed) are never stashed.
        if existing and spec_of(existing).nodes and not s.get("spec_is_seed") \
                and any(n.code for n in spec_of(existing).nodes):
            s["prior_spec"] = existing
        if existing and existing.get("base_image") and not spec.get("base_image"):
            spec = {**spec, "base_image": existing["base_image"]}  # a new skeleton keeps the base chosen at Gate 2
        s["spec"] = spec
        s["skeleton_draft"] = None
        s["spec_is_seed"] = None
        s.update(enriched_spec=None, enriched_basis=None, spec_basis=None, stage="reuse")
    elif g == 2:
        if not s.get("spec"):
            raise InputError("no resolved spec to approve")
        # enriched_spec is kept: generate checks spec_basis against it.
        s.update(feedback=None, structural_change=None, spec_is_seed=None, stage="generate")
    elif g == 3:
        s.update(code_feedback=None, structural_change=None, stage="emit")
    elif g == 4:
        v = s.get("validation") or {}
        if not v.get("ok"):
            raise InputError("validation has not passed; cannot approve Gate 4")
        if v.get("spec_hash") != spec_hash(s.get("spec")):
            raise InputError("the bundle was built from a different version of the spec; run "
                             f"/{PLUGIN}:curate-emit --session {s['run_id']} again before approving Gate 4")
        choice = getattr(args, "deploy", None) or "no"
        if choice == "pegasus":
            check_pegasus(s)
        import execution as X
        if not X.is_versioned(s):
            raise InputError(f"this session has no workflow draft; run /{PLUGIN}:curate-emit --session {s['run_id']} again "
                             "before approving Gate 4")
        if choice == "yes":  # refuse before publishing anything if FaaSr cannot take it
            faasr_v = v.get("faasr") or {}
            if faasr_v.get("ok") is False:
                raise InputError(f"the FaaSr workflow built from the draft did not validate ({faasr_v.get('error')}); "
                                 "choose another target")
            try:
                X.faasr_built(s, session)
            except X.ExecutionError as e:
                raise InputError(f"{e}; choose another target") from e
        published = publish_version(s, session, getattr(args, "on_duplicate", None))
        gate4 = published.pop("_gate4")
        gate4["shown"] = s.pop("gate4_shown_id", None) or gate4.get("provisional_workflow_id")
        s.update(published)
        s["execution"] = _start_execution(s, session, choice)
        # The bundle its execution builds is checked at deploy by its manifest (execution.check).
        s.update(feedback=None, deploy_choice=choice, deploy=None,
                 stage="deploy" if choice in ("yes", "pegasus") else "finalize")
        if choice == "pegasus" or "pegasus" in s:
            s["pegasus"] = None  # filled by the deploy steps (prepare pins host and runtime)
    s["begun"] = None
    _record(s, g, "approve")
    if g == 4:
        s["history"][-1]["deploy"] = s["deploy_choice"]
    snapshot_history(session, s, f"gate{g}-approve")
    save_state(session, s)
    out = {"ok": True, "stage": s["stage"]}
    if g == 4:
        out["deploy"] = s["deploy_choice"]
        out.update({k: s.get(k) for k in ("workflow_id", "workflow_version", "version_dir")})
        if s.get("version_reused"):
            out["version_reused"] = True
        if gate4.get("reserved"):
            out["reserved"] = f"{s['workflow_id']} is reserved in the catalog {s['catalog_dir']}"
            out["provisional_workflow_id"] = gate4["shown"]
            if gate4["shown"] != s["workflow_id"]:
                out["id_note"] = (f"the workflow ID is {s['workflow_id']}, not {gate4['shown']} as Gate 4 showed: that "
                                  "number was taken first (by another project or session, or a version in this project)")
        out["next_skill"] = next_skill(s)  # usage is not counted here: commit 6 derives it from uses.json
    return out


def _project(s: dict, session: Path) -> Path:
    return Path(s.get("project_dir") or session.parent.parent.parent)


def _name_taken(name: str, s: dict, session: Path) -> dict:
    """Is the name taken: a version or reservation in the catalog (the new layout; the older one is not
    read for workflow names and numbers), or a version folder in this project?"""
    import ids
    try:
        st = ids.name_status(name, store=_gate4_store(s))
    except catalog_store.StoreError as e:
        raise InputError(f"the catalog cannot be read ({e})") from e
    local = sorted(ids.versions(name, project=_project(s, session)))
    return {**st, "taken": st["taken"] or bool(local), "project_versions": local}


NOT_APPROVED = "Gate 4 was not approved and nothing was published"


def _gate4_store(s: dict) -> "catalog_store.Store":
    if not s.get("catalog_dir"):
        raise InputError(f"this session has no catalog folder (catalog_dir); Gate 4 needs the catalog to reserve the "
                         f"workflow's number. {NOT_APPROVED}")
    return reuse_store(s)


def publish_version(s: dict, session: Path, on_duplicate: Optional[str]) -> dict:
    """Gate 4 approval: publish the run's draft as the workflow's next version (ids.publish), and
    return the state fields that record it. Nothing is published when the approval is refused."""
    import ids
    draft = Path(s["draft_dir"]) if s.get("draft_dir") else None  # only the draft emit recorded
    import execution as X
    if (why := X.stale_draft(s)):
        raise InputError(why)
    if draft is None or not (draft / "workflow.yml").is_file():
        problems = s.get("draft_problems") or []
        raise InputError("there is no workflow draft to approve"
                         + (": " + "; ".join(problems) if problems else
                            f"; run /{PLUGIN}:curate-emit --session {s['run_id']} again"))
    spec = spec_of(s["spec"])
    name = s.get("workflow_name") or ids.slug(spec.name)
    if not s.get("workflow_name"):
        taken = _name_taken(name, s, session)
        if taken["taken"] and _lineage_name(s.get("workflow_lineage"), s) != name:
            raise InputError(f"the workflow name {name!r} is already used (versions "
                             f"{taken['versions'] or taken['project_versions'] or taken['legacy_entries']}) and this "
                             "run is not a new version of it: ask the user for another name, or whether this is a "
                             f"new version of {name}, and record it with spec.py set-name")
    store, project = _gate4_store(s), _project(s, session)
    try:
        plan = ids.plan_publish(draft, name, project, store=store)  # its number is provisional
    except catalog_store.StoreError as e:
        raise InputError(f"the catalog {store.root} cannot be used ({e}). {NOT_APPROVED}") from e
    approved = plan["draft_hash"]
    if plan["duplicates"] and on_duplicate not in ("keep", "drop"):
        raise InputError(f"this workflow is identical to {', '.join(plan['duplicates'])}: ask the user whether to keep "
                         "both (approve again with --on-duplicate keep) or drop the new one and use the existing "
                         "version (--on-duplicate drop)")
    if plan["duplicates"] and on_duplicate == "drop":
        wid = plan["duplicates"][-1]
        vdir = ids.version_dir(_project(s, session), wid)
        if not (vdir / "workflow.yml").is_file():  # only in the catalog: bring that exact version here
            import tempfile
            import catalog_workflow
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    src = catalog_workflow.rebuild(store, name, ids.parse_workflow_id(wid)[1], Path(tmp) / wid)
                    ids.copy_version(src, project, wid, plan["content_hash"])
                except (catalog_store.StoreError, ids.IdError) as e:
                    raise InputError(f"the identical version {wid} cannot be copied from the catalog ({e}); keep both "
                                     "(--on-duplicate keep)") from e
        return {"workflow_name": name, "workflow_id": wid, "workflow_version": ids.parse_workflow_id(wid)[1],
                "draft_hash": approved, "version_dir": str(vdir), "version_reused": True,
                "version_hash": ids.version_hash(vdir), "workflow_content_hash": plan["content_hash"],
                "_gate4": {"provisional_workflow_id": None, "reserved": False}}
    # The number: taken under the catalog's lock (after the project's own version folders, read there too)
    # and held by a reservation, so no other project or session can publish this ID.
    try:
        held = store.reserve_workflow(name, project, s.get("run_id"), lambda n: set(ids.versions(n, project=project)))
    except catalog_store.StoreError as e:
        raise InputError(f"{e}. {NOT_APPROVED}") from e
    try:
        pub = ids.publish(draft, name, project, held["version"], approved, approved_record(s, name))
    except ids.IdError as e:
        if not ids.version_dir(project, held["workflow_id"]).exists():
            try:
                store.release_reservation(name, held["version"], project, s.get("run_id"))
            except catalog_store.StoreError:
                pass  # it stays reserved: a gap, never a second use
        raise InputError(str(e)) from e
    return {"workflow_name": name, "workflow_id": pub["workflow_id"], "workflow_version": pub["version"],
            "draft_hash": approved, "version_dir": pub["dir"], "version_hash": pub["version_hash"],
            "version_reused": None, "workflow_content_hash": pub["content_hash"],
            "_gate4": {"provisional_workflow_id": held["workflow_id"] if held["reused"] else plan["workflow_id"],
                       "reserved": True, "reservation_reused": held["reused"]}}


def approved_record(s: dict, name: str) -> dict:
    """What publish puts in the version's approved.json: the spec Gate 4 approved (with it a later
    deploy builds the version for FaaSr, and recovers names), and the run that approved it."""
    import execution as X
    return {"schema": 1, "workflow_name": name, "approved_at": _now(),
            "session": s.get("run_id"), "spec": s["spec"], "spec_sha256": X.spec_sha256(s["spec"])}


def _lineage_name(lineage: Optional[dict], s: dict) -> Optional[str]:
    """The workflow name a recorded lineage is about."""
    import ids
    if not lineage:
        return None
    if lineage.get("new_version_of"):
        return lineage["new_version_of"]
    wid = lineage.get("version_of") or lineage.get("workflow_id")
    if wid:
        return ids.parse_workflow_id(wid)[0]
    return s.get("workflow_name")


def _start_execution(s: dict, session: Path, target: str) -> Optional[dict]:
    """After Gate 4 (or "Start this run?") chose a target: FaaSr's bundle is built now, from the
    approved version; a Pegasus execution is opened (pegasus_deploy.py prepare builds its folder)."""
    import execution as X
    try:
        if target == "yes":
            return X.build_faasr(s, session)
        if target == "pegasus":
            return X.new_execution(s, session, "pegasus")
    except X.ExecutionError as e:
        raise InputError(str(e)) from e
    return None


def cmd_set_name(args) -> dict:
    """The workflow's name (its ID's <name>), asked at the sketch and checked against the global catalog.
    A taken name needs --new-version (the user said this is a new version of that workflow) or a
    --version-of lineage (a reused catalog workflow)."""
    import ids
    session = Path(args.session)
    s = load_state(session)
    name = args.name
    try:
        ids.check_name(name)
    except ids.IdError as e:
        raise InputError(str(e)) from e
    taken = _name_taken(name, s, session)
    lineage = s.get("workflow_lineage") if _lineage_name(s.get("workflow_lineage"), s) == name else None
    if args.version_of:
        n, _ = ids.parse_workflow_id(args.version_of)
        if n != name:
            raise InputError(f"{args.version_of} is a version of {n}, not of {name}")
        lineage = {"version_of": args.version_of}
    elif args.new_version:
        lineage = {"new_version_of": name}
    if taken["taken"] and not lineage:
        return {"ok": False, "needs_choice": True, "name": name, "taken": taken,
                "error": f"{name!r} is already used: ask the user for another name, or confirm this is a new "
                         f"version of {name} (--new-version)"}
    s.update(workflow_name=name, workflow_lineage=lineage if taken["taken"] else None)
    save_state(session, s)
    return {"ok": True, "name": name, "taken": taken["taken"], "lineage": lineage}


def _bool(v: Optional[str]) -> Optional[bool]:
    if v is None:
        return None
    if v.lower() in ("true", "yes", "structure", "1"):
        return True
    if v.lower() in ("false", "no", "function", "0"):
        return False
    raise InputError(f"--structural must be true or false, got {v!r}")


def cmd_directive(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    text = (args.text or "").strip()
    if not text:
        raise InputError("--text is empty")
    g = args.gate
    structural = _bool(args.structural)
    if g in ("2", "3", "4") and structural is None:
        raise InputError(f"gate {g} revisions need --structural true|false")

    if g == "1":
        draft = s.get("skeleton_draft") or {}
        s["skeleton_draft"] = {**draft, "refinement": text}
        s["stage"] = "skeleton"
        _record(s, 1, "refine", text)
        save_state(session, s)
        return {"ok": True, "next_stage": "skeleton", "iteration": s["iteration"],
                "cap_reached": False}

    if s["iteration"] >= s["max_iterations"]:
        # Checked before anything changes: "approve as-is" stays a plain approve, and
        # "raise the cap" is set-cap followed by this same directive.
        return {"ok": False, "cap_reached": True, "iteration": s["iteration"],
                "max_iterations": s["max_iterations"], "stage": s["stage"],
                "error": f"revision cap reached ({s['iteration']}/{s['max_iterations']}); "
                         "nothing was changed. Ask: approve as-is, stop, or raise the cap "
                         "(set-cap) and repeat this directive."}

    spec = s.get("spec")
    if g == "2":
        s.update(feedback=text, structural_change=structural, spec_is_seed=True)
        s["revision_directives"].append(text)
    elif g == "3":
        s["revision_directives"].append(text)
        if structural:
            s.update(feedback=text, code_feedback=None, structural_change=True)
        else:
            s.update(code_feedback=text, structural_change=False, prior_spec=spec)
    elif g == "4":
        s["revision_directives"].append(text)
        s.update(feedback=text, structural_change=structural, prior_spec=spec)
    elif g == "emit":
        # Automatic retry after a validation failure: transient feedback, functional.
        structural = False
        s.update(feedback=text, structural_change=False, prior_spec=spec)
    s["iteration"] += 1
    # Functional changes go back through reuse (v1's resolve stage included the MCA).
    s["stage"] = "skeleton" if structural else "reuse"
    s["begun"] = None
    if structural:
        s["skeleton_draft"] = None
    _record(s, g if g == "emit" else int(g), "revise", text, structural)
    snapshot_history(session, s, f"gate{g}-revise")
    save_state(session, s)
    return {"ok": True, "next_stage": s["stage"], "structural": structural,
            "iteration": s["iteration"], "max_iterations": s["max_iterations"],
            "cap_reached": False, "next_skill": next_skill(s)}


def cmd_confirm_start(args) -> dict:
    """The user answered Yes to "Start this run?". For a run started at deploy, that answer is the
    deploy choice (the source's Gate 4 may predate the deploy option); it is recorded as such."""
    session = Path(args.session)
    s = load_state(session)
    hist = s.get("history") or []
    first = hist[0] if hist else {}
    target = getattr(args, "deploy", None) or "yes"
    if not (first.get("decision") == "copied" and first.get("gate") == 4 and first.get("deploy") == "pending"):
        if target != "yes":
            raise InputError("--deploy only applies to a run started with --start-at deploy (a session's Gate 4 chooses its target)")
        return {"ok": True, "recorded": None, "stage": s["stage"]}
    if s.get("deploy_choice") in ("yes", "pegasus"):
        return {"ok": True, "recorded": None, "stage": s["stage"], "deploy_choice": s["deploy_choice"]}
    if target == "pegasus":
        check_pegasus(s)
        s["pegasus"] = None
    s["execution"] = _start_execution(s, session, target)  # the target's bundle, from the approved version
    s["deploy_choice"] = target
    where = " (run on Pegasus)" if target == "pegasus" else ""
    _record(s, 4, "deploy-confirmed",
            f'the user answered Yes{where} to "Start this run?" for --start-at deploy; this is the deploy choice '
            f"(the source's Gate 4 recorded: {first.get('source_deploy_choice') or 'no deploy choice, approved before deploying existed'})")
    s["history"][-1]["deploy"] = target
    save_state(session, s)
    return {"ok": True, "recorded": "deploy_choice", "deploy_choice": target, "stage": s["stage"],
            "next_skill": next_skill(s)}


def cmd_set_cap(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    if args.max < 1:
        raise InputError("--max must be >= 1")
    s["max_iterations"] = args.max
    save_state(session, s)
    return {"ok": True, "max_iterations": args.max, "iteration": s["iteration"]}


def cmd_set_stage(args) -> dict:
    """Low-level stage change (stop, and tests). Stages are normally moved by begin/approve."""
    session = Path(args.session)
    s = load_state(session)
    if args.stage == "stopped" and s["stage"] != "stopped":
        s["stopped_from"] = s["stage"]
    s["stage"] = args.stage
    s["begun"] = None
    save_state(session, s)
    out = {"ok": True, "stage": args.stage, "next_skill": next_skill(s)}
    if args.stage == "stopped":
        out.update(resume_commands(s))
    return out


# ── import: start a stage from your own files ────────────────────────────────

IMPORT_PREV_GATE = {"reuse": 1, "resolve": 1, "generate": 2, "emit": 3}
BUNDLE_HEADER = "# Generated by curate-skills"


def strip_bundle_header(code: str) -> str:
    """Drop the 3-line header emit.py adds to bundle functions (and the blank after it)."""
    lines = code.splitlines(keepends=True)
    if lines and lines[0].startswith(BUNDLE_HEADER):
        lines = lines[3:]
        if lines and not lines[0].strip():
            lines = lines[1:]
    return "".join(lines)


def _file_sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _load_full_spec(path: str) -> WorkflowSpec:
    data = read_json_file(path)
    if not isinstance(data, dict):
        raise InputError(f"{path}: expected a WorkflowSpec JSON object")
    data = {**data, "data_store": "S3"}
    try:
        spec = WorkflowSpec.model_validate(data)
    except ValidationError as e:
        raise InputError(f"{path} is not a valid WorkflowSpec:\n{e}") from e
    bad = [n.name for n in spec.nodes if not _IDENT.match(n.name)]
    if bad or not spec.nodes:
        raise InputError(f"{path}: needs nodes with Python-identifier names (bad: {bad})")
    if not spec.entry:
        spec = spec.model_copy(update={"entry": spec.nodes[0].name})
    return spec


def _is_full_spec(data) -> bool:
    return isinstance(data, dict) and any(
        n.get("inputs") or n.get("outputs") or n.get("code") for n in data.get("nodes") or []
        if isinstance(n, dict))


EXISTING_CODE_ALIASES = {"reuse": "keep", "seed": "rewrite"}  # old --functions-as values


def _existing_code_mode(args) -> Optional[str]:
    """--existing-code, or the old --functions-as (hidden alias). Both given must agree."""
    new = getattr(args, "existing_code", None)
    old = EXISTING_CODE_ALIASES.get(getattr(args, "functions_as", None) or "")
    if new and old and new != old:
        raise InputError(f"--existing-code {new} contradicts --functions-as {args.functions_as}; use one")
    return new or old


def _apply_functions(spec: WorkflowSpec, directory: Optional[str], mode: Optional[str],
                     stage: str) -> tuple[WorkflowSpec, list[str], list[str]]:
    """Attach code from --functions files (which override code inside the spec).

    At generate, every function that ends up with code (from a file or inline in the spec,
    e.g. a bundle's spec.json) needs an explicit --existing-code:
      keep    — keep it as is (stub-tested only, no subagents)
      rewrite — regenerate each function starting from it
      ignore  — drop it and generate from scratch
    Nothing is used silently as a seed.
    """
    d = Path(directory) if directory else None
    if d is not None and not d.is_dir():
        raise InputError(f"--functions {directory} is not a directory")
    if mode == "ignore" and d is not None:
        raise InputError("--existing-code ignore drops all code, so --functions has no effect; "
                         "leave out --functions, or choose keep or rewrite")
    from_files, inline, undecided, nodes = [], [], [], []
    for n in spec.nodes:
        f = d / f"{n.name}.py" if d is not None else None
        update: dict = {}
        if f is not None and f.exists():
            update["code"] = strip_bundle_header(f.read_text())
            from_files.append(n.name)
        elif n.code:
            inline.append(n.name)
        has_code = bool(update.get("code") or n.code)
        if stage == "generate" and has_code:
            if mode == "keep":
                update.update(source="cached", origin_kind="import", origin_name=n.name)
            elif mode == "rewrite":
                update.update(source="adapt", origin_kind="import", origin_name=n.name)
            elif mode == "ignore":
                update.update(code=None, source="new", origin_kind=None, origin_name=None,
                              catalog_id=None)
            else:
                undecided.append(n.name)
        nodes.append(n.model_copy(update=update) if update else n)
    if undecided:
        where = " and ".join(x for x, ok in (("--functions", from_files), ("the spec itself", inline)) if ok)
        raise NeedsChoice(
            f"function(s) {', '.join(undecided)} already have code (from {where}). Say what to do "
            "with it: --existing-code keep (keep it as is; stub-tested only, no subagents), "
            "--existing-code rewrite (regenerate each function starting from it) or "
            "--existing-code ignore (drop it and generate from scratch).",
            "existing_code", EXISTING_CODE_OPTIONS, functions=undecided, flag="--existing-code")
    return spec.model_copy(update={"nodes": nodes}), from_files, inline


def cmd_import(args) -> dict:
    stage = args.stage
    if stage == "deploy":
        raise InputError("deploying needs a version approved at Gate 4: start a run of it with --start-at deploy "
                         "--workflow <workflow-id> (or --from-run <session_id>), or import at emit and approve Gate 4")
    if stage == "monitor":
        raise InputError("monitoring watches a deployed run: /curate-skills:curate-monitor --run <workflow-id>/<run-id>")
    if stage == "finalize":
        raise InputError("starting at finalize from files is not supported: a bundle has no stub-test "
                         "results, so nothing could be saved as verified. Use --run on the run that "
                         "built it, or import at generate with --existing-code keep")
    if args.review and stage not in ("reuse", "generate", "emit"):
        raise InputError(f"--review stops at the gate before {stage}; {stage} has none "
                         "(use it when importing at reuse, generate or emit)")
    if _existing_code_mode(args) and stage != "generate":
        raise InputError("--existing-code only applies when starting at generate")
    src = args.from_file
    if not Path(src).is_file():
        raise InputError(f"{src} not found")

    warnings: list[str] = []
    data = None if stage == "skeleton" else read_json_file(src)
    if stage == "skeleton":
        request = Path(src).read_text().strip()
        if not request:
            raise InputError(f"{src} is empty")
    elif args.request_file:
        request = Path(args.request_file).read_text().strip()
    else:
        name = (data or {}).get("name", "workflow") if isinstance(data, dict) else "workflow"
        desc = (data or {}).get("description", "") if isinstance(data, dict) else ""
        request = f"{name}: {desc}".strip().rstrip(":")
        warnings.append("no sketch given: the request text was built from the spec's name and "
                        "description (pass --request-file to use your own)")

    session, s, out = _new_run(args, request, run_id_hint=Path(src).stem)
    try:
        detail = _import_into(session, s, stage, src, data, args, warnings)
    except Exception:
        shutil.rmtree(session, ignore_errors=True)
        raise
    s = load_state(session)
    out.update(stage=s["stage"], next_skill=next_skill(s), warnings=warnings, **detail)
    return out


def _import_into(session: Path, s: dict, stage: str, src: str, data, args, warnings: list[str]) -> dict:
    ns = argparse.Namespace
    gate = IMPORT_PREV_GATE.get(stage)
    if stage == "skeleton":
        _record(s, 0, "imported", src)
        s["history"][-1]["sha256"] = _file_sha(src)
        save_state(session, s)
        return {}

    if stage in ("reuse", "resolve"):
        if _is_full_spec(data):
            if args.review:
                raise InputError("--review needs a skeleton.json (no inputs/outputs); this file is a "
                                 "full WorkflowSpec, which is imported as a seed")
            spec = _load_full_spec(src)
            s.update(spec=dump(spec), spec_is_seed=True, stage="reuse")
            warnings.append("full WorkflowSpec imported as a seed for reuse (inputs/outputs kept)")
        else:
            work = session / "work" / "skeleton.json"
            work.write_text(json.dumps(data, indent=2))
            res = cmd_skeleton(ns(session=str(session), json=str(work)))
            if not res["ok"]:
                raise InputError(f"{src}: {res['error']}")
            if args.review:
                return {"review": "gate1"}
            cmd_approve(ns(session=str(session), gate=1))
            s = load_state(session)
        _record(s, 1, "imported", src)
        s["history"][-1]["sha256"] = _file_sha(src)
        s["begun"] = None
        save_state(session, s)
        if stage == "reuse":
            return {}
        if not args.candidates:
            raise InputError("starting at resolve needs --candidates candidates.json "
                             "(the reuse decisions, as written by curate-reuse)")
        res = cmd_apply_candidates(ns(session=str(session), json=args.candidates, strict=True))
        s = load_state(session)
        _record(s, "reuse", "imported", args.candidates)
        s["history"][-1]["sha256"] = _file_sha(args.candidates)
        save_state(session, s)
        return {"candidates": res["candidates"]}

    # generate / emit: a full spec, optionally with function files.
    spec = _load_full_spec(src)
    mode = _existing_code_mode(args) if stage == "generate" else None
    spec, found, inline = _apply_functions(spec, args.functions, mode, stage)
    s["spec"] = dump(spec)
    s["enriched_spec"] = None
    problems = [p for p in require_problems(s, stage, env={"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"})]
    if problems:
        raise InputError(f"{src} is not enough to start {stage}: " + "; ".join(problems))
    if stage == "emit":
        warnings.append("imported code has not been stub-tested, so wda-finalize will not save it; "
                        "import at generate with --existing-code keep to verify it")
    s["stage"] = f"gate{gate}"
    _record(s, gate, "imported", src)
    s["history"][-1]["sha256"] = _file_sha(src)
    save_state(session, s)
    if not args.review:
        cmd_approve(ns(session=str(session), gate=gate))
    return {"functions_imported": found, "inline_code": inline,
            "existing_code": mode if found or inline else None}


# ── start: /curate --start-at with typed sources ─────────────────────────────

VERSION_OUTPUTS = ("workflow_id", "workflow_version", "draft_hash", "version_dir", "version_hash",
                   "version_reused", "workflow_content_hash")  # set when Gate 4 publishes the draft

# Which gate's approval a start point builds on, and the stage that owns that gate.
START_GATE = {"reuse": 1, "resolve": 2, "generate": 2, "emit": 3, "deploy": 4, "finalize": 4}
GATE_OWNER = {1: "skeleton", 2: "resolve", 3: "generate", 4: "emit"}
# Fields copied from the approval snapshot (besides spec), per start point.
START_COPY = {
    "reuse": (),
    "resolve": ("enriched_spec", "enriched_basis", "spec_basis", "candidates", "catalog_sources", "adaptation_notes"),
    "generate": ("enriched_spec", "spec_basis", "catalog_sources", "adaptation_notes"),
    "emit": ("enriched_spec", "spec_basis", "mga", "catalog_sources", "adaptation_notes"),
    "finalize": ("enriched_spec", "spec_basis", "mga", "validation", "draft_dir", "draft_spec_hash",
                 "catalog_sources", "adaptation_notes") + VERSION_OUTPUTS,
}
INIT_FLAGS = ("user_model", "context_file", "catalog_dir", "config_catalog_dir", "mga_retries",
              "config_mga_retries", "reuse_search", "config_reuse_search", "project_dir")


def _find_run(ref: str, project: Path) -> Path:
    """A session: its folder or its id (.curate/sessions/, or .curate/runs/ from before)."""
    import ids
    p = Path(ref).expanduser()
    if (p / "state.json").is_file():
        return p.resolve()
    d = ids.session_dir(project, ref)
    if d is not None:
        return d.resolve()
    close = sorted(d.name for d in ids.session_dirs(project) if ref in d.name)
    if close:
        raise InputError(f"no session is exactly {ref!r}; did you mean one of: {', '.join(close)}? "
                         "Give the full session id (or the session's folder)")
    raise InputError(f"no session {ref!r} in {ids.sessions_root(project)} (give a session id from this project, "
                     "or a session folder)")


def _superseded_by(history: list, approval_index: int, gate: int) -> Optional[dict]:
    """A later change request or rewind that sent the run back before `gate`."""
    owner = STAGE_NAMES.index(GATE_OWNER[gate])
    for h in history[approval_index + 1:]:
        target = None
        if h.get("decision") == "revise":
            target = "skeleton" if h.get("structural") else "reuse"
        elif h.get("decision") == "rewind":
            m = re.match(r"to (\w+)", h.get("text") or "")
            target = m.group(1) if m else None
        if target and STAGE_NAMES.index(target) <= owner:
            return h
    return None


def _redoes(at: str) -> list[str]:
    """The stages a run started at `at` goes through; deploy only if chosen at Gate 4."""
    cond = {"deploy": "deploy (if chosen at Gate 4)", "monitor": "monitor (if deployed)"}
    return [cond[n] if n in cond and at not in ("deploy", "monitor") else n
            for n in STAGE_NAMES[STAGE_NAMES.index(at):]]


def _start_from_run(args, at: str) -> dict:
    project = Path(args.project_dir or ".").resolve()
    src = _find_run(args.from_run, project)
    st = json.loads((src / "state.json").read_text())  # read only: no lock, nothing written
    if st.get("schema_version", 1) < SCHEMA_VERSION:
        raise InputError(f"run {st.get('run_id')} was made by curate-skills v1; start from it with the "
                         "v1 plugin (the curate-v1 worktree)")
    gate = START_GATE[at]
    history = st.get("history") or []
    approvals = [i for i, h in enumerate(history) if h.get("gate") == gate and h.get("decision") == "approve"]
    if not approvals:
        raise InputError(f"session {st['run_id']} never approved Gate {gate}, which starting at {at} builds on "
                         f"(the session is at stage {st['stage']}); approve Gate {gate} in that session first, "
                         "or start at an earlier stage")
    sup = _superseded_by(history, approvals[-1], gate)
    if sup:
        raise InputError(f"session {st['run_id']}'s last Gate {gate} approval was superseded by a later "
                         f"{sup['decision']} at gate {sup['gate']} ({(sup.get('text') or '')[:80]!r}) and "
                         f"Gate {gate} was not approved again; finish that in session {st['run_id']}, or start "
                         "at an earlier stage")
    snaps = sorted((src / "history").glob(f"*-gate{gate}-approve.json"))
    if not snaps:
        raise InputError(f"session {st['run_id']} has no Gate {gate} approval snapshot in history/")
    snap_path = snaps[-1]
    snap = json.loads(snap_path.read_text())
    if not snap.get("spec"):
        raise InputError(f"{snap_path.name} has no approved spec")
    spec = spec_of(snap["spec"])
    copied = {f: snap.get(f) for f in START_COPY[at] if snap.get(f) not in (None, {}, [])}
    if snap.get("workflow_id") or st.get("workflow_id"):  # the approved version
        _check_copied_version(st, snap, copied)
    elif at == "finalize":
        import execution as X
        raise InputError(X.pre_version(st))
    code_from = None
    if at == "generate":
        spec, code_from = _code_from_gate3(args, st, src, history, approvals[-1], spec)
    preview = {
        "source": {"kind": "run", "run_id": st["run_id"], "run_dir": str(src),
                   "source_stage_now": st["stage"]},
        "uses": f"history/{snap_path.name} (the latest Gate {gate} approval)"
                + (f"; code from history/{code_from.name} (the latest Gate 3 approval)" if code_from else ""),
        "workflow": spec.name,
        "functions": [{"name": n.name, "source": n.source, "has_code": bool(n.code),
                       "stub_test": ((snap.get("mga") or {}).get(n.name) or {}).get("status")
                       if at in ("emit", "finalize") else None} for n in spec.nodes],
        "copies": ["approved spec"] + sorted(copied) + ["sketch, attachments and standing change requests"],
        "redoes": _redoes(at),
        "settings": _preview_settings(args),
    }
    if args.dry_run:
        return preview
    session, s, out = _new_run(args, snap.get("user_request") or st.get("user_request") or spec.name,
                           run_id_hint=spec.name)
    s["user_models"] = snap.get("user_models") or []
    s["context_files"] = snap.get("context_files") or []
    s["revision_directives"] = list(snap.get("revision_directives") or [])
    s["spec"] = dump(spec)
    s.update(copied)
    if st.get("workflow_name"):  # a run started from another is a version of the same workflow
        s["workflow_name"] = st["workflow_name"]
        s["workflow_lineage"] = {"from_run": st.get("run_id"), "workflow_id": st.get("workflow_id")}
    s["stage"] = PIPELINE[STAGE_NAMES.index(at)][1][0]
    s["begun"] = None
    _record(s, gate, "copied", f"from session {st['run_id']}")
    s["history"][-1].update(from_run=st["run_id"], snapshot=snap_path.name,
                            sha256=hashlib.sha256(snap_path.read_bytes()).hexdigest())
    if code_from:
        s["history"][-1].update(code_snapshot=code_from.name, existing_code=args.existing_code,
                                code_sha256=hashlib.sha256(code_from.read_bytes()).hexdigest())
    save_state(session, s)
    return {**out, **preview, "stage": s["stage"], "next_skill": next_skill(s)}


def _find_execution(ref: str, project: Path) -> Optional[Path]:
    """A run named by its folder, <workflow-id>/<run-id> or (if no session has that
    id) its run id; None if `ref` names none. Execution folders from before runs had their
    own state (a manifest.json, no state.json) count too."""
    import ids

    def is_ex(d: Path) -> bool:
        if (d / "state.json").is_file():
            return runstate.is_execution(runstate.read_state(d))
        return (d / "manifest.json").is_file() and d.parent.name == "runs"
    p = Path(ref).expanduser()
    if p.is_dir() and ((p / "state.json").is_file() or (p / "manifest.json").is_file()):
        return p.resolve() if is_ex(p) else None
    if ref.count("/") == 1:
        d = ids.execution_dir(project, *ref.strip("/").split("/"))
        return d if d.is_dir() and is_ex(d) else None
    if ids.session_dir(project, ref) is not None:
        return None
    found = [d for root in ids.workflow_roots(project) for d in sorted(root.glob(f"*/runs/{ref}")) if is_ex(d)]
    return found[0] if len(found) == 1 else None


def _deploy_source(args, project: Path) -> tuple[str, Optional[dict], Optional[Path]]:
    """(workflow ID, source state, source run folder) for --start-at deploy: --workflow names the
    version; --from-run any run that has one (the session that approved it, a run copied from
    it, or a run of it)."""
    import ids
    if getattr(args, "workflow", None):
        try:
            ids.parse_workflow_id(args.workflow)
        except ids.IdError as e:
            raise InputError(str(e)) from e
        return args.workflow, None, None
    ex = _find_execution(str(args.from_run), project)
    if ex is not None:
        st = runstate.read_state(ex) if (ex / "state.json").is_file() else \
            {"workflow_id": ex.parent.parent.name, "run_id": ex.name, "reference": f"{ex.parent.parent.name}/{ex.name}"}
        return st["workflow_id"], st, ex
    p = _find_run(args.from_run, project)
    st = runstate.read_state(p)
    if st.get("schema_version", 1) < SCHEMA_VERSION:
        raise InputError(f"run {st.get('run_id')} was made by curate-skills v1; start from it with the "
                         "v1 plugin (the curate-v1 worktree)")
    if st.get("workflow_id"):
        return st["workflow_id"], st, p
    history = st.get("history") or []
    approvals = [i for i, h in enumerate(history) if h.get("gate") == 4 and h.get("decision") == "approve"]
    if approvals and not _superseded_by(history, approvals[-1], 4):
        snaps = sorted((p / "history").glob("*-gate4-approve.json"))
        snap = json.loads(snaps[-1].read_text()) if snaps else {}
        if snap.get("workflow_id"):
            return snap["workflow_id"], {**st, **{k: snap.get(k) for k in ("workflow_id", "version_hash", "spec")}}, p
    if st.get("bundle_dir") and (not approvals or not _superseded_by(history, approvals[-1], 4)):
        import execution as X
        raise InputError(X.pre_version(st))
    if not approvals:
        raise InputError(f"session {st['run_id']} has no approved workflow version (it never approved Gate 4; the "
                         f"session is at stage {st['stage']}); approve Gate 4 in that session first, or start at an "
                         "earlier stage")
    sup = _superseded_by(history, approvals[-1], 4)
    raise InputError(f"session {st['run_id']}'s last Gate 4 approval was superseded by a later "
                     f"{(sup or {}).get('decision')} and Gate 4 was not approved again; finish that in session "
                     f"{st['run_id']}, or start at an earlier stage")


def _start_deploy(args) -> dict:
    """--start-at deploy: a new run of an approved version, standing alone (no generation
    run): workflows/<workflow-id>/runs/<run-id>/. It builds with the spec Gate 4 approved
    (the version's approved.json, or for an older version the run that approved it), goes through
    "Start this run?", deploy and monitor, and ends at Gate 5 (nothing is saved: the version was
    published and saved by the run that approved it)."""
    import execution as X
    import ids
    project = Path(args.project_dir or ".").resolve()
    wid, src, src_dir = _deploy_source(args, project)
    vdir = ids.version_dir(project, wid)
    if not (vdir / "workflow.yml").is_file():
        raise InputError(f"version {wid} is not in this project ({vdir})")
    vhash = ids.version_hash(vdir)
    if src and src.get("version_hash") and src["version_hash"] != vhash:
        raise InputError(f"the approved version {wid} changed after it was published; it cannot be used")
    try:
        X.load_workflow(vdir, deploy=True)  # refuses a version published before curate:name, before a run opens
    except X.ExecutionError as e:
        raise InputError(str(e)) from e
    # the spec: the version's approved.json; for a version published before it, the source run's
    # (a run of a session: that run's), else the run in this project that approved it
    try:
        a = X.approved_from_version(vdir, wid)  # checked against the version; refused if edited
    except X.ExecutionError as e:
        raise InputError(str(e)) from e
    cand = src
    gen_dir = ((src or {}).get("session") or {}).get("dir")
    if src and not src.get("spec") and gen_dir and (Path(gen_dir) / "state.json").is_file():
        cand = runstate.read_state(gen_dir)
    if a is not None:
        spec_d, where = a["spec"], f"{wid}/{ids.APPROVED}"
    elif cand and cand.get("spec") and cand.get("workflow_id") == wid:
        spec_d, where = cand["spec"], (f"run {cand['reference']}" if cand.get("reference") else f"session {cand.get('run_id')}")
    else:
        try:
            spec_d, where = X.approved_spec(project, wid, vdir)
        except X.ExecutionError as e:
            raise InputError(str(e)) from e
    spec = spec_of(spec_d)
    # a version copied here by hand, without the marker of workflows/: runs there would not be found by
    # their id, or listed, and publishing would be refused. Its approved.json checked out, so mark it.
    unmarked = vdir.parent == ids.workflows_root(project) and not ids.is_curate_root(vdir.parent)
    if unmarked:
        problem = ids.unmarked_problem(project) if a is not None else (
            f"{vdir.parent} has no {ids.WORKFLOWS_MARKER} file and {wid} has no {ids.APPROVED}, so it cannot be checked; "
            f"if the folder is CURATE's own, put back an empty {ids.WORKFLOWS_MARKER} file in it")
        if problem:
            raise InputError(problem)
    name, version = ids.parse_workflow_id(wid)
    from_run = (src or {}).get("run_id")
    preview = {
        "source": {"kind": "workflow", "workflow_id": wid, "run_id": from_run,
                   "path": str(vdir)} if not src else
                  {"kind": "run", "run_id": src.get("reference") or from_run, "run_dir": str(src_dir),
                   "source_stage_now": src.get("stage") or "—"},
        "uses": f"version {wid} (`{vdir}`), the spec from {where}",
        "workflow": spec.name,
        "functions": [{"name": n.name, "source": n.source, "has_code": bool(n.code), "stub_test": None}
                      for n in spec.nodes],
        "copies": [f"the approved version {wid}"],
        "redoes": ["deploy", "monitor", "Gate 5 (nothing is saved: the version is already published)"],
        "settings": {},
        **({"warnings": [f"`{vdir.parent}` had no {ids.WORKFLOWS_MARKER} file (the version was copied here); starting "
                         "adds it, and a .gitignore if there is none"]} if unmarked else {}),
        **({"imported": imported} if (imported := _imported_note(project, wid, vhash)) else {}),
        "faasr": faasr_destination(wid),
    }
    if args.dry_run:
        return preview
    if unmarked:
        ids.adopt_workflows_root(project)
    rid, d = X.reserve_execution(project, wid)
    ref = ids.reference(wid, rid)
    first = {"gate": 4, "decision": "copied", "structural": None, "ts": _now(),
             "text": f"version {wid}" + (f", from run {src['reference']}" if src and src.get("reference") else
                                       f", from session {from_run}" if src else ""),
             "from_run": from_run, "workflow_id": wid, "spec_from": where, "deploy": "pending",
             "source_deploy_choice": (src or {}).get("deploy_choice")}
    state = {
        "schema_version": SCHEMA_VERSION, "kind": "execution", "run_id": rid, "reference": ref,
        "created": _now(), "project_dir": str(project), "run_dir": str(d),
        "workflow_name": name, "workflow_id": wid, "workflow_version": version, "version_dir": str(vdir),
        "version_hash": vhash, "workflow_content_hash": ids.draft_content_hash(vdir),
        "spec": spec_d, "spec_from": where, "session": None, "from_run": from_run,
        "stage": "deploy", "stopped_from": None, "begun": None, "iteration": 0,
        "max_iterations": DEFAULT_MAX_ITERATIONS, "history": [first],
        "deploy_choice": None, "execution": None, "deploy": None, "pegasus": None, "monitor": None,
    }
    save_state(d, state)
    return {"ok": True, "run": str(d), "run_id": rid, "reference": ref, **preview, "stage": "deploy",
            "next_skill": next_skill(state)}


def _imported_note(project: Path, wid: str, vhash: str) -> list[str]:
    """For "Start this run?": a version rebuilt from the catalog says which of its functions were imported
    from another catalog and whether each was stub-tested here (catalog_rebuild.start_lines). Never blocks."""
    try:
        import catalog_rebuild
        return catalog_rebuild.start_lines(project, wid, vhash)
    except Exception as e:  # noqa: BLE001 — the question is asked anyway
        return [f"whether its functions were imported from another catalog could not be read ({e})"]


def _check_copied_version(st: dict, snap: dict, copied: dict) -> None:
    """A run started from a versioned run builds on its published version: it must still be there,
    unchanged (versions are never edited)."""
    import ids
    wid = snap.get("workflow_id") or st.get("workflow_id")
    vdir = Path(snap.get("version_dir") or st.get("version_dir") or "")
    vhash = snap.get("version_hash") or st.get("version_hash")
    if not (vdir / "workflow.yml").is_file():
        raise InputError(f"the approved version {wid} is missing ({vdir}); start from a session whose version is there")
    if ids.version_hash(vdir) != vhash:
        raise InputError(f"the approved version {wid} changed after it was published; it cannot be used")
    for k in VERSION_OUTPUTS:
        if snap.get(k) is not None or st.get(k) is not None:
            copied[k] = snap.get(k) if snap.get(k) is not None else st.get(k)
    copied.pop("bundle_hash", None)


def _code_from_gate3(args, st: dict, src: Path, history: list, gate2_index: int,
                     spec: WorkflowSpec) -> tuple[WorkflowSpec, Optional[Path]]:
    """Starting generate from a run whose Gate 3 was approved: its code needs a choice.

    keep / rewrite put the code of the latest Gate 3 approval onto the Gate 2 spec (by function
    name); ignore (or no approved code) generates every function from scratch. Never silent.
    """
    mode = args.existing_code
    g3 = [i for i, h in enumerate(history) if h.get("gate") == 3 and h.get("decision") == "approve"
          and i > gate2_index]
    snaps = sorted((src / "history").glob("*-gate3-approve.json"))
    usable = bool(g3) and not _superseded_by(history, g3[-1], 3) and bool(snaps)
    if not usable:
        if mode in ("keep", "rewrite"):
            raise InputError(f"session {st['run_id']} has no approved code to {mode} (its Gate 3 was never "
                             "approved after its last Gate 2 approval, or a later change superseded it); "
                             "leave out --existing-code to generate every function, or start from a "
                             "bundle with --from-bundle <folder> --existing-code keep")
        return spec, None
    code = {n.name: n.code for n in spec_of(json.loads(snaps[-1].read_text())["spec"]).nodes if n.code}
    if mode is None:
        names = [n.name for n in spec.nodes if code.get(n.name)]
        raise NeedsChoice(
            f"session {st['run_id']}'s approved Gate 3 has code for {', '.join(names)}. Say what to do with "
            "it: --existing-code keep (keep it as is; stub-tested only, no subagents — then ask for a "
            "change to one function at Gate 3), --existing-code rewrite (regenerate each function "
            "starting from it) or --existing-code ignore (generate every function from scratch).",
            "existing_code", EXISTING_CODE_OPTIONS, functions=names, flag="--existing-code")
    if mode == "ignore":
        return spec, None
    nodes = [n.model_copy(update={"code": code[n.name]}) if code.get(n.name) else n for n in spec.nodes]
    spec, _, _ = _apply_functions(spec.model_copy(update={"nodes": nodes}), None, mode, "generate")
    return spec, snaps[-1]


def _preview_settings(args) -> dict:
    cat, cat_src = catalog_store.resolve_catalog_dir(args.catalog_dir, None, args.config_catalog_dir)
    retries, r_src = resolve_setting(args.mga_retries, "CURATE_MGA_RETRIES", args.config_mga_retries,
                                     DEFAULT_MGA_RETRIES, _retries)
    mode, m_src = stubtest_mode()
    search, s_src = reuse_search(getattr(args, "reuse_search", None), getattr(args, "config_reuse_search", None))
    return shown_settings({"catalog_dir": {"value": str(cat), "source": cat_src},
                           "mga_max_retries": {"value": retries, "source": r_src},
                           "reuse_search": {"value": search, "source": s_src},
                           "stubtest_mode": {"value": mode, "source": m_src}})


def _import_args(args, at: str, from_file: str):
    ns = argparse.Namespace(stage=at, from_file=from_file, candidates=args.candidates,
                            functions=args.functions, functions_as=None,
                            existing_code=args.existing_code, review=False,
                            request_file=args.request_file)
    for f in INIT_FLAGS:
        setattr(ns, f, getattr(args, f, None))
    return ns


def _start_via_import(args, at: str, from_file: str, kind: str, label: str) -> dict:
    if not args.dry_run:
        out = cmd_import(_import_args(args, at, from_file))
        session = Path(out["run"])
        s = load_state(session)
        s["history"][-1].update(source_kind=kind, source=label)
        save_state(session, s)
        spec = spec_of(s.get("spec"))
        return {**out, "source": {"kind": kind, "path": label}, "uses": from_file,
                "workflow": spec.name if spec else None,
                "functions": [{"name": n.name, "source": n.source, "has_code": bool(n.code)}
                              for n in (spec.nodes if spec else [])],
                "redoes": _redoes(at)}
    # Dry run: do the same import in a throwaway project, report it, and remove it.
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ns = _import_args(args, at, from_file)
        ns.project_dir = tmp
        out = cmd_import(ns)
        s = load_state(Path(out["run"]))
        spec = spec_of(s["spec"])
        return {"source": {"kind": kind, "path": label}, "uses": from_file,
                "workflow": spec.name if spec else None,
                "functions": [{"name": n.name, "source": n.source, "has_code": bool(n.code)}
                              for n in (spec.nodes if spec else [])],
                "settings": out["settings"], "warnings": out.get("warnings", []),
                "redoes": _redoes(at)}


def cmd_start(args) -> dict:
    """/curate --start-at: a NEW run from one typed source; the source is never changed."""
    at = args.at
    sources = [n for n, v in (("--from-run", args.from_run), ("--from-bundle", args.from_bundle),
                              ("--from-file", args.from_file), ("--sketch-file", args.sketch_file),
                              ("--workflow", getattr(args, "workflow", None))) if v]
    if len(sources) != 1:
        raise InputError("give exactly one source: --from-run <run_id>, --from-bundle <folder>, "
                         f"--from-file <file>, --sketch-file <file> or (deploy) --workflow <workflow-id> "
                         f"(got {sources or 'none'})")
    if getattr(args, "workflow", None) and at != "deploy":
        raise InputError("--workflow starts a deploy of that version: use it with --start-at deploy")
    if args.existing_code and at != "generate":
        raise InputError("--existing-code only applies when starting at generate")
    if args.sketch_file:
        if at != "skeleton":
            raise InputError(f"a sketch starts at skeleton, not {at}")
        out = _start_via_import(args, "skeleton", args.sketch_file, "sketch", args.sketch_file)
    elif args.from_file:
        out = _start_via_import(args, at, args.from_file, "file", args.from_file)
    elif at == "monitor":
        raise InputError("monitoring is not a start point: it watches a run that was deployed — "
                         "/curate-skills:curate-monitor --run <run_id> (or deploy again with --start-at deploy)")
    elif at == "deploy" and not (args.from_run or getattr(args, "workflow", None)):
        raise InputError("deploying starts from an approved version: --start-at deploy --workflow <workflow-id>, "
                         "or --from-run <run_id> (a bundle or file has no Gate 4 approval)")
    elif at == "deploy":
        out = _start_deploy(args)
    elif args.from_bundle:
        if at not in ("generate", "emit"):
            raise InputError(f"a bundle can start generate or emit, not {at}: it has no gate history "
                             "(start from the run that built it with --from-run instead)")
        spec_file = Path(args.from_bundle) / "spec.json"
        if not spec_file.is_file():
            raise InputError(f"{args.from_bundle} is not a curate bundle (no spec.json)")
        data = read_json_file(str(spec_file))
        if not any(n.get("code") for n in data.get("nodes") or []):
            raise InputError(f"the bundle's spec.json has no code; start from a spec with --from-file instead")
        out = _start_via_import(args, at, str(spec_file), "bundle", str(Path(args.from_bundle).resolve()))
    else:
        if at == "skeleton":
            raise InputError("starting at skeleton needs a sketch (--sketch or --sketch-file)")
        out = _start_from_run(args, at)
    new_state = load_state(out["run"]) if out.get("run") and (Path(out["run"]) / "state.json").is_file() else None
    extra = {"start_options": start_deploy_options(new_state)} if at == "deploy" else {}
    summary = start_summary(at, out) + (pegasus_images_note(new_state) if at == "deploy" else "")
    if args.dry_run:
        return {"ok": True, "dry_run": True, "start_at": at, **out, "summary": summary, **extra}
    return {"ok": True, "start_at": at, **out, "summary": summary, **extra}


def pegasus_images_note(s: dict | None) -> str:
    """For "Start this run?": the Pegasus image plan, read-only ("" when it cannot run on Pegasus)."""
    try:
        P = _pegasus()
        st = P.effective(s or {})
        p = P.plan(s, st) if s and s.get("spec") else {"ok": False}
        return f"\n\nIf it runs on Pegasus: {P.images_line(p, st)}." if p["ok"] else ""
    except Exception:  # noqa: BLE001 — never block the question on the note
        return ""


def start_deploy_options(s: dict | None = None) -> list[str]:
    """"Start this run?" for --start-at deploy: the answer is also where it runs (confirm-start
    --deploy yes|pegasus). The Pegasus label names the target and its step images, as at Gate 4."""
    label, _ = pegasus_option(s)
    peg = label.replace("Approve & run on Pegasus", "Yes, run on Pegasus")
    return ["Yes, deploy to FaaSr (cloud)", peg, "Stop"]


def faasr_destination(wid: str) -> str:
    """For "Start this run?": where a FaaSr run of version `wid` would go, from the user's own settings (the
    repo and bucket), the workflow ID (the deployment and its run's folder) and the FaaSr labels (the secrets
    it reads); nothing comes from the version's approved.json."""
    import emit
    env = {v: os.environ.get(v, "").strip() for v in ("FAASR_GH_USERNAME", "FAASR_ACTION_REPO", "FAASR_ACTION_BRANCH",
                                                       "FAASR_S3_BUCKET", "FAASR_S3_ENDPOINT")}
    unset = lambda v: f"<{v} not set>"  # noqa: E731
    repo = (f"{env['FAASR_GH_USERNAME'] or unset('FAASR_GH_USERNAME')}/{env['FAASR_ACTION_REPO'] or unset('FAASR_ACTION_REPO')}")
    try:
        labels = emit.faasr_labels()
    except ValueError as e:
        return f"FaaSr: cannot be deployed: {e}"
    name = wid + os.environ.get("CURATE_DEPLOY_NAME_SUFFIX", "").strip()
    c, d = labels["compute_target"], labels["data_store"]
    return (f"FaaSr: repo {repo} (branch {env['FAASR_ACTION_BRANCH'] or 'main'}) · data store {d}: bucket "
            f"{env['FAASR_S3_BUCKET'] or unset('FAASR_S3_BUCKET')} at {env['FAASR_S3_ENDPOINT'] or 'the AWS default endpoint'} · "
            f"folder {name}/<run id>/ · secrets {c}_PAT, {d}_AccessKey, {d}_SecretKey")


def start_summary(at: str, p: dict) -> str:
    """What `start` will use, as markdown for /curate to print before starting."""
    src = p.get("source") or {}
    if src.get("kind") == "run":
        source = (f"{'run' if '/' in str(src['run_id']) else 'session'} `{src['run_id']}` (now at stage "
                  f"`{src['source_stage_now']}`; it will not be changed)")
    else:
        source = f"{src.get('kind')} `{src.get('path')}` (will not be changed)"
    what = "run" if at == "deploy" else "session"  # --start-at deploy opens a run; any other stage a session
    title = (f"**Start at {at} — new {what} `{p.get('reference') or p['run_id']}`**" if p.get("run_id")
             else f"**Start at {at} — a new {what}**")
    lines = [title, "", f"- Source: {source}", f"- Uses: {p.get('uses') or src.get('path')}"]
    fns = p.get("functions") or []
    with_code = [f["name"] for f in fns if f.get("has_code")]
    tested = [f"{f['name']} ({f['stub_test']})" for f in fns if f.get("stub_test")]
    lines.append(f"- Workflow: `{p.get('workflow')}`, {len(fns)} functions — "
                 + (f"with code: {', '.join(with_code)}" if with_code else "no code (it will be generated)"))
    if tested:
        lines.append(f"- Stub-test results copied: {', '.join(tested)}")
    if at == "generate" and fns:
        kept = [f["name"] for f in fns if f.get("has_code") and f.get("source") in ("catalog", "cached")]
        made = [f["name"] for f in fns if f["name"] not in kept]
        lines.append("- Generate: " + "; ".join(x for x in (
            f"keeps {', '.join(kept)} (stub-tested only, no subagent)" if kept else "",
            (f"writes {', '.join(made)} with a subagent each" if made else "")) if x)
            + (" — to change one kept function, ask for it at Gate 3" if kept else ""))
    if p.get("copies"):
        lines.append(f"- Copies: {', '.join(p['copies'])}")
    lines.append(f"- Redoes: {' → '.join(p.get('redoes') or [])}")
    st = p.get("settings") or {}
    if st:
        lines.append("- Settings: " + ", ".join(f"{k} = {v['value']} ({v['source']})" for k, v in st.items()))
    if p.get("faasr"):
        lines.append("- " + p["faasr"].replace("/<run id>/", f"/{p['run_id']}/" if p.get("run_id") else "/<run id>/"))
    if p.get("imported"):
        lines.append("- Imported from another catalog (code written elsewhere):")
        lines += [f"  - {x}" for x in p["imported"]]
    lines += [f"- Note: {w}" for w in p.get("warnings") or []]
    return "\n".join(lines)


# ── stages: next / require / begin / end ─────────────────────────────────────

# Fields a stage (and everything after it) produces; cleared on a fresh entry.
DEPLOY_OUTPUTS = ("bundle_hash", "deploy_choice", "deploy", "monitor", "pegasus", "execution") + VERSION_OUTPUTS
STAGE_OUTPUTS = {
    "skeleton": ("enriched_spec", "enriched_basis", "spec_basis", "candidates", "mga",
                 "validation", "bundle_dir", "draft_dir", "draft_problems", "draft_spec_hash") + DEPLOY_OUTPUTS,
    "reuse": ("enriched_spec", "enriched_basis", "spec_basis", "candidates", "mga",
              "validation", "bundle_dir", "draft_dir", "draft_problems", "draft_spec_hash") + DEPLOY_OUTPUTS,
    "resolve": ("spec_basis", "mga", "validation", "bundle_dir", "draft_dir", "draft_problems", "draft_spec_hash") + DEPLOY_OUTPUTS,
    "generate": ("mga", "validation", "bundle_dir", "draft_dir", "draft_problems", "draft_spec_hash") + DEPLOY_OUTPUTS,
    "emit": ("validation", "bundle_dir", "draft_dir", "draft_problems", "draft_spec_hash") + DEPLOY_OUTPUTS,
    "deploy": ("monitor",),  # what was deployed stays recorded (the deploy log is in <run>/deploy/)
    "monitor": (),
    "finalize": (),
}
_EMPTY = {"mga": {}, "candidates": []}
OPTIONAL_OUTPUTS = ("pegasus", "draft_dir", "draft_problems", "draft_spec_hash", "execution") + VERSION_OUTPUTS  # pegasus: Pegasus target only;
# the draft and version fields are absent in runs made before workflow versions


def stage_index(stage_value: str) -> Optional[int]:
    if stage_value == "done":
        return len(PIPELINE)
    for i, (_, values, _) in enumerate(PIPELINE):
        if stage_value in values:
            return i
    return None


def _current_index(s: dict) -> Optional[int]:
    if s["stage"] == "stopped":
        return stage_index(s.get("stopped_from") or "")
    return stage_index(s["stage"])


def skill_for(name: str) -> str:
    return f"{PLUGIN}:" + next(p[2] for p in PIPELINE if p[0] == name)


def next_skill(s: dict) -> Optional[str]:
    if s["stage"] in ("stopped", "done"):
        return None
    i = stage_index(s["stage"])
    return f"{PLUGIN}:{PIPELINE[i][2]}" if i is not None and i < len(PIPELINE) else None


def _kind(s: dict) -> str:
    """"the session" (a /curate session) or "the run" (an execution) — for messages."""
    return "the run" if runstate.is_execution(s) else "the session"


def _run_cmd(s: dict, name: str) -> str:
    return f"/{skill_for(name)} {runstate.flag(s, skill_for(name))}"


def _needs_generation(n: FunctionSpec) -> bool:
    return not (n.source in ("catalog", "cached") and n.code)


def require_problems(s: dict, name: str, env=None) -> list[str]:
    """What stage `name` is missing, each with the stage skill that produces it."""
    env = os.environ if env is None else env
    spec = spec_of(s.get("spec"))
    out: list[str] = []
    if name == "skeleton":
        if not (s.get("user_request") or "").strip() and spec is None:
            out.append(f"no sketch — start a session with /{skill_for('skeleton')} --from <sketch file>")
        return out
    if spec is None or not spec.nodes:
        out.append(f"no approved skeleton — run {_run_cmd(s, 'skeleton')}")
        return out
    if name == "reuse":
        return out
    if name == "resolve":
        enriched = s.get("enriched_spec")
        if not enriched:
            out.append(f"no reuse decisions for this skeleton — run {_run_cmd(s, 'reuse')}")
        elif s.get("enriched_basis") != spec_hash(s["spec"]) and s.get("spec_basis") != spec_hash(enriched):
            out.append("the reuse decisions were made for an older version of the spec — run "
                       f"{_run_cmd(s, 'reuse')} again")
        return out
    if name == "generate":
        empty = [n.name for n in spec.nodes if not n.inputs and not n.outputs]
        if empty:
            out.append(f"function(s) {', '.join(empty)} have no inputs or outputs yet — run "
                       f"{_run_cmd(s, 'resolve')}")
        errors = [p["message"] for p in check_spec(spec) if p["severity"] == "error"]
        if errors:
            out.append(f"the workflow spec has errors (fix them at Gate 2 with {_run_cmd(s, 'resolve')}): "
                       + "; ".join(errors))
        undescribed = [n.name for n in spec.nodes if _needs_generation(n) and not n.description.strip()]
        if undescribed:
            out.append(f"function(s) {', '.join(undescribed)} need a description to be generated — "
                       f"add one at Gate 2 ({_run_cmd(s, 'resolve')})")
        enriched = s.get("enriched_spec")
        if enriched and s.get("spec_basis") and s["spec_basis"] != spec_hash(enriched):
            out.append("the spec was not resolved from the current reuse decisions — run "
                       f"{_run_cmd(s, 'resolve')}")
        if any(_needs_generation(n) for n in spec.nodes) and env.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS") != "1":
            out.append(preflight_error())
        return out
    if name == "emit":
        no_code = [n.name for n in spec.nodes if not n.code]
        if no_code:
            out.append(f"function(s) {', '.join(no_code)} have no code — run {_run_cmd(s, 'generate')}")
        nodes = {n["name"]: n for n in s["spec"]["nodes"]}
        stale = [k for k, m in (s.get("mga") or {}).items()
                 if m.get("basis") and k in nodes and m["basis"] != node_basis(nodes[k])]
        if stale:
            out.append(f"function(s) {', '.join(stale)} were generated for an older version of the "
                       f"spec — run {_run_cmd(s, 'generate')} again")
        return out
    if name == "deploy":
        hist = s.get("history") or []
        approvals = [i for i, h in enumerate(hist) if h.get("gate") == 4 and h.get("decision") in ("approve", "copied")]
        if not approvals or _superseded_by(hist, approvals[-1], 4):
            out.append(f"Gate 4 has not been approved for the current bundle — run {_run_cmd(s, 'emit')}")
        elif s.get("deploy_choice") not in ("yes", "pegasus") and hist[approvals[-1]].get("deploy") == "pending":
            out.append('the user has not confirmed starting this run yet ("Start this run?" → Yes, then '
                       f"spec.py confirm-start {runstate.flag(s)})")
        elif s.get("deploy_choice") not in ("yes", "pegasus"):
            out.append("Gate 4 was approved without deploying; to deploy this version, start a run of it: "
                       f"/{PLUGIN}:curate --start-at deploy --workflow {s.get('workflow_id') or '<workflow-id>'}")
        v = s.get("validation") or {}
        if runstate.is_execution(s):  # a standalone run: its version, unchanged
            out += _version_problems(s)
        if s.get("workflow_id"):  # versioned: the approved version and the bundle built from it
            if runstate.is_execution(s):
                pass
            elif not v.get("ok") or v.get("spec_hash") != spec_hash(s["spec"]):
                out.append(f"no validated workflow draft for the current spec — run {_run_cmd(s, 'emit')}")
            ex = s.get("execution") or {}
            if s.get("deploy_choice") == "yes":
                import execution as X
                if (p := X.check(s)):
                    out.append(f"{p} ({_run_cmd(s, 'emit')})")
            elif s.get("deploy_choice") == "pegasus" and ex.get("target") != "pegasus":
                out.append("no Pegasus run was opened at Gate 4 — approve Gate 4 again with "
                           "--deploy pegasus")
            return out
        import execution as X
        out.append(X.pre_version(s) if s.get("bundle_dir") else
                   f"no approved workflow version — run {_run_cmd(s, 'emit')} and approve Gate 4")
        return out
    if name == "monitor":
        if s.get("deploy_choice") == "pegasus":
            peg = s.get("pegasus") or {}
            if not (peg.get("steps") or {}).get("launch", {}).get("ok"):
                out.append(f"nothing to monitor: the Pegasus run was not started — run {_run_cmd(s, 'deploy')}")
            return out
        dep = s.get("deploy") or {}
        if not (dep.get("steps") or {}).get("invoke", {}).get("ok") or not dep.get("invocation_id"):
            out.append(f"nothing to monitor: the workflow was not started — run {_run_cmd(s, 'deploy')}")
        return out
    if name == "finalize":
        if s.get("deploy_choice") == "yes" and s.get("deploy"):
            mon = s.get("monitor") or {}
            if mon.get("result") not in ("success", "success_unconfirmed"):
                out.append("the deployed run has not been confirmed to work (monitor result "
                           f"{mon.get('result') or 'none'}) — run {_run_cmd(s, 'monitor')}")
        if s.get("deploy_choice") == "pegasus" and s.get("pegasus"):
            mon = s.get("monitor") or {}
            if mon.get("result") != "success":
                out.append("the Pegasus run has not been confirmed to work (monitor result "
                           f"{mon.get('result') or 'none'}) — run {_run_cmd(s, 'monitor')}")
        v = s.get("validation") or {}
        what = "workflow draft" if s.get("workflow_id") or s.get("draft_dir") else "bundle"
        if runstate.is_execution(s):
            if not s.get("monitor"):
                out.append(f"this run was not monitored — run {_run_cmd(s, 'monitor')}")
            return out
        if not v.get("ok"):
            out.append(f"no validated {what} — run {_run_cmd(s, 'emit')}")
        elif v.get("spec_hash") != spec_hash(s["spec"]):
            out.append(f"the {what} is older than the spec — run {_run_cmd(s, 'emit')} again")
        return out
    raise InputError(f"unknown stage {name!r}")


def _version_problems(s: dict) -> list[str]:
    import ids
    vdir = Path(s.get("version_dir") or "")
    if not (vdir / "workflow.yml").is_file():
        return [f"the version {s.get('workflow_id')} is missing ({vdir})"]
    if ids.version_hash(vdir) != s.get("version_hash"):
        return [f"the version {s.get('workflow_id')} changed after it was published; it cannot be deployed"]
    return []


def cmd_require(args) -> dict:
    s = load_state(args.session)
    problems = require_problems(s, args.stage)
    return {"ok": not problems, "stage": args.stage, "run_stage": s["stage"], "problems": problems,
            "next_skill": next_skill(s)}


def cmd_next(args) -> dict:
    s = load_state(args.session)
    _need_stage(s)
    skill = next_skill(s)
    out = {"ok": True, "stage": s["stage"], "next_skill": skill,
           "command": f"/{skill} {runstate.flag(s, skill)}" if skill else None}
    if s["stage"] == "stopped":
        out.update(resume_commands(s))
    return out


def _clear_from(s: dict, name: str) -> list[str]:
    cleared = [f for f in STAGE_OUTPUTS[name] if s.get(f) not in (None, {}, [])]
    for f in STAGE_OUTPUTS[name]:
        if f in OPTIONAL_OUTPUTS and f not in s:
            continue  # never added to runs that never had it (FaaSr-only states stay as they were)
        s[f] = _EMPTY.get(f, None) if f in _EMPTY else None
    return cleared


def cmd_begin(args) -> dict:
    """Start (or resume, or rewind to) a stage. Every stage skill calls this first."""
    session = Path(args.session)
    s = load_state(session)
    name = args.stage
    target = STAGE_NAMES.index(name)
    cur = _current_index(s)
    if cur is None:
        raise InputError(f"{runstate.handle(s)} is at stage {s['stage']!r}, which no stage skill owns")
    first_value = PIPELINE[target][1][0]
    if runstate.is_execution(s) and target < STAGE_NAMES.index("deploy"):
        return {"ok": False, "mode": "refused", "stage": s["stage"],
                "error": f"{runstate.handle(s)} is a run of {s.get('workflow_id')}: it only deploys, "
                         f"monitors and reports (Gate 5). To change the workflow, start from the session that approved "
                         f"it: /{PLUGIN}:curate --start-at {name} --from-run <session_id>"}

    if cur < target:
        skill = next_skill(s) or skill_for(STAGE_NAMES[cur])
        here = f"/{skill} {runstate.flag(s, skill)}"
        if s["stage"].startswith("gate"):
            n = s["stage"][4:]
            how = f"it is waiting at Gate {n}. Approve Gate {n} first: {here}"
        else:
            how = f"it is at stage {s['stage']}. Run {here} first"
        return {"ok": False, "mode": "refused", "stage": s["stage"],
                "error": f"{_kind(s)} has not reached {name} yet: {how}"}

    if cur > target:
        cost = (f"going back to {name} uses one revision round ({s['iteration']} of "
                f"{s['max_iterations']} used) and redoes {name} and every stage after it")
        if not args.rewind:
            return {"ok": False, "mode": "refused", "stage": s["stage"], "needs_confirmation": True,
                    "error": f"{_kind(s)} is already past {name} (stage {s['stage']}). {cost[0].upper()}"
                             f"{cost[1:]}. Ask the user first; only if they agree, run begin again "
                             "with --rewind --confirmed"}
        if s["iteration"] >= s["max_iterations"]:
            return {"ok": False, "mode": "refused", "cap_reached": True, "stage": s["stage"],
                    "error": f"revision cap reached ({s['iteration']}/{s['max_iterations']}); "
                             "raise it with set-cap to rewind"}
        if not args.confirmed:
            # A rewind is the user's decision: the gate routine asks, then passes --confirmed.
            return {"ok": False, "mode": "refused", "stage": s["stage"], "needs_confirmation": True,
                    "error": f"rewinding needs the user's explicit OK: {cost}. Ask them; only if they "
                             "say yes, run begin again with --rewind --confirmed"}
        spec = spec_of(s.get("spec"))
        if spec is not None and any(n.code for n in spec.nodes):
            s["prior_spec"] = json.loads(json.dumps(s["spec"]))  # a copy: working code for [cached]
            if target <= STAGE_NAMES.index("generate"):
                # Functions marked new are regenerated from scratch: their old code stays only in
                # prior_spec (for later [cached] decisions), never in the spec or the folders.
                s["spec"]["nodes"] = [
                    {**n, "code": None} if n.get("source") == "new" else n for n in s["spec"]["nodes"]]
        s["iteration"] += 1
        if name == "skeleton":
            s["skeleton_draft"] = None
        _record(s, "rewind", "rewind", f"to {name} from {s['stage']}")
        mode = "rewind"
        cleared = _clear_from(s, name)
        s["stage"] = first_value
    elif s["stage"] == "stopped":
        s["stage"] = s.get("stopped_from") or first_value
        mode, cleared = "resume", []
    elif s.get("begun") == name or s["stage"].startswith("gate"):
        # Already started, or waiting at this stage's gate (its work is done).
        mode, cleared = "resume", []
    else:
        mode = "fresh"
        cleared = _clear_from(s, name)

    # Resuming at a gate only re-shows it: the stage's work is done, so its inputs are
    # not re-checked (an imported --review run may never have had them).
    at_gate = mode == "resume" and s["stage"].startswith("gate")
    problems = [] if at_gate else require_problems(s, name)
    if problems:
        return {"ok": False, "mode": mode, "stage": s["stage"], "problems": problems,
                "error": "; ".join(problems)}
    s["begun"] = name
    if mode == "rewind":
        snapshot_history(session, s, f"rewind-{name}")
    save_state(session, s)
    return {"ok": True, "mode": mode, "stage": s["stage"], "cleared": cleared,
            "iteration": s["iteration"], "next_skill": next_skill(s)}


def cmd_end(args) -> dict:
    session = Path(args.session)
    s = load_state(session)
    if args.stage != "generate":
        raise InputError("only the generate stage has an explicit end")
    spec = spec_of(s.get("spec"))
    mga = s.get("mga") or {}
    pending = [n.name for n in (spec.nodes if spec else []) if (mga.get(n.name) or {}).get("status") not in FINAL_MGA]
    if pending:
        return {"ok": False, "pending": pending,
                "error": f"function(s) {', '.join(pending)} have no final status yet; finish them first"}
    s["stage"] = "gate3"
    save_state(session, s)
    return {"ok": True, "stage": "gate3",
            "summary": {k: v.get("status") for k, v in mga.items()}}


# ── gate displays ────────────────────────────────────────────────────────────

def dag_lines(spec: WorkflowSpec) -> list[str]:
    rank = {n.name: n.rank for n in spec.nodes}

    def label(n):
        return f"{n} ×{rank[n]}" if rank.get(n, 1) > 1 else n

    lines = []
    for n in topo_order(spec):
        outs = [e for e in spec.edges if e.from_node == n]
        for e in outs:
            cond = f" [if {e.condition}]" if e.condition else ""
            lines.append(f"  {label(n)} → {label(e.to_node)}{cond}")
        if not outs and not any(e.to_node == n for e in spec.edges):
            lines.append(f"  {label(n)}")
    return lines


def _io_names(items) -> str:
    return ", ".join(f"`{i.name}`" for i in items) or "—"


def _origin(n: FunctionSpec) -> str:
    if n.origin_kind == "import":  # code the user brought with --from / --functions
        return {"cached": "kept: your code", "adapt": "rewritten from your code"}.get(
            n.source, f"[{n.source}] ← your code")
    tag = SOURCE_TAGS.get(n.source, f"[{n.source}]")
    if n.source == "user_provided" and n.user_model_mode:
        tag = f"[User Provided Model — {n.user_model_mode}]"
    if n.origin_kind:
        new_style = n.origin_kind == "catalog" and (p := catalog_reuse.parse(n.catalog_id)) and p[1]
        tag += f" ← [{n.origin_kind}] {n.catalog_id if new_style else n.origin_name}"
    return tag


def _imported(s: dict, spec: WorkflowSpec) -> set[str]:
    """The steps reused or adapted from a catalog version that an import wrote (catalog_transfer.py)."""
    steps = {n.name: n.catalog_id for n in spec.nodes if n.origin_kind == "catalog" and n.catalog_id}
    if not steps:
        return set()
    try:
        import catalog_transfer
        have = catalog_transfer.imported_versions(reuse_store(s))
    except (catalog_store.StoreError, OSError):
        return set()
    return {step for step, cid in steps.items() if cid in have}


def _last_line(text: Optional[str], limit: int = 240) -> str:
    """Last meaningful line of a stub-test tail, for a one-line gate note."""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip() and not l.startswith("===")]
    if not lines:
        return "(no output)"
    line = lines[-1]
    return line if len(line) <= limit else "…" + line[-limit:]


# Plainer wording for the Gate 3 "Stub test" column (state keeps the short status).
STATUS_LABELS = {"reused": "passed (not regenerated)", "reused_failed": "FAILED (not regenerated)",
                 "external_only": "passed except an external fetch"}


def resume_commands(s: dict) -> dict:
    """How to pick a stopped run up again."""
    stopped_from = s.get("stopped_from") or ""
    i = stage_index(stopped_from)
    out = {"resume_command": f"/curate-skills:curate --resume {runstate.handle(s)}",
           "stopped_from": stopped_from}
    if i is not None and i < len(PIPELINE):
        out["resume_stage_command"] = f"/{PLUGIN}:{PIPELINE[i][2]} {runstate.flag(s, PIPELINE[i][2])}"
    out["stop_message"] = runstate.stop_message(s, out.get("resume_stage_command"),
                                                f"to run just the {PIPELINE[i][0]} stage"
                                                if out.get("resume_stage_command") else "")
    return out


def gate1_outline(spec: WorkflowSpec) -> tuple[list[str], list[str]]:
    """Gate 1's step blocks (in order, ranks, the description wrapped) and the graph lines: the
    same text in the printed display and in the question."""
    blocks = []
    for i, name in enumerate(topo_order(spec), 1):
        n = next(x for x in spec.nodes if x.name == name)
        blocks.append(f"{i}. {n.name}{_rank_tag(n, gap='  ')}")
        blocks += textwrap.wrap(" ".join(n.description.split()) or "—", 96,
                                initial_indent="   ", subsequent_indent="   ") + [""]
    return blocks[:-1], dag_lines(spec)


def gate1_question(s: dict) -> str:
    """Experiment (results log #51): the full Gate 1 outline inside the question text itself, so the
    menu carries it even when the printed message is skipped. Plain text, no markdown fences."""
    spec = spec_of((s.get("skeleton_draft") or {}).get("spec"))
    q = GATE_QUESTION[1] + ' (Type in "Other" to request changes.)'
    if spec is None:
        return q
    blocks, graph = gate1_outline(spec)
    return "\n".join([f"{spec.name}", "", *blocks, "", *[g.strip() for g in graph], "", q])


def provisional_id(s: dict) -> str | None:
    """Before Gate 4 approval: the ID it would publish now (execution.gate4_ids); approval takes the real one."""
    if s.get("workflow_id"):
        return None
    import execution as X
    return X.gate4_ids(s, s.get("run_dir") or ".")[0]


def _id_lines(s: dict) -> list[str]:
    """Gate 4: the workflow ID; before approval only a preview, since the number is taken at approval."""
    if s.get("workflow_id"):
        return [f"- workflow ID: `{s['workflow_id']}`"]
    wid = provisional_id(s)
    return [f"- workflow ID: `{wid}` (provisional: approving takes the next free number in the catalog and reserves it; "
            "if another project or session takes this one first, the ID is the next one)"] if wid else []


def show_gate(s: dict, gate: int, detailed: bool = False) -> str:
    out: list[str] = []
    if gate == 1:
        draft = s.get("skeleton_draft") or {}
        spec = spec_of(draft.get("spec"))
        out.append("## Gate 1 — Skeleton")
        if draft.get("parse_error"):
            out += ["", f"> {draft['parse_error']}"]
        if spec is None:
            return "\n".join(out + ["", "No valid skeleton yet."])
        blocks, graph = gate1_outline(spec)
        out += ["", f"**{spec.name}** — {spec.description}", "", "```text", *blocks, "```",
                "", "```", *graph, "```"]
        return "\n".join(out)

    spec = spec_of(s.get("spec"))
    if spec is None:
        return f"## Gate {gate}\n\nNo spec yet."
    order = [next(x for x in spec.nodes if x.name == nm) for nm in topo_order(spec)]
    if gate == 2:
        out += [f"## Gate 2 — Candidates and data flow  (iteration {s['iteration']}/{s['max_iterations']})",
                "", f"**{spec.name}** — {spec.description}", "", "```text"]
        imported = _imported(s, spec)
        for n in order:
            out += [f"{n.name}  {_origin(n)}"
                    + (" (imported; stub-tested here before it runs)" if n.name in imported else "") + _rank_tag(n),
                    f"  in:  {_plain_names(n.inputs)}",
                    f"  out: {_plain_names(n.outputs)}",
                    f"  packages: {', '.join(n.dependencies) or '—'} · secrets: {', '.join(n.secrets) or '—'}", ""]
        out[-1] = "```"
        out += ["", "```", *dag_lines(spec), "```"]
        if spec.data_flow:
            out += ["", "Data flow:"] + [f"- `{d.file}`: {d.from_node} → {d.to_node}" for d in spec.data_flow]
        ext = external_inputs(spec)
        # no target yet (Gate 4 chooses it): the file names only, not where a target keeps them
        out += ["", "Files you must provide before a run (where they go depends on the target chosen at Gate 4):"] + (
            [f"- `{e['file']}` — {e['description']}" for e in ext] or ["- none"])
        if s.get("repairs"):
            out += ["", "Automatic repairs:"] + [f"- {r}" for r in s["repairs"]]
        problems = check_spec(spec, kept_from(s))
        if problems:
            out += ["", "Check:"] + [f"- **{p['severity']}**: {p['message']}" for p in problems]
        out += ["", "### Assumptions", "",
                "Readings of the sketch the design relies on (to change one, ask for it as a change):"]
        out += base_image_lines(spec) + date_range_lines(spec) + (assumption_lines(spec) or ["- none"])
        return "\n".join(out)
    if gate == 3:
        mga = s.get("mga") or {}
        kept_warn = kept_code_warnings(spec, kept_from(s))
        parity = ", stub tests: parity" if s.get("stubtest_mode") == "parity" else ""  # developer-only mode
        out += [f"## Gate 3 — Code  (iteration {s['iteration']}/{s['max_iterations']}{parity})", "", "```text"]
        for n in order:
            m = mga.get(n.name, {})
            status = STATUS_LABELS.get(m.get("status"), m.get("status") or "pending")
            out += [f"{n.name}  {_origin(n)}{_rank_tag(n)} · stub test: {status}"
                    + (f" ({m['attempts']} attempts)" if (m.get("attempts") or 0) > 1 else ""),
                    *([f"  {_cut(_first_sentence(n.description), 110)}"] if n.description.strip() else []),
                    f"  in:  {_plain_names(n.inputs)}",
                    f"  out: {_plain_names(n.outputs)}",
                    f"  code: {len((n.code or '').splitlines())} lines · {_code_path(s, n.name)}"]
            if m.get("status") in ("reused", "reused_failed"):
                out.append("  kept (not regenerated)")
            if n.name in kept_warn:
                out.append(f"  ! {kept_warn[n.name]}")
            bad = _step_images().bad_names(n.dependencies)
            if bad:
                out.append(f"  ! {_step_images().refusal(n.name, [repr(b) for b in bad])}; ask for a change")
            for f in m.get("empty_external_inputs") or []:
                out.append(f"  ! ran on an EMPTY stand-in for external input {f}; provide a real file")
            if m.get("status") in ("failed", "reused_failed", "external_only") and m.get("last_output_tail"):
                out += ["  last test lines:"] + [f"    {l}" for l in _last_lines(m["last_output_tail"], 3)]
            coded = (m.get("assumptions") or [])
            out += ["  assumptions made while coding: " + ("none" if not coded else "")] + [f"    - {a}" for a in coded]
            out.append("")
        out[-1] = "```"
        out += ["", "Full code: in the review file below and each function's .py file; or choose "
                "**Show the full code**."]
        return "\n".join(out)
    if gate == 4:
        v = s.get("validation") or {}
        out += ["## Gate 4 — Bundle", "", f"**{spec.name}** — {spec.description}", "", "```text"]
        for i, n in enumerate(order, 1):
            out += [f"{i}. {n.name}  {_origin(n)}{_rank_tag(n)}",
                    *([f"   {_cut(_first_sentence(n.description), 110)}"] if n.description.strip() else []),
                    f"   in:  {_plain_names(n.inputs)}",
                    f"   out: {_plain_names(n.outputs)}", ""]
        out[-1] = "```"
        if s.get("draft_dir") or s.get("workflow_id"):  # Gate 4 approves the draft; bundles come after
            faasr_v = v.get("faasr") or {}
            out += ["", "```", *dag_lines(spec), "```", "",
                    f"- workflow draft: `{s.get('version_dir') or s.get('draft_dir')}`; approving publishes it as "
                    "the next version (each target's bundle is built from it afterwards)",
                    *_id_lines(s),
                    f"- workflow name: `{s.get('workflow_name') or '(not set: the spec name is used)'}`",
                    f"- validation: {'passed' if v.get('ok') else 'FAILED'} — {v.get('level')}"]
        else:
            out += ["", "```", *dag_lines(spec), "```", "", f"- workflow draft: none yet — run {_run_cmd(s, 'emit')}",
                    f"- validation: {'passed' if v.get('ok') else 'FAILED'} (level `{v.get('level')}`)"]
        if v.get("error"):
            out.append(f"- error: {v['error']}")
        missing = [n.name for n in spec.nodes if not n.code]
        if missing:
            out.append(f"- **functions without code (not in the bundle): {', '.join(missing)}**")
        failed = [k for k, m in (s.get("mga") or {}).items() if m.get("status") in ("failed", "reused_failed")]
        if failed:
            out.append(f"- functions whose stub test failed: {', '.join(failed)}")
        out += ["", "### Where it can run", "", *faasr_lines(s), "", *pegasus_lines(s)]
        if detailed:  # the review file: every file, as each target's preflight will list it
            import execution as X
            if X.is_versioned(s) and s.get("run_dir"):  # from the FaaSr build of the draft, not spec names
                try:
                    base = "file://" + str(X.source_dir(s, s["run_dir"]).resolve()) + "/"
                    ext = [{"s3_path": e["s3_path"],
                            "description": f"tested with `{e['location'].removeprefix(base)}`"}
                           for e in X.faasr_built(s, s["run_dir"])["external_inputs"]]
                except X.ExecutionError as e:
                    ext = [{"s3_path": "(cannot be built for FaaSr)", "description": str(e)}]
            else:
                ext = external_inputs(spec)
            out += ["", "## Full details", "", "Input files you must provide for **FaaSr**, in S3 (none = nothing to do; "
                    "for Pegasus, see its section below):"] + (
                [f"- `{e['s3_path']}` — {e['description']}" for e in ext] or ["- none"])
            out += ["", "### Deploy would write", "", f"If you choose **{FAASR_OPTION}** (nothing is written now; "
                    "the deploy asks before each step):", ""] + deploy_plan(s)
            out += ["", "### Pegasus run would write", ""] + pegasus_lines(s, detailed=True)
            out += ["", "Files in the workflow draft (what Gate 4 approves):"] + (
                bundle_files(s.get("version_dir") or s.get("draft_dir")) or ["- none yet"])
        return "\n".join(out)
    if gate == 5:
        if runstate.is_execution(s):
            return execution_summary_md(s)
        return "\n".join([summary_md(s), "", *save_preview(s, detailed)])
    raise InputError("--gate must be 1-5")


def deploy_plan(s: dict) -> list[str]:
    """Gate 4's "Deploy would write" (deploy.plan_lines: local, read-only)."""
    session = s.get("run_dir")
    if not session or not (s.get("draft_dir") or s.get("workflow_id")):
        return ["- (no workflow draft yet)"]
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import deploy as D
        return D.plan_lines(session)
    except Exception as e:  # noqa: BLE001 — informational; the deploy preflight checks everything
        return [f"- (could not work it out: {e})"]


def _pegasus():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pegasus_target as P
    return P


def pegasus_plan(s: dict) -> dict:
    """The Pegasus target for this run (pegasus_target.plan: local, read-only)."""
    P = _pegasus()
    return P.plan(s, P.effective(s))


def check_pegasus(s: dict) -> None:
    """Checks for deploy_choice "pegasus": the workflow must be able to run there. Raises InputError
    with the reasons."""
    P = _pegasus()
    p = P.plan(s, P.effective({**s, "pegasus": None}))
    if not p["ok"]:
        raise InputError("this workflow cannot run on Pegasus: " + " | ".join(p["problems"]))


def pegasus_lines(s: dict, detailed: bool = False) -> list[str]:
    """Gate 4's Pegasus summary (detailed: the full "would write" lines, for the review file).
    Local and read-only."""
    if not s.get("spec"):
        return ["- (no spec yet)"]
    try:
        P = _pegasus()
        st = P.effective(s)
        return P.plan_lines(s, st) if detailed else P.summary_lines(s, st)
    except Exception as e:  # noqa: BLE001 — informational; approve --deploy pegasus checks again
        return [f"- Pegasus: (could not work it out: {e})"]


def faasr_lines(s: dict) -> list[str]:
    """Gate 4's FaaSr summary: repo, branch, deploy name, inputs to provide (a count). Local only."""
    session = s.get("run_dir")
    import execution as X
    advice = f"- deploying: {DEPLOY_ADVICE}"
    if session and X.is_versioned(s):  # built in memory from the draft (or the approved version)
        faasr_v = (s.get("validation") or {}).get("faasr") or {}
        if faasr_v.get("ok") is False and not X.stale_draft(s):  # emit's validation already refused it
            return ["**FaaSr (cloud)**: **cannot run on FaaSr:**"] + [f"- {p}" for p in faasr_v.get("problems")
                                                                        or [faasr_v.get("error")]]
        try:
            n_in = len(X.faasr_built(s, session)["external_inputs"])
        except X.ExecutionError as e:
            return ["**FaaSr (cloud)**: **cannot run on FaaSr:**"] + [f"- {p}" for p in e.problems]
    else:
        n_in = len(external_inputs(spec_of(s["spec"]))) if s.get("spec") else 0
    inputs = "- input files you must provide in S3: " + (f"{n_in} (listed in the full review)" if n_in else "none")
    if not session or not X.is_versioned(s):
        return ["**FaaSr (cloud)**: (no workflow draft yet)", inputs, advice]
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import deploy as D
        g = D.gate4_summary(session)
    except Exception as e:  # noqa: BLE001 — informational; the deploy preflight checks everything
        return [f"**FaaSr (cloud)**: (could not work it out: {e})", inputs, advice]
    out = [f"**FaaSr (cloud)**: repo `{g['user']}/{g['repo']}`, branch `{g['branch']}`, deploys as `{g['name']}`"
           + (f" (as `{g['if_dropped']}` if you drop it as a duplicate)" if g.get("if_dropped") else ""),
           inputs, advice]
    if g["unset"]:
        out.append(f"- not set yet in your deploy settings: {', '.join(g['unset'])}")
    return out


def gate4_options(s: dict | None = None) -> list[str]:
    """Gate 4's options. The Pegasus one names where it would run and its step images ("maxwell ·
    3 images from python:3.13-slim"), or why it cannot run there."""
    peg, _ = pegasus_option(s)
    return [FAASR_OPTION, peg, "Approve, no deploy", "Stop here"]


def pegasus_option(s: dict | None) -> tuple[str, bool]:
    """(the Pegasus option's label, whether the workflow can run on Pegasus). When it cannot, the
    label says why in a few words ("Approve & run on Pegasus (not available: <reason>)"); choosing it still gives the
    full error."""
    try:
        P = _pegasus()
        st = P.effective(s or {})
        if not (s and s.get("spec")):
            return P.option_label(st), False
        p = P.plan(s, st)
        if p["ok"]:
            return P.option_label(st, p), True
        return f"Approve & run on Pegasus (not available: {short_reason((p.get('problems') or [''])[0])})", False
    except Exception:  # noqa: BLE001 — never block the question on the label
        return GATE_OPTIONS[4][1], False


def short_reason(problem: str, limit: int = 70) -> str:
    """A problem's first clause, at most `limit` characters, for an option label."""
    text = " ".join(str(problem or "unknown reason").split()).split(": ")[0].rstrip(".")
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


FAASR_OPTION = "Approve & deploy to FaaSr (cloud)"
DEPLOY_ADVICE = ("Placeholders are filled from your settings at deploy; run "
                 "`/curate-skills:curate-doctor --deploy --online` if you haven't.")


def _rank_tag(n: FunctionSpec, gap: str = " ") -> str:
    """A ranked step's rank count (FaaSr: its parallel invocations are ranks); nothing otherwise."""
    return "" if n.rank <= 1 else f"{gap}· {n.rank} ranks"


def _plain_names(items) -> str:
    """File names, with how a step reads them when it is not one file: (folder), (all copies)."""
    def one(i) -> str:
        tag = " (folder)" if getattr(i, "kind", "file") == "folder" else \
            " (all copies)" if getattr(i, "read", None) == "all" else ""
        return i.name + tag
    return ", ".join(one(i) for i in items) or "—"


def _first_sentence(text: str) -> str:
    t = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", t)
    return m.group(1) if m else t


def _last_lines(text: str, n: int) -> list[str]:
    lines = [l.rstrip() for l in (text or "").splitlines() if l.strip() and not l.startswith("===")]
    return lines[-n:]


def _code_path(s: dict, name: str) -> str:
    session = Path(s.get("run_dir") or "")
    path = session / "functions" / name / f"{name}.py"
    try:
        return os.path.relpath(path, s.get("project_dir") or os.getcwd())
    except ValueError:
        return str(path)


def full_code(s: dict) -> str:
    """Gate 3's "Show the full code": every function's code, verbatim, in workflow order."""
    spec = spec_of(s.get("spec"))
    if spec is None:
        return "## Gate 3 — Full code\n\nNo spec yet."
    out = ["## Gate 3 — Full code"]
    for nm in topo_order(spec):
        n = next(x for x in spec.nodes if x.name == nm)
        out += ["", f"### `{nm}` — {_code_path(s, nm)}", "", "```python", (n.code or "# (no code)").rstrip("\n"), "```"]
    return "\n".join(out)


def gate_marker(s: dict, gate: int) -> str:
    """The last line of every gate display: lets a check confirm the content was printed."""
    return f"— end of Gate {gate} · {_kind(s).split()[1]} {runstate.handle(s)} —"


BUNDLE_SKIP = re.compile(r"(^|/)(\.DS_Store|Thumbs\.db|desktop\.ini|\._[^/]*|__pycache__(/.*)?)$")


def _step_images():
    import step_images
    return step_images


def base_label(spec: WorkflowSpec) -> str:
    """"python:3.13-slim (default)", or the base as named; a spec from before the field: the base
    it was emitted with."""
    base = spec.base_image or BASE.PRE_FIELD_SPEC_BASE
    return base + (" (default)" if base == BASE.DEFAULT_BASE else "")


def base_image_lines(spec: WorkflowSpec) -> list[str]:
    """Gate 2: the base image, first among the assumptions (changing it is a change request)."""
    return ["", f"**Base image:** {base_label(spec)}: every function runs on it, with only the pip packages "
                "listed for it installed on top"]


def date_range_lines(spec: WorkflowSpec) -> list[str]:
    """Gate 2: the dated data each step uses, as explicit ranges, with the day they were read."""
    if not spec.resolved_on and not spec.date_ranges:
        return []  # resolved before ranges were recorded
    out = ["", f"**Date ranges** (read on {spec.resolved_on or '—'}, taken as today)"]
    for r in spec.date_ranges:
        said = f' ("{r.phrase}")' if r.phrase else ""
        src = f"; source: {r.source}" if r.source else ""
        out.append(f"- `{r.name}`: {r.start} – {r.end}{said}; used by {', '.join(r.nodes) or '—'}{src}")
    return out if spec.date_ranges else out + ["- none: no step downloads or filters dated data"]


def assumption_lines(spec: WorkflowSpec) -> list[str]:
    """Most consequential first: what changes the numbers, then presentation and format."""
    results, presentation = spec.assumptions, spec.presentation_assumptions
    if not presentation:  # resolved before the two groups existed: sort the one list by topic
        results, presentation = split_assumptions(results)
    out = []
    for title, items in (("Affects the results", results), ("Presentation and format", presentation)):
        if items:
            out += ["", f"**{title}**"] + [f"- {a}" for a in items]
    return out


def bundle_files(bundle_dir) -> list[str]:
    root = Path(bundle_dir) if bundle_dir else None
    if not root or not root.is_dir():
        return []
    files = sorted(p for p in root.rglob("*") if p.is_file() and not BUNDLE_SKIP.search(p.relative_to(root).as_posix()))
    return [f"- `{p.relative_to(root).as_posix()}` ({p.stat().st_size:,} bytes)" for p in files]


OLDER_LAYOUT = "The older catalog layout is still written beside this one until it is removed"


def _older_layout_line(s: dict) -> str:
    """The older layout in one line (catalog.py's own dry runs; nothing is written). What it refuses never
    stops the save to the new layout."""
    try:
        C = catalog_mod
        spec = spec_of(s.get("spec"))
        cat = C.Catalog(Path(s["catalog_dir"]).expanduser())
        C.save_functions(cat, spec, s, only_verified=True, dry_run=True)
        wf = C.save_workflow(cat, spec, dry_run=True, workflow_id=s.get("workflow_id"),
                             content_hash=s.get("workflow_content_hash"))
    except Exception as e:  # noqa: BLE001 — informational
        return f"{OLDER_LAYOUT}; its preview could not run ({type(e).__name__}: {e}), which does not stop this save."
    if wf.get("workflow_id") and not wf.get("ok") and not wf.get("already_in_catalog"):
        return f"{OLDER_LAYOUT}; there the workflow entry cannot be stored ({wf.get('error')}), which does not stop this save."
    return OLDER_LAYOUT + "."


def save_preview(s: dict, detailed: bool = False) -> list[str]:
    """Gate 5: what saving would store (catalog_save.py's plan; nothing is written). `detailed`: the review
    file's form, with every step on its own line and every text in full."""
    out = ["### What would be saved", "", f"Catalog: `{s.get('catalog_dir')}`"]
    try:
        import catalog_save
        out += [*catalog_save.preview_lines(s, detailed)]
    except Exception as e:  # noqa: BLE001 — informational; catalog_save.py plan gives the error itself
        out += ["", f"Functions in the catalog: could not preview ({type(e).__name__}: {e})"]
    out += ["", _older_layout_line(s)]
    try:
        import catalog_save
        blocked = catalog_save.deployed_run_problem(s)
    except Exception:  # noqa: BLE001
        blocked = None
    if blocked:
        out += ["", f"**Saving is refused for now:** {blocked}"]
    try:
        import catalog_save
        out += ["", catalog_save.EDITING]
    except Exception:  # noqa: BLE001
        pass
    return out


GATE5_FALLBACK = ["Save functions only", "Save functions and workflow", "Don't save"]


def gate5_options(s: dict) -> list[str]:
    """What can be saved now (catalog_save.options); all three if the plan cannot be made (the save says why)."""
    try:
        import catalog_save
        return catalog_save.make_plan(s)["options"]
    except Exception:  # noqa: BLE001 — the preview shows the error
        return GATE5_FALLBACK


def summary_md(s: dict) -> str:
    """The finalize report (local stand-in for the original's post-run WDA summary)."""
    spec = spec_of(s.get("spec"))
    if spec is None:
        raise InputError("no spec yet")
    mga = s.get("mga") or {}
    v = s.get("validation") or {}
    out = [f"## Run summary — {spec.name}", "", spec.description or "", "",
           f"- session: `{s['run_id']}` (stage `{s['stage']}`, {s['iteration']} revision round(s))",
           f"- settings: catalog `{s['catalog_dir']}`, MGA retries {s['mga_max_retries']}"
           + (", stub tests `parity`" if s.get("stubtest_mode") == "parity" else ""),
           *([f"- workflow: `{s['workflow_id']}` (`{s.get('version_dir')}`)"
              + (f"; execution `{(s.get('execution') or {}).get('reference')}`" if s.get("execution") else "")
              + f" — validation {'passed' if v.get('ok') else 'not passed'} (level `{v.get('level')}`)"]
             if s.get("workflow_id") else
             [f"- workflow: no approved version — validation "
              f"{'passed' if v.get('ok') else 'not passed'} (level `{v.get('level')}`)"]), "",
           "| Function | Source | Rank | Stub test | Attempts | Lines | Deps | Secrets |",
           "|---|---|---|---|---|---|---|---|"]
    for name in topo_order(spec):
        n = next(x for x in spec.nodes if x.name == name)
        m = mga.get(name, {})
        out.append(f"| `{name}` | {_origin(n)} | {n.rank} | {m.get('status', '—')} | "
                   f"{m.get('attempts', 0)} | {len((n.code or '').splitlines())} | "
                   f"{', '.join(n.dependencies) or '—'} | {', '.join(n.secrets) or '—'} |")
    out += ["", "```", *dag_lines(spec), "```"]
    ext = external_inputs(spec)
    target = ((s.get("execution") or {}).get("target")
              or {"yes": "faasr", "pegasus": "pegasus"}.get(s.get("deploy_choice") or ""))
    if target == "faasr":
        out += ["", "Input files you must provide in S3 (none = nothing to do):"] + (
            [f"- `{e['s3_path']}` — {e['description']}" for e in ext] or ["- none"])
    else:  # Pegasus, or not run: where an input goes is the target's
        out += ["", "Input files you must provide (none = nothing to do):"] + (
            [f"- `{e['file']}` — {e['description']}" for e in ext] or ["- none"])
    coded = [(nm, a) for nm in topo_order(spec) for a in (mga.get(nm) or {}).get("assumptions") or []]
    if spec.assumptions or spec.presentation_assumptions or coded:  # only what Gates 2 and 3 showed
        out += ["", "Assumptions (shown at Gates 2 and 3):"] + assumption_lines(spec)
        if coded:
            out += ["", "**Made while coding**"] + [f"- `{nm}`: {a}" for nm, a in coded]
    mon = s.get("monitor") or {}
    if mon.get("summary"):
        out += ["", mon["summary"]]
        if mon.get("result") == "success_unconfirmed":
            out.append("- Unconfirmed match " + ("**accepted** by the user" if mon.get("accepted")
                                                 else "**not accepted yet** (Gate 5 asks first)"))
    hist = s.get("history") or []
    out += ["", "Decisions:"] + ([
        f"- Gate {h['gate']}: {h['decision']}" + (f" — {h['text']}" if h.get("text") else "")
        + (" (structural)" if h.get("structural") else "")
        for h in hist] or ["- none"])
    return "\n".join(out)


def execution_summary_md(s: dict) -> str:
    """Gate 5 of a standalone run: what ran and how it went. Nothing is saved: the version
    was published (and saved to the catalog) by the run that approved it."""
    ex = s.get("execution") or {}
    target = {"faasr": "FaaSr (GitHub Actions)", "pegasus": "Pegasus"}.get(ex.get("target"), ex.get("target") or "—")
    out = [f"## Run — `{runstate.handle(s)}`", "",
           f"- version: `{s.get('workflow_id')}` (`{s.get('version_dir')}`), built with the spec from "
           f"{s.get('spec_from') or '—'}",
           f"- target: {target}" + (f"; bundle `{ex.get('bundle_dir')}`" if ex.get("bundle_dir") else "")]
    dep = s.get("deploy") or {}
    if dep.get("deploy_name"):
        out.append(f"- deployment: `{dep['deploy_name']}`, invocation `{dep.get('invocation_id') or '—'}`")
    peg = s.get("pegasus") or {}
    if peg.get("name"):
        out.append(f"- Pegasus workflow: `{peg['name']}` on {peg.get('host') or 'this machine'}")
    mon = s.get("monitor") or {}
    out += ["", mon.get("summary") or f"Monitor result: {mon.get('result') or 'none'}"]
    if mon.get("result") == "success_unconfirmed":
        out.append("- Unconfirmed match " + ("**accepted** by the user" if mon.get("accepted")
                                             else "**not accepted yet** (Gate 5 asks first)"))
    out += ["", "Nothing is saved to the catalog: this version was published by the run that approved it."]
    return "\n".join(out)


def cmd_summary(args) -> dict:
    return {"ok": True, "markdown": summary_md(load_state(args.session))}


def _cut(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


GATE_QUESTION = {1: "Approve this skeleton (the steps and their order)?",
                 2: "Approve the reuse decisions, files and data flow?",
                 3: "Approve the generated code?",
                 4: "Approve this workflow, and where should it run?",
                 5: "Save to the catalog?"}


GATE_OPTIONS = {1: ["Approve", "Stop here"], 2: ["Approve", "Stop here"],
                3: ["Approve", "Show the full code", "Stop here"],
                4: [FAASR_OPTION, "Approve & run on Pegasus",
                    "Approve, no deploy", "Stop here"],  # set per call: gate4_options(s)
                5: GATE5_FALLBACK}  # set per call: gate5_options(s)


def cmd_show(args) -> dict:
    """The gate's full content (`markdown`: print it as a message BEFORE asking; it ends with the
    gate's marker line), also written to <run>/review/gate<N>.md (`review_line`). The question is
    short: `question`, `header`, `options` (no previews; "Other" requests changes). --full (Gate 3):
    every function's code verbatim, for the "Show the full code" option."""
    s = load_state(args.session)
    marker = gate_marker(s, args.gate)
    review = Path(args.session) / "review" / f"gate{args.gate}.md"
    if getattr(args, "full", False):
        if args.gate != 3:
            raise InputError("--full is only for Gate 3")
        md = full_code(s) + "\n\n" + marker
    else:
        md = show_gate(s, args.gate) + "\n\n" + marker
        review.parent.mkdir(parents=True, exist_ok=True)
        # Gate 4's and 5's review files are the detailed version (every file each target would write;
        # every step and text in full).
        full = show_gate(s, args.gate, detailed=True) + "\n\n" + marker if args.gate in (4, 5) else md
        review.write_text(full + ("\n\n" + full_code(s) if args.gate == 3 else "") + "\n")
        if args.gate == 4 and not s.get("workflow_id"):  # what approval compares its real ID with
            shown = provisional_id(s)
            runstate.update(args.session, lambda st: st.update(gate4_shown_id=shown))
    if args.gate == 5 and runstate.is_execution(s):  # a report: nothing to decide, nothing is saved
        return {"ok": True, "markdown": md, "marker": marker, "execution_run": True, "question": None,
                "header": "Gate 5", "options": [], "review_file": str(review), "review_line": f"Full review: {review}"}
    q = GATE_QUESTION[args.gate] + ("" if args.gate == 5 else ' (Type in "Other" to request changes.)')
    if args.gate == 1 and not getattr(args, "full", False):
        q = gate1_question(s)  # the outline is in the question text too (not a preview)
    return {"ok": True, "markdown": md, "marker": marker, "question": q, "header": f"Gate {args.gate}",
            "options": gate4_options(s) if args.gate == 4 else gate5_options(s) if args.gate == 5
            else GATE_OPTIONS[args.gate], "review_file": str(review), "review_line": f"Full review: {review}"}


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="spec.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def init_flags(q, request_required):
        q.add_argument("--request-file", required=request_required)
        q.add_argument("--user-model", action="append")
        q.add_argument("--context-file", action="append")
        q.add_argument("--catalog-dir")
        q.add_argument("--config-catalog-dir")
        q.add_argument("--mga-retries")
        q.add_argument("--config-mga-retries")
        q.add_argument("--reuse-search", help="how reuse searches the catalog: wide (default) or keywords")
        q.add_argument("--config-reuse-search")
        q.add_argument("--project-dir")

    init_flags(sub.add_parser("init"), True)
    sp = sub.add_parser("import")
    sp.add_argument("--stage", required=True, choices=STAGE_NAMES)
    sp.add_argument("--from", dest="from_file", required=True)
    sp.add_argument("--candidates")
    sp.add_argument("--functions")
    sp.add_argument("--existing-code", choices=["keep", "rewrite", "ignore"])
    sp.add_argument("--functions-as", choices=["reuse", "seed"], help=argparse.SUPPRESS)  # old name
    sp.add_argument("--review", action="store_true")
    init_flags(sp, False)
    sp = sub.add_parser("runs", aliases=["sessions"])
    sp.add_argument("--project-dir")
    sub.add_parser("preflight")

    def with_run(name):
        q = sub.add_parser(name)
        runstate.add_session_flag(q, required=True, run_help=(
            "a run's own stages (--start-at deploy): <workflow-id>/<run-id> or its id; a session id also works"))
        return q

    with_run("status")
    q = with_run("prompt-context")
    q.add_argument("--stage", required=True, choices=["skeleton", "reuse", "mca", "resolve"])
    q.add_argument("--k", type=int, default=5)
    for name in ("skeleton", "apply-candidates", "merge-resolved"):
        with_run(name).add_argument("--json", required=True)
    with_run("check")
    with_run("toposort")
    q = with_run("approve")
    q.add_argument("--gate", type=int, required=True, choices=[1, 2, 3, 4])
    q.add_argument("--deploy", choices=["yes", "pegasus", "no"],
                   help="Gate 4 only: the user chose Approve & deploy to FaaSr (yes), Approve & run on "
                        "Pegasus (pegasus) or Approve, no deploy (no; default)")
    q.add_argument("--on-duplicate", choices=["keep", "drop"],
                   help="Gate 4 only, when the draft is identical to an existing version: keep both, or drop the "
                        "new one and use the existing version")
    q = with_run("set-name")
    q.add_argument("name")
    q.add_argument("--new-version", action="store_true", help="the user confirmed: a new version of that workflow")
    q.add_argument("--version-of", help="this run reuses that catalog workflow version (<name>-v<N>)")
    q = with_run("directive")
    q.add_argument("--gate", required=True, choices=["1", "2", "3", "4", "emit"])
    q.add_argument("--text", required=True)
    q.add_argument("--structural")
    with_run("set-cap").add_argument("--max", type=int, required=True)
    q = with_run("confirm-start")
    q.add_argument("--deploy", choices=["yes", "pegasus"],
                   help="--start-at deploy only: Yes, deploy to FaaSr (yes; default) or Yes, run on Pegasus (pegasus)")
    with_run("set-stage").add_argument("--stage", required=True, choices=STAGES)
    sp = with_run("show")
    sp.add_argument("--gate", type=int, required=True, choices=[1, 2, 3, 4, 5])
    sp.add_argument("--full", action="store_true", help="Gate 3: every function's full code")
    with_run("summary")
    sp = sub.add_parser("start")
    sp.add_argument("--at", required=True, choices=STAGE_NAMES)
    sp.add_argument("--from-run")
    sp.add_argument("--workflow", help="--at deploy: a new run of this version (<name>-v<N>)")
    sp.add_argument("--from-bundle")
    sp.add_argument("--from-file")
    sp.add_argument("--sketch-file")
    sp.add_argument("--candidates")
    sp.add_argument("--functions")
    sp.add_argument("--existing-code", choices=["keep", "rewrite", "ignore"])
    sp.add_argument("--dry-run", action="store_true")
    init_flags(sp, False)
    with_run("next")
    with_run("require").add_argument("--stage", required=True, choices=STAGE_NAMES)
    q = with_run("begin")
    q.add_argument("--stage", required=True, choices=STAGE_NAMES)
    q.add_argument("--rewind", action="store_true")
    q.add_argument("--confirmed", action="store_true",
                   help="the user explicitly agreed to rewind (passed only after asking them)")
    with_run("end").add_argument("--stage", required=True, choices=["generate"])
    return p


COMMANDS = {
    "init": cmd_init, "runs": cmd_runs, "sessions": cmd_runs, "preflight": cmd_preflight, "status": cmd_status, "prompt-context": cmd_prompt_context,
    "skeleton": cmd_skeleton, "apply-candidates": cmd_apply_candidates,
    "merge-resolved": cmd_merge_resolved, "check": cmd_check, "toposort": cmd_toposort,
    "approve": cmd_approve, "set-name": cmd_set_name, "directive": cmd_directive, "set-cap": cmd_set_cap,
    "set-stage": cmd_set_stage, "confirm-start": cmd_confirm_start, "show": cmd_show, "summary": cmd_summary,
    "import": cmd_import, "start": cmd_start, "next": cmd_next, "require": cmd_require, "begin": cmd_begin,
    "end": cmd_end,
}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if runstate.resolve_args(args, "session", getattr(args, "project_dir", None)):  # an id, <wid>/<rid> or a folder
        return 2
    try:
        # One lock per session (or run) around the whole command: every read-modify-write of
        # state.json happens inside it.
        # A session's current run is locked too (runstate.locked).
        with runstate.locked(getattr(args, "session", None) or "/nonexistent"):
            result = COMMANDS[args.cmd](args)
    except (InputError, OSError, ValidationError) as e:
        print(json.dumps({"ok": False, "error": str(e), **getattr(e, "details", {})}, indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
