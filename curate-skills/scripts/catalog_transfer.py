"""Export and import of the new catalog (catalog_store.py; step 13, commit 9b).

An export is a folder in the catalog's layout, without its marker, reservations or .tmp/:

  export.json                                {"format": 1, "exported_at", "functions": [{"name", "version",
                                             "code_hash", "spec_hash"}], "workflows": ["<name>-v<N>"],
                                             "derived_from": {"name@v<N>": {"name", "version", "code_hash",
                                             "spec_hash"} or null}}: what it holds, and the hashes of every
                                             version a function in it says it was derived from
  functions/<name>/function.json, v<N>/{main.py, spec.json, meta.json}
  workflows/<name>/workflow.json,  v<N>/{workflow.yml, inputs.yml, approved.json, uses.json}

A workflow brings the function versions its uses.json names. approved.json's stored_from.project is
only the project folder's name. An export that would hold the home folder's path anywhere else is refused
(every file named at once) unless --allow-home-path; the user name alone is a warning.

Import never runs code and never overwrites. The export is read and checked first (regular files with the
layout's names only, no links, at most MAX_FILE bytes each; both hashes of every version; every link of
every workflow); then a plan says what would happen, and nothing is written until the user confirms that
plan's ID (catalog_cmd.py import ... --confirm ID). Planning writes nothing, not even .tmp/.

  A function of the export is the same function as the catalog's of that name if one version is identical
  (both hashes). Otherwise it is a name conflict, and the user chooses: next version, or another name. An
  earlier import's record (imports/*.json) that put their function under another name, and still checks
  out, is followed without a question.
  Numbers: a name new here keeps the export's numbers; the same function keeps a version's number if it is
  free here, else the highest + 1; "next version" is always the highest + 1. Identical content (both
  hashes) under the target name is linked, never written again. The plan says when an imported version
  becomes a function's or workflow's latest.
  Fields with a function name or version: the folders, function.json "name", uses.json "name"/"version",
  meta.json "derived_from" (mapped to the version it names here; else kept as "derived_from_export" with
  the name, version and hashes). main.py and spec.json hold no name, so the hashes never change, and
  approved.json (outside the version hash; checked on every read by execution.approved_from_version) is kept as it is: its catalog_id values are history.
  Labels of a function or workflow already here are never changed (only "latest" follows the folders).
  A workflow version identical here (ignoring stored_from) is linked; other content under that ID, a
  number reserved here, or a name that is here (versions or reservations) with no identical version is
  refused: that workflow only.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

import catalog_workflow
import ids
from catalog_store import (DamagedVersion, NAME, StoreError, VERSION_DIR, Store, _json_bytes, check_function,
                           old_entries)

FORMAT = 1
MAX_FILE = 10 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
IMPORTS = "imports"
FUNCTION_FILES = ("main.py", "spec.json", "meta.json")
WORKFLOW_VERSION_FILES = ("workflow.yml", "inputs.yml", "approved.json", "uses.json")


class TransferError(Exception):
    """Nothing was exported or imported; the reason is for the user."""


class PlanChanged(TransferError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def label(name: str, version: int) -> str:
    return f"{name}@v{version}"


def _uses_bytes(uses: dict) -> bytes:
    return (json.dumps(uses, indent=2) + "\n").encode()


# ── export ───────────────────────────────────────────────────────────────────

def _function_selection(store: Store, wanted: list[str] | None) -> set[tuple[str, int]]:
    out = set()
    for item in wanted if wanted is not None else store.function_names():
        m = re.fullmatch(r"([a-z0-9_]+)(?:@v([1-9][0-9]*))?", item.strip())
        if not m or not store.function_versions(m.group(1)):
            raise TransferError(f"no function {item!r} in {store.root}")
        name, version = m.group(1), m.group(2)
        if version and int(version) not in store.function_versions(name):
            raise TransferError(f"no function {item!r} in {store.root}")
        out |= {(name, int(version))} if version else {(name, v) for v in store.function_versions(name)}
    return out


def _workflow_selection(store: Store, wanted: list[str] | None) -> set[tuple[str, int]]:
    out = set()
    for item in wanted if wanted is not None else store.workflow_names():
        item = item.strip()
        try:
            if store.workflow_versions(item):
                out |= {(item, v) for v in store.workflow_versions(item)}
                continue
        except StoreError:
            pass
        try:
            name, version = ids.parse_workflow_id(item)
            if version in store.workflow_versions(name):
                out.add((name, version))
                continue
        except (ids.IdError, StoreError):
            pass
        raise TransferError(f"no workflow {item!r} in {store.root}")
    return out


def export(store: Store, out: Path, functions: list[str] | None = None, workflows: list[str] | None = None,
           allow_home_path: bool = False) -> dict:
    """Write an export of these functions (name: every version; name@v<N>) and workflows (name: every
    version; <name>-v<N>) to the new folder `out`; nothing selected: the whole catalog."""
    store.check_format()
    out = Path(out).expanduser().absolute()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise TransferError(f"{out} already exists and is not an empty folder; nothing was exported")
    whole = functions is None and workflows is None
    fsel = _function_selection(store, functions if not whole else None) if (whole or functions) else set()
    wsel = _workflow_selection(store, workflows if not whole else None) if (whole or workflows) else set()
    files: dict[str, bytes] = {}
    problems: list[str] = []
    for name, version in sorted(wsel):
        try:
            got = store.get_workflow(name, version)
            store.check_uses(got["uses"].get("steps") or [])
        except StoreError as e:
            problems.append(str(e))
            continue
        approved = dict(got["approved"])
        src = dict(approved.get("stored_from") or {})
        if src.get("project"):
            src["project"] = Path(str(src["project"])).name
        approved["stored_from"] = src
        base = f"workflows/{name}/v{version}/"
        for f in WORKFLOW_VERSION_FILES:
            if f == "approved.json":
                files[base + f] = catalog_workflow.approved_bytes(approved)
            elif f in got["files"]:
                files[base + f] = got["files"][f]
        for u in got["uses"].get("steps") or []:
            fsel.add((u["name"], u["version"]))
        wj = store.workflow_dir(name) / "workflow.json"
        if wj.exists():
            files[f"workflows/{name}/workflow.json"] = wj.read_bytes()
    listed, derived = [], {}
    for name, version in sorted(fsel):
        folder = store.function_dir(name) / f"v{version}"
        try:
            got = store.get_function(name, version)
        except StoreError as e:
            problems.append(str(e))
            continue
        for f in FUNCTION_FILES:
            files[f"functions/{name}/v{version}/{f}"] = (folder / f).read_bytes()
        fj = store.function_dir(name) / "function.json"
        if fj.exists():
            files[f"functions/{name}/function.json"] = fj.read_bytes()
        listed.append({"name": name, "version": version, "code_hash": got["meta"]["code_hash"],
                       "spec_hash": got["meta"]["spec_hash"]})
        if target := got["meta"].get("derived_from"):
            derived[target] = _target(store, target)
    if problems:
        raise TransferError("nothing was exported; these cannot be read:\n" + "\n".join(f"- {p}" for p in problems))
    manifest = {"format": FORMAT, "exported_at": _now(), "functions": listed,
                "workflows": [f"{n}-v{v}" for n, v in sorted(wsel)], "derived_from": derived}
    files["export.json"] = _json_bytes(manifest)
    home, user = str(Path.home()).encode(), getpass.getuser().encode()
    with_home = sorted(rel for rel, data in files.items() if home in data)
    with_user = sorted(rel for rel, data in files.items() if rel not in with_home and user and
                       re.search(rb"(?<![A-Za-z0-9])" + re.escape(user) + rb"(?![A-Za-z0-9])", data))
    if with_home and not allow_home_path:
        raise TransferError(f"nothing was exported: these files hold your home folder's path ({home.decode()}):\n"
                            + "\n".join(f"- {r}" for r in with_home)
                            + "\nExport anyway with --allow-home-path, if that is fine for whoever gets it.")
    partial = out.parent / f".{out.name}.partial-{secrets.token_hex(4)}"
    try:
        for rel, data in files.items():
            (partial / rel).parent.mkdir(parents=True, exist_ok=True)
            (partial / rel).write_bytes(data)
        if out.exists():
            out.rmdir()  # empty, checked above
        os.rename(partial, out)
    except OSError as e:
        raise TransferError(f"nothing was exported: {e}") from e
    warnings = [f"{r} holds your user name ({user.decode()})" for r in with_user]
    warnings += [f"{r} holds your home folder's path (--allow-home-path)" for r in with_home]
    return {"out": str(out), "functions": [label(f["name"], f["version"]) for f in listed],
            "workflows": manifest["workflows"], "warnings": warnings}


def _target(store: Store, target: str) -> dict | None:
    m = re.fullmatch(r"([a-z0-9_]+)@v([1-9][0-9]*)", str(target))
    if not m:
        return None
    try:
        got = store.get_function(m.group(1), int(m.group(2)))
    except StoreError:
        return {"name": m.group(1), "version": int(m.group(2)), "code_hash": None, "spec_hash": None}
    return {"name": got["name"], "version": got["version"], "code_hash": got["meta"]["code_hash"],
            "spec_hash": got["meta"]["spec_hash"]}


# ── reading an export ────────────────────────────────────────────────────────

FUNCTION_PATH = re.compile(r"functions/([a-z0-9_]+)(?:/function\.json|/v([1-9][0-9]*)/(main\.py|spec\.json|meta\.json))")
WORKFLOW_PATH = re.compile(r"workflows/([a-z0-9]+(?:-[a-z0-9]+)*)(?:/workflow\.json|/v([1-9][0-9]*)/"
                           r"(workflow\.yml|inputs\.yml|approved\.json|uses\.json))")
DIR_PATH = re.compile(r"functions|workflows|functions/[a-z0-9_]+(?:/v[1-9][0-9]*)?|"
                      r"workflows/[a-z0-9]+(?:-[a-z0-9]+)*(?:/v[1-9][0-9]*)?")


def read_export(path) -> dict:
    """Every file of the export, checked: {"root", "manifest", "functions": {name: {version: checked
    version (check_function) + "files"}}, "function_labels": {name: dict}, "workflows": {name: {version:
    {"files", "uses", "approved"}}}, "workflow_labels": {name: dict}, "digest"}. TransferError lists every
    problem; nothing in the export is run."""
    root = Path(path).expanduser().absolute()
    if not root.is_dir():
        raise TransferError(f"{root} is not a folder")
    if not (root / "export.json").is_file():
        n = old_entries(root)
        if n["functions"] or n["workflows"]:
            raise TransferError(f"{root} holds entries of the older catalog layout ({n['functions']} functions, "
                                f"{n['workflows']} workflows). This version of CURATE imports only folders made by "
                                "`catalog export`; nothing was imported.")
        raise TransferError(f"{root} is not a folder made by `catalog export` (it has no export.json); nothing was imported")
    problems, files, total = [], {}, 0

    def walk(folder: Path, rel: str):
        nonlocal total
        for entry in sorted(os.scandir(folder), key=lambda e: e.name):
            r = f"{rel}{entry.name}"
            st = entry.stat(follow_symlinks=False)
            if entry.is_symlink():
                problems.append(f"{r}: a link")
            elif entry.is_dir(follow_symlinks=False):
                if DIR_PATH.fullmatch(r):
                    walk(Path(entry.path), r + "/")
                else:
                    problems.append(f"{r}/: not part of an export")
            elif not entry.is_file(follow_symlinks=False):
                problems.append(f"{r}: not a regular file")
            elif not (r == "export.json" or FUNCTION_PATH.fullmatch(r) or WORKFLOW_PATH.fullmatch(r)):
                problems.append(f"{r}: not part of an export")
            elif st.st_size > MAX_FILE:
                problems.append(f"{r}: {st.st_size} bytes, more than {MAX_FILE}")
            else:
                total += st.st_size
                fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as fh:
                    files[r] = fh.read(MAX_FILE + 1)
    walk(root, "")
    if total > MAX_TOTAL:
        problems.append(f"the export holds {total} bytes, more than {MAX_TOTAL}")
    if problems:
        raise TransferError("nothing was imported; the export has files it may not have:\n"
                            + "\n".join(f"- {p}" for p in problems))

    def js(rel):
        try:
            data = json.loads(files[rel])
        except (KeyError, ValueError, UnicodeDecodeError) as e:
            problems.append(f"{rel}: cannot be read ({'missing' if isinstance(e, KeyError) else e})")
            return {}
        if not isinstance(data, dict):
            problems.append(f"{rel}: not a JSON object")
            return {}
        return data
    manifest = js("export.json")
    if manifest and manifest.get("format") != FORMAT:
        raise TransferError(f"{root}/export.json is export format {manifest.get('format')!r}; this version of CURATE "
                            f"reads format {FORMAT}. Update curate-skills; nothing was imported.")
    functions: dict[str, dict[int, dict]] = {}
    labels, wlabels, workflows = {}, {}, {}
    for rel in sorted(files):
        if m := FUNCTION_PATH.fullmatch(rel):
            name, v = m.group(1), m.group(2)
            if v is None:
                labels[name] = js(rel)
            elif m.group(3) == "main.py":
                v = int(v)
                base = f"functions/{name}/v{v}/"
                missing = [f for f in FUNCTION_FILES if base + f not in files]
                if missing:
                    problems.append(f"{base}: {', '.join(missing)} missing")
                    continue
                spec, meta = js(base + "spec.json"), js(base + "meta.json")
                try:
                    got = check_function(name, v, files[base + "main.py"], spec, meta, base)
                except DamagedVersion as e:
                    problems.append(str(e))
                    continue
                functions.setdefault(name, {})[v] = {**got, "files": {f: files[base + f] for f in FUNCTION_FILES}}
            elif f"functions/{name}/v{v}/main.py" not in files:
                problems.append(f"functions/{name}/v{v}/: main.py missing")
        elif m := WORKFLOW_PATH.fullmatch(rel):
            name, v = m.group(1), m.group(2)
            if v is None:
                wlabels[name] = js(rel)
            elif m.group(3) == "uses.json":
                v = int(v)
                base = f"workflows/{name}/v{v}/"
                missing = [f for f in ("workflow.yml", "approved.json") if base + f not in files]
                if missing:
                    problems.append(f"{base}: {', '.join(missing)} missing")
                    continue
                uses, approved = js(base + "uses.json"), js(base + "approved.json")
                workflows.setdefault(name, {})[v] = {
                    "files": {f: files[base + f] for f in WORKFLOW_VERSION_FILES if base + f in files},
                    "uses": uses, "approved": approved}
            elif f"workflows/{name}/v{v}/uses.json" not in files:
                problems.append(f"workflows/{name}/v{v}/: uses.json missing")
    listed = {(f.get("name"), f.get("version")): f for f in manifest.get("functions") or [] if isinstance(f, dict)}
    have = {(n, v) for n, vs in functions.items() for v in vs}
    for key in sorted(set(listed) - have, key=str):
        problems.append(f"export.json lists {label(*key)}, which the export does not hold (or cannot be used)")
    for n, v in sorted(have - set(listed)):
        problems.append(f"functions/{n}/v{v}: not listed in export.json")
    for (n, v), f in listed.items():
        got = functions.get(n, {}).get(v)
        if got and (got["meta"]["code_hash"], got["meta"]["spec_hash"]) != (f.get("code_hash"), f.get("spec_hash")):
            problems.append(f"export.json gives other hashes for {label(n, v)} than its meta.json")
    wids = {f"{n}-v{v}" for n, vs in workflows.items() for v in vs}
    if wids != set(manifest.get("workflows") or []):
        problems.append(f"export.json lists the workflows {sorted(manifest.get('workflows') or [])}; the export holds "
                        f"{sorted(wids)}")
    for n, vs in workflows.items():
        for v, w in vs.items():
            if w["approved"] and w["approved"].get("workflow_id") != f"{n}-v{v}":
                problems.append(f"workflows/{n}/v{v}/approved.json is for {w['approved'].get('workflow_id')!r}")
            if w["uses"] and w["uses"].get("format") != catalog_workflow.USES_FORMAT:
                problems.append(f"workflows/{n}/v{v}/uses.json is format {w['uses'].get('format')!r}; this version of "
                                f"CURATE reads format {catalog_workflow.USES_FORMAT}")
                continue
            for u in w["uses"].get("steps") or []:
                if u.get("kind") not in catalog_workflow.KINDS:
                    problems.append(f"workflows/{n}/v{v}: step {u.get('step')} is of a kind this version of CURATE does "
                                    f"not know ({u.get('kind')!r})")
                    continue
                got = functions.get(u.get("name"), {}).get(u.get("version"))
                if got is None or (got["meta"]["code_hash"], got["meta"]["spec_hash"]) != (u.get("code_hash"), u.get("spec_hash")):
                    problems.append(f"workflows/{n}/v{v}: step {u.get('step')} uses {u.get('name')}@v{u.get('version')}, "
                                    "which the export does not hold with those hashes")
    if problems:
        raise TransferError("nothing was imported:\n" + "\n".join(f"- {p}" for p in problems))
    digest = hashlib.sha256(b"".join(r.encode() + b"\0" + hashlib.sha256(d).digest() for r, d in sorted(files.items())))
    return {"root": root, "manifest": manifest, "functions": functions, "function_labels": labels,
            "workflows": workflows, "workflow_labels": wlabels, "digest": digest.hexdigest()}


# ── the import plan ──────────────────────────────────────────────────────────

def parse_choices(text: str) -> dict[str, tuple[str, str | None]]:
    """{their function name: ("next", None) | ("name", new name)} from lines "split: next" or
    "split: name split_words" ('#' starts a comment)."""
    out = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([a-z0-9_]+)\s*:\s*(next|name\s+(\S+))", line)
        if not m:
            raise TransferError(f'not a choice: {raw.strip()!r}; write "<function>: next" or "<function>: name <new name>"')
        if m.group(1) in out:
            raise TransferError(f"{m.group(1)} is chosen twice")
        if m.group(3) and not NAME.fullmatch(m.group(3)):
            raise TransferError(f"{m.group(3)!r} is not a function name (lowercase letters, digits and _)")
        out[m.group(1)] = ("name", m.group(3)) if m.group(3) else ("next", None)
    return out


def _local(store: Store, name: str) -> dict[int, tuple[str, str] | None]:
    """{version: (code_hash, spec_hash), or None if it cannot be used} of a function here."""
    out = {}
    for v in store.function_versions(name):
        try:
            meta = store.get_function(name, v)["meta"]
            out[v] = (meta["code_hash"], meta["spec_hash"])
        except DamagedVersion:
            out[v] = None
    return out


def import_records(store: Store) -> list[dict]:
    folder = store.root / IMPORTS
    out = []
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            data = json.loads(p.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append({**data, "file": p.name})
    return out


def imported_versions(store: Store) -> dict[str, dict]:
    """{"name@v<N>": {"imported_at", "exported_at"}} of the function versions an import wrote here."""
    out = {}
    for r in import_records(store):
        for f in r.get("functions") or []:
            if f.get("created") and isinstance(f.get("to"), dict):
                out[label(f["to"]["name"], f["to"]["version"])] = {
                    "imported_at": r.get("started"), "exported_at": r.get("exported_at"),
                    "export_path": r.get("export_path"), "code_hash": (f.get("from") or {}).get("code_hash"),
                    "spec_hash": (f.get("from") or {}).get("spec_hash")}
    return out


def _mapped_name(store: Store, their: str, records: list[dict]) -> tuple[str | None, str | None]:
    """(the name an earlier import put their function under, if that still checks out; a note if it does not)."""
    for r in reversed(records):
        for f in r.get("functions") or []:
            src, to = f.get("from") or {}, f.get("to") or {}
            if src.get("name") != their or not to.get("name") or to.get("name") == their:
                continue
            local = _local(store, to["name"]).get(to.get("version"))
            if local == (src.get("code_hash"), src.get("spec_hash")):
                return to["name"], None
            return None, (f"an earlier import put their `{their}` under `{to['name']}`, which was removed or changed "
                          "since: choose again")
    return None, None


def plan(store: Store, export_: dict, choices: dict | None = None) -> dict:
    """What importing `export_` would do here. Reads only. {"id", "functions": [...], "workflows": [...],
    "questions": [...], "lines": [...], "writes": bool}."""
    store.check_format()
    choices = dict(choices or {})
    records = import_records(store)
    funcs, questions, notes, mapping = [], [], [], {}
    unknown = sorted(set(choices) - set(export_["functions"]))
    if unknown:
        raise TransferError(f"choices for functions the export does not hold: {', '.join(unknown)}")
    targets_taken: dict[str, str] = {}
    for their in sorted(export_["functions"]):
        versions = export_["functions"][their]
        theirs = {v: (g["meta"]["code_hash"], g["meta"]["spec_hash"]) for v, g in versions.items()}
        here = _local(store, their)
        same = bool(here) and any(h in set(here.values()) for h in theirs.values())
        mapped, note = (None, None) if same else _mapped_name(store, their, records)
        if note:
            notes.append(note)
        choice = choices.get(their)
        if not here and not mapped:
            target, mode = their, "new"
            if choice:
                raise TransferError(f"`{their}` is not a conflict here (no function of that name): no choice is needed")
        elif same:
            target, mode = their, "same"
            if choice:
                raise TransferError(f"`{their}` is the same function as the catalog's (a version is identical): no "
                                    "choice is needed")
        elif mapped and not choice:
            target, mode = mapped, "same"
        elif choice is None:
            have = ", ".join(f"v{v}" for v in sorted(here))
            questions.append({"function": their, "text": (
                f"`{their}`: this catalog has another function named {their} ({have}; no version is the same as "
                f"theirs). Choose: another name (\"{their}: name <new name>\"), or next version (\"{their}: next\": "
                f"their versions become {their}@v{max(here) + 1}…, and the newest is {their}'s latest, what reuse "
                "offers first)")})
            funcs.append({"their": their, "target": None, "mode": "ask", "versions": []})
            continue
        elif choice[0] == "next":
            target, mode = their, "next"
        else:
            target = choice[1]
            there = _local(store, target)
            if not there:
                mode = "new"
            elif any(h in set(there.values()) for h in theirs.values()):
                mode = "same"
            else:
                raise TransferError(f"`{target}` is another function here (no version is the same as their {their}); "
                                    "choose a free name")
        if target in targets_taken and targets_taken[target] != their:
            raise TransferError(f"`{targets_taken[target]}` and `{their}` would both go to `{target}`")
        targets_taken[target] = their
        here_t = _local(store, target)
        taken = set(here_t)
        entry = {"their": their, "target": target, "mode": mode, "versions": [], "new_name": not here_t}
        for v in sorted(versions):
            h = theirs[v]
            linked = next((lv for lv, lh in sorted(here_t.items()) if lh == h), None)
            if linked is not None:
                to, created = linked, False
            elif mode == "new":
                to, created = v, True
            elif mode == "same" and v not in taken:
                to, created = v, True
            else:
                to, created = max(taken) + 1, True
            taken.add(to)
            if created:
                here_t = {**here_t, to: h}
            mapping[label(their, v)] = (target, to)
            entry["versions"].append({"from": v, "to": to, "created": created, "hashes": h})
        latest_before = max(_local(store, target), default=None)
        latest_after = max(taken)
        entry["becomes_latest"] = (latest_before is not None and latest_after != latest_before and
                                   any(x["to"] == latest_after and x["created"] for x in entry["versions"]))
        funcs.append(entry)
    for f in funcs:  # the files each new version gets, now that every mapping is known
        for x in f["versions"]:
            if x["created"]:
                got = export_["functions"][f["their"]][x["from"]]
                x["meta"], x["derived_note"] = _meta(store, got["meta"], export_, mapping)
    wfs = _plan_workflows(store, export_, mapping) if not questions else []
    entry_id = _plan_id(store, export_, choices, funcs, wfs)
    for f in funcs:  # a label file an import that was stopped did not write yet
        f["labels_missing"] = bool(f["target"]) and bool(store.function_versions(f["target"])) and \
            not (store.function_dir(f["target"]) / "function.json").exists()
    missing_wf = sorted({w["name"] for w in wfs if w["action"] == "link"
                         and not (store.workflow_dir(w["name"]) / "workflow.json").exists()})
    out = {"id": entry_id, "functions": funcs, "workflows": wfs, "questions": questions, "notes": notes,
           "labels_missing": missing_wf,
           "writes": any(x["created"] for f in funcs for x in f["versions"])
           or any(w["action"] == "create" for w in wfs)
           or any(f.get("labels_missing") for f in funcs) or bool(missing_wf)}
    out["lines"] = plan_lines(store, export_, out)
    return out


def _meta(store: Store, meta: dict, export_: dict, mapping: dict) -> tuple[dict, str | None]:
    target = meta.get("derived_from")
    if not target:
        return meta, None
    if target in mapping:
        local = label(*mapping[target])
        return {**meta, "derived_from": local}, (None if local == target else f"derived from {local} (theirs: {target})")
    info = (export_["manifest"].get("derived_from") or {}).get(target)
    m = re.fullmatch(r"([a-z0-9_]+)@v([1-9][0-9]*)", target)
    if info and info.get("code_hash") and m:
        for name in dict.fromkeys([m.group(1)]):
            for v, h in sorted(_local(store, name).items()):
                if h == (info["code_hash"], info["spec_hash"]):
                    return {**meta, "derived_from": label(name, v)}, f"derived from {label(name, v)} (identical here)"
    rest = {k: v for k, v in meta.items() if k != "derived_from"}
    kept = info or ({"name": m.group(1), "version": int(m.group(2)), "code_hash": None, "spec_hash": None} if m
                    else {"name": target, "version": None, "code_hash": None, "spec_hash": None})
    return {**rest, "derived_from_export": kept}, f"derived from their {target}, which is not here (kept as derived_from_export)"


def _same_workflow(a: dict, b: dict) -> bool:
    """The same version: workflow.yml, inputs.yml, approved.json without stored_from, and uses.json."""
    def approved(files):
        data = json.loads(files["approved.json"])
        data.pop("stored_from", None)
        return data
    return (all(a.get(f) == b.get(f) for f in ("workflow.yml", "inputs.yml")) and approved(a) == approved(b)
            and json.loads(a["uses.json"]) == json.loads(b["uses.json"]))


def _plan_workflows(store: Store, export_: dict, mapping: dict) -> list[dict]:
    out = []
    for name in sorted(export_["workflows"]):
        here = set(store.workflow_versions(name))
        held = store.workflow_reservations(name)
        versions = export_["workflows"][name]
        rows, related = [], False
        for v in sorted(versions):
            w = versions[v]
            uses = {**w["uses"], "steps": [{**u, "name": mapping[label(u["name"], u["version"])][0],
                                            "version": mapping[label(u["name"], u["version"])][1]}
                                           for u in w["uses"].get("steps") or []]}
            files = {**w["files"], "uses.json": _uses_bytes(uses)}
            row = {"name": name, "version": v, "files": files, "uses": uses}
            if v in here:
                try:
                    old = store.get_workflow(name, v)
                    row["action"] = "link" if _same_workflow(old["files"], files) else "refuse"
                except StoreError as e:
                    row["action"], row["why"] = "refuse", str(e)
                if row["action"] == "refuse":
                    row.setdefault("why", f"{name}-v{v} is already in this catalog with other content; a version is "
                                          "never overwritten")
                related |= row["action"] == "link"
            elif v in held:
                r = held[v]
                row["action"], row["why"] = "refuse", (
                    f"{name}-v{v} is reserved here for {r.get('project') or 'an unknown project'} (session "
                    f"{r.get('session') or 'unknown'})")
            else:
                row["action"] = "create"
            rows.append(row)
        if (here or held) and not related:
            for row in rows:
                if row["action"] == "create":
                    row["action"], row["why"] = "refuse", (
                        f"this catalog has another workflow named {name} ({'versions ' + ', '.join(map(str, sorted(here))) if here else 'only reservations'}; "
                        "none is the same as theirs). A workflow cannot be renamed here (its name is in approved.json): "
                        "save it under another name on the machine it came from, then export again")
        for row in rows:
            if row["action"] == "refuse" and "reserved" in row.get("why", "") and "save it under" not in row["why"]:
                row["why"] += ("; save it under another name on the machine it came from, then export again")
        created = [r["version"] for r in rows if r["action"] == "create"]
        latest = max([*here, *created], default=None)
        for row in rows:
            row["becomes_latest"] = row["action"] == "create" and row["version"] == latest and latest not in here
            row["new_name"] = not here and not held
        out += rows
    return out


def _plan_id(store: Store, export_: dict, choices: dict, funcs: list, wfs: list) -> str:
    """What the plan was made from: the export, the choices, and everything it read here."""
    h = hashlib.sha256()
    h.update(export_["digest"].encode())
    h.update(json.dumps(sorted((k, list(v)) for k, v in choices.items())).encode())
    names = {f["target"] for f in funcs if f["target"]} | {f["their"] for f in funcs}
    for n in sorted(names):
        h.update(json.dumps([n, sorted(_local(store, n).items())], default=str).encode())
        fj = store.function_dir(n) / "function.json"
        h.update(fj.read_bytes() if fj.exists() else b"-")
    for n in sorted({w["name"] for w in wfs} | set(export_["workflows"])):
        h.update(json.dumps([n, store.workflow_versions(n), sorted(store.workflow_reservations(n))], default=str).encode())
        wj = store.workflow_dir(n) / "workflow.json"
        h.update(wj.read_bytes() if wj.exists() else b"-")
    h.update(json.dumps([(r["file"], r.get("status")) for r in import_records(store)]).encode())
    return h.hexdigest()[:12]


def plan_lines(store: Store, export_: dict, p: dict) -> list[str]:
    lines = [f"Import plan {p['id']} from `{export_['root']}` (exported {export_['manifest'].get('exported_at')}):"]
    if p["notes"]:
        lines += [f"- note: {n}" for n in p["notes"]]
    lines.append("Functions:")
    for f in p["functions"]:
        if f["mode"] == "ask":
            lines.append(f"- `{f['their']}`: **a choice is needed** (below)")
            continue
        parts = []
        for x in f["versions"]:
            frm, to = label(f["their"], x["from"]), label(f["target"], x["to"])
            if not x["created"]:
                parts.append(f"`{frm}` is already here as `{to}` (nothing to write)")
            else:
                parts.append(f"`{frm}` → new `{to}`" + (f" ({x['derived_note']})" if x.get("derived_note") else ""))
        how = {"new": "new here", "same": f"the same function as this catalog's {f['target']}", "next": "next version",
               }[f["mode"]]
        if f["target"] != f["their"]:
            how += f", under the name `{f['target']}`"
        lines.append(f"- `{f['their']}` ({how}): " + "; ".join(parts))
        if f.get("becomes_latest"):
            lines.append(f"  - `{f['target']}@v{max(x['to'] for x in f['versions'])}` becomes {f['target']}'s latest "
                         "(what reuse offers first)")
        if not f.get("new_name") and any(x["created"] for x in f["versions"]):
            theirs = export_["function_labels"].get(f["their"]) or {}
            ours = store.function_labels(f["target"])
            if (theirs.get("description"), theirs.get("keywords")) != (ours.get("description"), ours.get("keywords")):
                lines.append(f"  - your description and keywords of `{f['target']}` are kept; theirs: "
                             f"\"{' '.join(str(theirs.get('description') or '').split())[:160]}\"")
    if p["workflows"]:
        lines.append("Workflows:")
    for w in p["workflows"]:
        wid = f"{w['name']}-v{w['version']}"
        if w["action"] == "link":
            lines.append(f"- `{wid}` is already here (nothing to write)")
        elif w["action"] == "refuse":
            lines.append(f"- `{wid}` **cannot be imported:** {w['why']}")
        else:
            steps = ", ".join(f"{u['step']} → {u['name']}@v{u['version']}" for u in w["uses"]["steps"])
            lines.append(f"- `{wid}` → new" + (" (becomes its latest)" if w["becomes_latest"] and not w["new_name"] else "")
                         + f"; steps: {steps}")
    if p["questions"]:
        lines += ["", "Choices needed (write them to a file, one per line, then run the plan again with --choices):"]
        lines += [f"- {q['text']}" for q in p["questions"]]
        if export_["workflows"]:
            lines.append(f"Workflows ({', '.join(f'`{w}`' for w in export_['manifest'].get('workflows') or [])}) are planned once every "
                         "function has its place.")
    elif not p["writes"]:
        lines += ["", "Nothing to import: everything is already here."]
    else:
        if any(f.get("labels_missing") for f in p["functions"]) or p.get("labels_missing"):
            lines.append("Labels that a stopped import did not write yet are written too: "
                         + ", ".join([f"`{f['target']}`" for f in p["functions"] if f.get("labels_missing")]
                                     + [f"`{n}`" for n in p.get("labels_missing") or []]))
        lines += ["", f"Nothing is written until you confirm this plan: --confirm {p['id']}"]
    if any(x["created"] for f in p["functions"] for x in f["versions"]):
        lines.append("Imported functions were verified on the machine that saved them, not here: a session that "
                     "reuses one stub-tests it here before it runs.")
    return lines


# ── writing ──────────────────────────────────────────────────────────────────

def run_import(store: Store, export_: dict, choices: dict | None, confirm: str) -> dict:
    """Write what the plan with ID `confirm` says, if the plan made now under the lock still has that ID;
    PlanChanged (with the new plan) if not."""
    with store.lock():
        p = plan(store, export_, choices)
        if p["id"] != confirm:
            raise PlanChanged("the catalog or the export changed since plan " + confirm + " was shown; nothing was "
                              "written. Here is the plan now:\n" + "\n".join(p["lines"]))
        if p["questions"]:
            raise TransferError("nothing was written: a choice is still needed:\n"
                                + "\n".join(f"- {q['text']}" for q in p["questions"]))
        if not p["writes"]:
            return {"plan": p, "written": [], "record": None}
        started = _now()
        record = {"format": FORMAT, "started": started, "exported_at": export_["manifest"].get("exported_at"),
                  "export": export_["digest"], "export_path": str(export_["root"]), "status": "started",
                  "functions": [{"from": {"name": f["their"], "version": x["from"], "code_hash": x["hashes"][0],
                                          "spec_hash": x["hashes"][1]},
                                 "to": {"name": f["target"], "version": x["to"]}, "created": x["created"]}
                                for f in p["functions"] for x in f["versions"]],
                  "workflows": [{"id": f"{w['name']}-v{w['version']}", "action": w["action"]} for w in p["workflows"]]}
        (store.root / IMPORTS).mkdir(exist_ok=True)
        rec_path = store.root / IMPORTS / f"{started.replace(':', '').replace('+0000', 'Z')}-{secrets.token_hex(3)}.json"
        store._replace(rec_path, record)
        written = []
        for f in p["functions"]:
            created = [x for x in f["versions"] if x["created"]]
            for x in created:
                got = export_["functions"][f["their"]][x["from"]]
                files = dict(got["files"])
                if x["meta"] != got["meta"]:
                    files["meta.json"] = _json_bytes(x["meta"])
                store.publish(store.function_dir(f["target"]) / f"v{x['to']}", files)
                written.append(f"functions/{f['target']}/v{x['to']}")
            if created or f.get("labels_missing"):
                _function_labels(store, f, export_)
        for name in p["labels_missing"]:
            _workflow_labels(store, name, export_)
        for w in p["workflows"]:
            if w["action"] != "create":
                continue
            store.publish(store.workflow_dir(w["name"]) / f"v{w['version']}", w["files"])
            written.append(f"workflows/{w['name']}/v{w['version']}")
            _workflow_labels(store, w["name"], export_)
        store._replace(rec_path, {**record, "status": "done", "finished": _now()})
    return {"plan": p, "written": written, "record": str(rec_path)}


def _function_labels(store: Store, f: dict, export_: dict) -> None:
    path = store.function_dir(f["target"]) / "function.json"
    latest = max(store.function_versions(f["target"]))
    if path.exists():
        before = json.loads(path.read_bytes())
        after = {**before, "latest": latest}
    else:
        theirs = export_["function_labels"].get(f["their"]) or {}
        after = {**theirs, "name": f["target"], "latest": latest}
        before = None
    if after != before:
        store._replace(path, after)


def _workflow_labels(store: Store, name: str, export_: dict) -> None:
    path = store.workflow_dir(name) / "workflow.json"
    latest = max(store.workflow_versions(name))
    if path.exists():
        before = json.loads(path.read_bytes())
        after = {**before, "latest": latest}
    else:
        before, after = None, {**(export_["workflow_labels"].get(name) or {"name": name, "description": ""}),
                               "name": name, "latest": latest}
    if after != before:
        store._replace(path, after)
