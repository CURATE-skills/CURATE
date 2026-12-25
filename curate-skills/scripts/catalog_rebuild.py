"""Rebuild a workflow saved in the catalog into a project (step 13, commit 9c), so it can be deployed with
`/curate-skills:curate --start-at deploy --workflow <id>`.

  catalog_cmd.py rebuild <workflow-id> [--project-dir P] [--test-data DIR]                     the plan
  catalog_cmd.py rebuild <workflow-id> [--project-dir P] [--test-data DIR] --confirm ID [--continue-untested]

The plan writes nothing. With --confirm (the plan's ID, after the user said yes):

1. Code from another catalog is stub-tested here first. A function version an import wrote
   (catalog_transfer.imported_versions) that has no pass recorded here for its code and spec hashes is
   tested, with every step it reads from (they feed it). Nothing is tested when there is no such version.
   The test runs in a temporary session folder outside the project (<tmp>/curate-rebuild/<pid>-<token>/),
   never listed as a session and deleted afterwards, also after a failure; a folder left by a killed
   rebuild is deleted by the next one. Strict mode always (every rank, packages installed, outputs
   checked). The code sees the system's variables (PATH, HOME, proxies, certificates, uv's) and only the
   secrets its step declares (stubtest.py only_secrets).
2. Each step gets one of three results:
     passed           it ran on real inputs (upstream outputs, or files given with --test-data)
     failed           it failed on real inputs
     not tested here  it needed an external input that was missing (created empty), or it reads from a
                      step that was not tested here or failed here, whether it then passed or failed
   An imported step that failed stops the rebuild: nothing goes into the project. A step that is not
   imported is only tested to feed the ones after it; if it fails (no network, say), the imported steps
   after it are "not tested here". Any "not tested here" stops too, unless --continue-untested (the
   user's explicit choice, recorded).
3. Passes, and the choice to continue, are recorded in the catalog, under its lock, in
   tested/<name>@v<N>.json: [{"result", "code_hash", "spec_hash", "at", "machine", "workflow", ...}].
   A failed or interrupted test records nothing.
4. The version is rebuilt (catalog_workflow.rebuild: every linked version's hashes checked, the spec,
   the content hash, inputs.yml) into a temporary folder inside the project's workflows/ and renamed
   to workflows/<workflow-id>/ there (the catalog may be on another disk). An identical version already
   in the project means nothing to put there; another one with that ID is refused.
5. <project>/.curate/rebuilt/<workflow-id>.json records the imported functions and their results, for
   "Start this run?" (outside the version folder: the version hash does not change).

--test-data only reads the user's folder: its files (top level, regular files) are matched to the
external inputs of the steps that run by the rule of scratch.seed_test_data (the exact name, or a
{rank} name for any rank) and copied into the temporary session folder only; unmatched files are
listed. They are never copied into the catalog, the project or an export.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import catalog_transfer as T
import catalog_workflow as W
import ids
from catalog_store import Store, StoreError, _json_bytes

TESTED = "tested"
REBUILT = "rebuilt"
TEMP_BASE = "curate-rebuild"
PASSED, FAILED, UNTESTED = "passed", "failed", "not tested here"
TAIL = 2500


class RebuildRefused(Exception):
    """The rebuild cannot be done (the reason is for the user)."""


class PlanChanged(RebuildRefused):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def machine() -> str:
    return socket.gethostname()


def tested_where(r: dict) -> str:
    """"stub-tested here <date>" only for a test on this machine, else "stub-tested on <machine> <date>"."""
    where = "here" if r.get("machine") == machine() else f"on {r.get('machine') or 'another machine'}"
    return f"stub-tested {where} {(r.get('at') or '')[:10]}"


# ── test records (tested/<name>@v<N>.json) ───────────────────────────────────

def _tested_path(store: Store, lbl: str) -> Path:
    return store.root / TESTED / f"{lbl}.json"


def tested_records(store: Store, lbl: str) -> list[dict]:
    try:
        data = json.loads(_tested_path(store, lbl).read_bytes())
    except (OSError, ValueError):
        return []
    return [r for r in data.get("results") or [] if isinstance(r, dict)] if isinstance(data, dict) else []


def passed_here(store: Store, lbl: str, code_hash: str, spec_hash: str) -> dict | None:
    """The latest pass recorded here for exactly this code and interface, or None."""
    got = [r for r in tested_records(store, lbl)
           if r.get("result") == PASSED and (r.get("code_hash"), r.get("spec_hash")) == (code_hash, spec_hash)]
    return got[-1] if got else None


def _record(store: Store, lbl: str, entry: dict) -> None:
    """Add one result. Needs the lock."""
    old = tested_records(store, lbl)
    (store.root / TESTED).mkdir(exist_ok=True)
    store._replace(_tested_path(store, lbl), {"format": 1, "function": lbl, "results": old + [entry]})


# ── leftovers of a killed rebuild ────────────────────────────────────────────

SESSION_RX = re.compile(r"\d+-[0-9a-f]+")
VERSION_RX = re.compile(r"\..+\.tmp-rebuild-\d+-[0-9a-f]+")


def temp_base() -> Path:
    return Path(tempfile.gettempdir()) / TEMP_BASE


@contextlib.contextmanager
def claimed(folder: Path):
    """A temporary folder held by this rebuild: `<folder>.lock` is created and locked (flock) first, and
    stays locked until the folder is gone, so another rebuild deletes it only once this one has ended
    (also when it was killed: the lock goes with the process)."""
    folder.parent.mkdir(parents=True, exist_ok=True)
    lock = folder.with_name(folder.name + ".lock")
    fh = open(lock, "x")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield folder
        finally:
            if folder.exists():
                _rmtree(folder)
            lock.unlink(missing_ok=True)
    finally:
        fh.close()


def clean_leftovers(project: Path | None = None) -> list[str]:
    """Delete the temporary folders of rebuilds that have ended without removing them (killed): the test
    sessions, and the unfinished versions in the project's workflows/. A folder is deleted only if its lock
    file is there and nobody holds its lock; a folder without a lock file is left alone. Returns what was
    deleted."""
    gone = []
    places = [(temp_base(), SESSION_RX)]
    if project is not None:
        places.append((ids.workflows_root(project), VERSION_RX))
    for base, rx in places:
        for lock in sorted(base.glob("*.lock")) if base.is_dir() else []:
            folder = lock.with_name(lock.name[:-len(".lock")])
            if not rx.fullmatch(folder.name):
                continue
            try:
                fh = open(lock, "r")
            except OSError:
                continue
            with fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue  # a rebuild that is still running holds it
                if folder.exists():
                    _rmtree(folder)
                    gone.append(str(folder))
                lock.unlink(missing_ok=True)
    return gone


def _rmtree(p: Path) -> None:
    def writable(func, path, _exc):
        try:
            os.chmod(path, stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
            func(path)
        except OSError:
            pass
    shutil.rmtree(p, onexc=writable)


# ── the plan ─────────────────────────────────────────────────────────────────

def _test_files(folder) -> tuple[list[dict], list[str]]:
    """([{"name", "path"}] of the regular files at the top of the user's folder, [what was left out])."""
    if folder is None:
        return [], []
    folder = Path(folder)
    if not folder.is_dir():
        raise RebuildRefused(f"--test-data {folder} is not a folder")
    files, skipped = [], []
    for p in sorted(folder.iterdir()):
        st = p.lstat()
        if stat.S_ISREG(st.st_mode):
            files.append({"name": p.name, "path": str(p), "size": st.st_size})
        else:
            skipped.append(f"{p.name} ({'a link' if stat.S_ISLNK(st.st_mode) else 'a folder' if stat.S_ISDIR(st.st_mode) else 'not a regular file'}: not read)")
    return files, skipped


def _matches(name: str, files: list[dict]) -> list[dict]:
    """scratch.seed_test_data's rule: the exact name, or a {rank} name with any rank."""
    if "{rank}" in name:
        rx = re.compile("^" + re.escape(name).replace(r"\{rank\}", r"\d+") + "$")
        return [f for f in files if rx.match(f["name"])]
    return [f for f in files if f["name"] == name]


def _ancestors(spec: dict, step: str) -> set[str]:
    parents: dict[str, list[str]] = {}
    for e in spec.get("edges") or []:
        parents.setdefault(e["to_node"], []).append(e["from_node"])
    out, todo = set(), [step]
    while todo:
        for p in parents.get(todo.pop(), []):
            if p not in out:
                out.add(p)
                todo.append(p)
    return out


def _order(spec: dict) -> list[str]:
    names = [n["name"] for n in spec["nodes"]]
    done: list[str] = []
    while len(done) < len(names):
        before = len(done)
        for n in names:
            if n not in done and all(a in done for a in _ancestors(spec, n) if a in names):
                done.append(n)
        if len(done) == before:  # a cycle: keep the spec's order for the rest
            done += [n for n in names if n not in done]
    return done


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _version(store: Store, wid: str) -> tuple[str, int]:
    try:
        name, version = ids.parse_workflow_id(wid)
    except ids.IdError as e:
        raise RebuildRefused(str(e)) from e
    try:
        have = store.workflow_versions(name)
    except StoreError as e:
        raise RebuildRefused(str(e)) from e
    if version not in have:
        raise RebuildRefused(f"{wid} is not in the catalog {store.root}"
                             + (f" (it has {name} v{', v'.join(map(str, have))})" if have else ""))
    return name, version


def _rebuild(store: Store, name: str, version: int, dest: Path) -> dict:
    try:
        W.rebuild(store, name, version, dest)
    except StoreError as e:
        raise RebuildRefused(f"{name}-v{version} cannot be rebuilt from the catalog: {e}") from e
    return json.loads((dest / ids.APPROVED).read_bytes())


def plan(store: Store, wid: str, project, test_data=None) -> dict:
    """What a rebuild of `wid` into `project` would do. Writes nothing (the rebuild is checked in a
    temporary folder outside the project and the catalog)."""
    project = Path(project).resolve()
    name, version = _version(store, wid)
    with tempfile.TemporaryDirectory(prefix="curate-rebuild-plan-") as t:
        approved = _rebuild(store, name, version, Path(t) / wid)
        vhash = ids.version_hash(Path(t) / wid)
        approved_bytes = (Path(t) / wid / ids.APPROVED).read_bytes()
    spec = approved["spec"]
    vdir = ids.version_dir(project, wid)
    in_project = None
    if vdir.exists():
        same = ids.version_hash(vdir) == vhash and (vdir / ids.APPROVED).is_file() \
            and (vdir / ids.APPROVED).read_bytes() == approved_bytes
        if not same:
            raise RebuildRefused(f"{wid} is already in this project ({vdir}) with other content; a version is never "
                                 "overwritten. Rebuild into another project, or deploy the one that is there")
        in_project = str(vdir)
    elif ids.workflows_root(project).exists() and not ids.is_curate_root(ids.workflows_root(project)):
        raise RebuildRefused(f"{ids.workflows_root(project)} exists and is not CURATE's (it has no "
                             f"{ids.WORKFLOWS_MARKER} file); nothing can be put there")
    uses = store.get_workflow(name, version)["uses"]["steps"]
    imported = T.imported_versions(store)
    steps = {}
    for u in uses:
        lbl = T.label(u["name"], u["version"])
        imp = imported.get(lbl)
        steps[u["step"]] = {
            "step": u["step"], "function": lbl, "code_hash": u["code_hash"], "spec_hash": u["spec_hash"],
            "imported": bool(imp), "code": str(store.function_dir(u["name"]) / f"v{u['version']}" / "main.py"),
            **({"export_path": imp.get("export_path"), "imported_at": imp.get("imported_at")} if imp else {}),
            "passed_here": passed_here(store, lbl, u["code_hash"], u["spec_hash"]) if imp else None}
    to_test = [s for s in _order(spec) if steps[s]["imported"] and not steps[s]["passed_here"]]
    run = set(to_test)
    for s in to_test:
        run |= _ancestors(spec, s)
    running = [s for s in _order(spec) if s in run]
    nodes = {n["name"]: n for n in spec["nodes"]}
    writers = {o["name"]: n["name"] for n in spec["nodes"] for o in n.get("outputs") or []}
    files, skipped = _test_files(test_data)
    used: set[str] = set()
    externals = {}
    for s in running:
        ext = [i["name"] for i in nodes[s].get("inputs") or [] if i["name"] not in writers]
        externals[s] = [{"name": e, "given": [f["name"] for f in _matches(e, files)]} for e in ext]
        used |= {g for x in externals[s] for g in x["given"]}
    unmatched = [f["name"] for f in files if f["name"] not in used]
    secrets_ = {s: list(nodes[s].get("secrets") or []) for s in running if nodes[s].get("secrets")}
    pid = _digest(wid, vhash, [steps[s] for s in sorted(steps)], in_project, str(project),
                  [(f["name"], f["size"], _file_sha(f["path"])) for f in files])
    out = {"id": pid, "workflow_id": wid, "catalog": str(store.root), "project": str(project),
           "version_hash": vhash, "in_project": in_project, "steps": [steps[s] for s in _order(spec)],
           "to_test": to_test, "running": running, "externals": externals, "secrets": secrets_,
           "test_data": [f["name"] for f in files], "unmatched": unmatched, "skipped": skipped}
    out["lines"] = plan_lines(out)
    return out


def _file_sha(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def plan_lines(p: dict) -> list[str]:
    wid = p["workflow_id"]
    lines = [f"Rebuild `{wid}` from the catalog into `{p['project']}`"
             + (f" (it is already there, identical: nothing is put into the project)" if p["in_project"] else "")]
    imported = [s for s in p["steps"] if s["imported"]]
    if not imported:
        lines.append("No step uses a function imported from another catalog: nothing is tested here, nothing to ask.")
    for s in imported:
        lines.append(f"- `{s['step']}` → `{s['function']}`: imported "
                     + (f"{(s.get('imported_at') or '')[:10]} " if s.get("imported_at") else "")
                     + (f"from the export `{s['export_path']}`" if s.get("export_path") else "from an export")
                     + (f"; {tested_where(s['passed_here'])}" if s["passed_here"] else "; not stub-tested here yet")
                     + f". Its code: `{s['code']}`")
    if p["to_test"]:
        lines += ["", f"Before it goes into the project, these steps are stub-tested here, in this order (the "
                  f"imported ones, and the steps they read from): this **runs their code on this machine**, "
                  f"with only the secrets each declares:"]
        warn = ("**This code runs as you: it can read your files, including saved keys, and use the network. "
                "Continue only if you trust where it came from.**")
        for s in p["running"]:
            st = next(x for x in p["steps"] if x["step"] == s)
            ext = p["externals"].get(s) or []
            lines.append(f"  - `{s}` ({st['function']}"
                         + (", **imported**" if st["imported"] and not st["passed_here"] else
                            ", imported, already passed here" if st["imported"] else ", saved here") + ")"
                         + (f"; secrets: {', '.join(p['secrets'][s])}" if s in p["secrets"] else "")
                         + ("; reads from outside the workflow: " + ", ".join(
                             f"{e['name']} ({'from --test-data: ' + ', '.join(e['given']) if e['given'] else 'not given: an empty file stands in, and the step is not tested here'})"
                             for e in ext) if ext else ""))
        if not p["secrets"]:
            lines.append("  No step that runs declares a secret.")
        lines.append(warn)
    if p["test_data"]:
        lines.append(f"--test-data: {len(p['test_data'])} files read"
                     + (f"; not matched to any input, so not used: {', '.join(p['unmatched'])}" if p["unmatched"] else ""))
    lines += [f"--test-data: {s}" for s in p["skipped"]]
    lines += ["", "Nothing is written or run until you confirm this plan: --confirm " + p["id"]]
    return lines


# ── the rebuild ──────────────────────────────────────────────────────────────

def _default_runner(session: Path, step: str) -> dict:
    import stubtest
    return stubtest.run_stubtest(session, step, "strict", only_secrets=True)


def _session(d: Path, approved: dict, running: list[str], test_files: list[dict]) -> Path:
    """The temporary session folder stubtest.py reads: state.json (the spec, strict) and functions/<step>/."""
    from curate_models import FunctionSpec, clean_dependencies
    import scratch
    spec = approved["spec"]
    d.mkdir()
    (d / "state.json").write_text(json.dumps({"kind": "rebuild-test", "spec": spec, "stubtest_mode": "strict"}))
    writers = {o["name"] for n in spec["nodes"] for o in n.get("outputs") or []}
    for n in spec["nodes"]:
        if n["name"] not in running:
            continue
        nd = d / "functions" / n["name"]
        (nd / "test_data").mkdir(parents=True)
        (nd / "test_output").mkdir()
        (nd / f"{n['name']}.py").write_text(n["code"])
        (nd / f"{n['name']}.deps.txt").write_text("".join(f"{x}\n" for x in clean_dependencies(n.get("dependencies") or [])))
        fs = FunctionSpec.model_validate({**n, "inputs": [i for i in n.get("inputs") or [] if i["name"] not in writers]})
        scratch.seed_test_data(nd / "test_data", fs, test_files)
    return d


def _classify(p: dict, approved: dict, results: dict[str, dict]) -> dict[str, dict]:
    spec = approved["spec"]
    out: dict[str, dict] = {}
    for s in p["running"]:
        r = results.get(s)
        parents = {e["from_node"] for e in spec.get("edges") or [] if e["to_node"] == s}
        bad_up = [a for a in parents if a in out and out[a]["result"] != PASSED]  # (a bad grandparent makes a bad parent)
        empty = list((r or {}).get("empty_external_inputs") or [])
        if r is None:
            res, why = UNTESTED, "it was not run"
        elif bad_up:
            res = UNTESTED
            why = "it reads from " + ", ".join(f"{a}, which {'failed here' if out[a]['result'] == FAILED else 'was not tested here'}"
                                             for a in sorted(bad_up))
        elif empty:
            res, why = UNTESTED, f"it needs {', '.join(empty)} from outside the workflow, which was missing (an empty file stood in)"
        elif r.get("ok"):
            res, why = PASSED, None
        else:
            res, why = FAILED, "its stub test failed on real inputs"
        out[s] = {"result": res, "reason": why, "ok": bool((r or {}).get("ok")), "missing": empty,
                  "tail": ((r or {}).get("tail") or "")[-TAIL:] if res == FAILED or (r and not r.get("ok")) else ""}
    return out


def run(store: Store, wid: str, project, confirm: str, test_data=None, continue_untested=False,
        runner=None) -> dict:
    """Rebuild after the user confirmed plan `confirm`. See the module docstring."""
    project = Path(project).resolve()
    cleaned = clean_leftovers(project)
    p = plan(store, wid, project, test_data)
    if p["id"] != confirm:
        raise PlanChanged(f"the plan changed since it was shown (it is {p['id']} now, not {confirm}): the catalog, the "
                          "project or --test-data changed. Nothing was run or written; show the plan again")
    name, version = ids.parse_workflow_id(wid)
    runner = runner or _default_runner
    by_step = {s["step"]: s for s in p["steps"]}
    tested: dict[str, dict] = {}
    if p["to_test"]:
        files, _ = _test_files(test_data)
        with claimed(temp_base() / f"{os.getpid()}-{secrets.token_hex(4)}") as folder:
            with tempfile.TemporaryDirectory(prefix="curate-rebuild-plan-") as t:
                approved = _rebuild(store, name, version, Path(t) / wid)
            session = _session(folder, approved, p["running"], files)
            results = {}
            for s in p["running"]:
                results[s] = runner(session, s)
            tested = _classify(p, approved, results)
        at, host = _now(), machine()
        stops = any(r["result"] == FAILED and by_step[x]["imported"] for x, r in tested.items())
        with store.lock():
            for s, r in tested.items():
                st = by_step[s]
                if not st["imported"] or st["passed_here"]:
                    continue
                base_entry = {"code_hash": st["code_hash"], "spec_hash": st["spec_hash"], "at": at, "machine": host,
                              "workflow": wid, "mode": "strict"}
                if r["result"] == PASSED:
                    _record(store, st["function"], {"result": PASSED, **base_entry,
                                                    **({"test_data": True} if test_data else {})})
                elif r["result"] == UNTESTED and continue_untested and not stops:
                    _record(store, st["function"], {"result": UNTESTED, "reason": r["reason"], "continued": True,
                                                    "project": str(project), **base_entry})
    failed = [s for s, r in tested.items() if r["result"] == FAILED and by_step[s]["imported"]]
    untested = [s for s, r in tested.items() if r["result"] == UNTESTED and by_step[s]["imported"]]
    out = {"plan": p, "tested": tested, "failed": failed, "untested": untested, "cleaned": cleaned,
           "written": None, "continued": bool(untested and continue_untested)}
    if failed:
        out["stopped"] = "failed"
        return out
    if untested and not continue_untested:
        out["stopped"] = "not tested here"
        out["missing"] = sorted({m for r in tested.values() for m in r["missing"]})
        return out
    if not p["in_project"]:
        out["written"] = _put(store, name, version, wid, project, p["version_hash"])
    _write_note(project, wid, p, tested)
    return out


def _put(store: Store, name: str, version: int, wid: str, project: Path, vhash: str) -> str:
    """Build into workflows/.<wid>.tmp-rebuild-<pid>-<token>/ and rename it to workflows/<wid>/ there."""
    ids.claim_workflows_root(project)
    dest = ids.workflows_root(project) / wid
    with claimed(dest.parent / f".{wid}.tmp-rebuild-{os.getpid()}-{secrets.token_hex(3)}") as tmp:
        _rebuild(store, name, version, tmp)
        if ids.version_hash(tmp) != vhash:
            raise RebuildRefused(f"{wid}: the rebuilt version does not have the version hash the plan showed; "
                                 "nothing was put into the project")
        try:
            os.rename(tmp, dest)
        except OSError as e:
            raise RebuildRefused(f"{wid} appeared in the project while rebuilding; nothing was overwritten") from e
    ids._read_only(dest)
    return str(dest)


def note_path(project, wid: str) -> Path:
    return Path(project) / ".curate" / REBUILT / f"{wid}.json"


def _write_note(project: Path, wid: str, p: dict, tested: dict) -> None:
    imported = [s for s in p["steps"] if s["imported"]]
    if not imported:
        return
    entries = []
    for s in imported:
        r = tested.get(s["step"])
        prior = s["passed_here"]
        entries.append({"step": s["step"], "function": s["function"], "code_hash": s["code_hash"],
                        "spec_hash": s["spec_hash"], "export_path": s.get("export_path"),
                        "result": PASSED if prior or (r and r["result"] == PASSED) else UNTESTED,
                        "reason": None if prior or (r and r["result"] == PASSED) else (r or {}).get("reason"),
                        "at": (prior or {}).get("at") or _now(), "machine": (prior or {}).get("machine") or machine()})
    path = note_path(project, wid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(3)}")
    tmp.write_bytes(_json_bytes({"format": 1, "workflow_id": wid, "catalog": p["catalog"], "rebuilt_at": _now(),
                                 "version_hash": p["version_hash"], "imported": entries}))
    os.replace(tmp, path)


def result_lines(out: dict) -> list[str]:
    p = out["plan"]
    lines = []
    if out.get("cleaned"):
        lines.append(f"Deleted {len(out['cleaned'])} folder(s) a rebuild that was stopped left behind.")
    for s in p["running"]:
        r = out["tested"].get(s)
        if not r:
            continue
        st = next(x for x in p["steps"] if x["step"] == s)
        mark = "" if st["imported"] else " (saved here; tested to feed the steps after it, not recorded)"
        lines.append(f"- `{s}` ({st['function']}): **{r['result']}**{mark}" + (f": {r['reason']}" if r["reason"] else ""))
        if r["tail"]:
            lines += ["  ```", *("  " + x for x in r["tail"].strip().splitlines()[-25:]), "  ```"]
    if out.get("stopped") == "failed":
        lines += ["", f"Stopped: {', '.join(f'`{s}`' for s in out['failed'])} failed here on real inputs. Nothing was "
                  "put into the project, and no pass was recorded for it. (The temporary test folder is deleted; its "
                  "error is above.)"]
    elif out.get("stopped"):
        lines += ["", f"Not tested here: {', '.join(f'`{s}`' for s in out['untested'])}."
                  + (f" Missing from outside the workflow: {', '.join(out['missing'])}." if out.get("missing") else "")
                  + " Nothing was put into the project. Choose: give the files with --test-data <folder> (the plan is "
                  "shown again), continue anyway (--continue-untested; recorded, and \"Start this run?\" says so), or stop."]
    else:
        if out["written"]:
            lines.append(f"Put into the project: `{out['written']}` (version hash {p['version_hash'][:12]}).")
        else:
            lines.append(f"`{p['workflow_id']}` is already in the project, identical: nothing was put there.")
        if out["continued"]:
            lines.append(f"Continued although {', '.join(f'`{s}`' for s in out['untested'])} "
                         f"{'was' if len(out['untested']) == 1 else 'were'} not tested here (your choice, recorded).")
        lines.append(f"Deploy it with: /curate-skills:curate --start-at deploy --workflow {p['workflow_id']}")
    return lines


# ── "Start this run?" ────────────────────────────────────────────────────────

def start_lines(project, wid: str, version_hash: str) -> list[str]:
    """For "Start this run?": the version's imported functions and whether each was stub-tested here. From
    <project>/.curate/rebuilt/<wid>.json (what the rebuild found), brought up to date from the catalog's
    tested/ records when the catalog can be read. [] for a version that was not rebuilt from a catalog."""
    path = note_path(project, wid)
    try:
        note = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return []
    if note.get("version_hash") != version_hash:
        return [f"{path} is about another version of {wid} than the one in the project; whether its functions "
                "were imported is not known"]
    store, readable = Store(note.get("catalog") or ""), False
    try:
        readable = bool(note.get("catalog")) and (store.root / "functions").is_dir()
    except OSError:
        pass
    out = []
    for e in note.get("imported") or []:
        got = passed_here(store, e["function"], e["code_hash"], e["spec_hash"]) if readable else None
        if got:
            out.append(f"`{e['step']}` ({e['function']}, imported): {tested_where(got)}")
        elif e.get("result") == PASSED:
            out.append(f"`{e['step']}` ({e['function']}, imported): {tested_where(e)}"
                       + ("" if readable else " (as recorded at rebuild)"))
        else:
            out.append(f"`{e['step']}` ({e['function']}, imported): **not tested here**: {e.get('reason')}; you chose "
                       "to continue at rebuild")
    if out and not readable:
        out.append(f"(the catalog {note.get('catalog')} cannot be read now: these are the results recorded at rebuild "
                   f"{(note.get('rebuilt_at') or '')[:10]})")
    return out
