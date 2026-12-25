# /// script
# requires-python = "==3.13.*"
# dependencies = ["pydantic==2.11.7", "rank-bm25==0.2.2", "cwl-utils==0.47", "pyyaml==6.0.2", "pegasus-wms.api==5.1.3"]
# ///
"""The catalog commands, on the new catalog (catalog_store.py; step 13): where, init, list, show, search,
label, doctor. Entries of the older layout in the same folder are never read as catalog content,
changed or deleted: they are only counted, for the message that says they are not used.

Usage (prints JSON {"ok": ..., "lines": [...]}: print "lines" as they are; exit 0 ok, 1 needs attention,
2 bad input):
  catalog_cmd.py where                     the folder, where that setting came from, format, what is in it
  catalog_cmd.py init                      create an empty catalog (the marker, functions/, workflows/)
  catalog_cmd.py list [--functions | --workflows]
  catalog_cmd.py show NAME [--function | --workflow]
                                           NAME: a function (latest version), name@v<N>, or a workflow
                                           (name: latest; <name>-v<N>). A bare name that is both: both
  catalog_cmd.py search (--query Q | --file F) [--k 5] [--keywords]
                                           the search reuse uses (wide, or keywords only); without
                                           --query or --file the query is read from stdin
  catalog_cmd.py label NAME [--function | --workflow] [--file F]
                                           the user's text from F or stdin, one per line:
                                           "description: <text>", "keywords: a, b" (a workflow: description
                                           only). As at Gate 5: no new version, and later saves keep it
  catalog_cmd.py doctor                    what is wrong in the catalog; reads only, fixes nothing
  catalog_cmd.py export OUT [--functions NAME...] [--workflows NAME...] [--allow-home-path]
                                           a new folder OUT with these (NAME, name@v<N>; a workflow: its name
                                           or <name>-v<N>, with the function versions it uses); none: all
  catalog_cmd.py import EXPORT [--choices F]  the plan: what would happen, and its ID; writes nothing
  catalog_cmd.py import EXPORT [--choices F] --confirm ID
                                           write that plan, if it is still the plan now (catalog_transfer.py)
  catalog_cmd.py rebuild WORKFLOW-ID [--project-dir P] [--test-data DIR]
                                           the plan: the imported functions to stub-test here first, the
                                           steps that would run, and its ID; writes and runs nothing
  catalog_cmd.py rebuild WORKFLOW-ID [--project-dir P] [--test-data DIR] --confirm ID [--continue-untested]
                                           test, then put the version into the project's workflows/
                                           (catalog_rebuild.py)
Each takes --catalog-dir DIR, --config-catalog-dir VALUE and --session S (the folder order: catalog_store.py
resolve_catalog_dir). Read commands never create the folder or the lock file.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import catalog_rebuild
import catalog_search
import catalog_store
import catalog_transfer
import catalog_workflow
import ids
from catalog_store import InputError, resolve_catalog_dir
from catalog_save import USERS, clean_keywords, short
from catalog_store import (CatalogUnavailable, DamagedVersion, FORMAT, LOCK, LinkProblem, MARKER, RESERVED, Store,
                           StoreError, TMP, old_entries, old_layout_note)


# ── the folder and the older layout ──────────────────────────────────────────

def _has_new(store: Store) -> bool:
    return bool(store.function_names() or store.workflow_names() or store._reservation_names())


def _check(store: Store) -> None:
    try:
        store.check_format()
    except CatalogUnavailable as e:
        raise InputError(f"{e}. Update curate-skills; nothing was read or changed") from e


def _header(store: Store, source: str) -> list[str]:
    root = store.root
    if not root.exists():
        return [f"Catalog: `{root}` (from {source}): it does not exist yet; the first save creates it"]
    marked = (root / MARKER).exists()
    return [f"Catalog: `{root}` (from {source})" + (f" · format {FORMAT}" if marked else "")]


def _start(store: Store, source: str) -> tuple[list[str], bool]:
    """(the first lines of a read command, whether there is anything to read)."""
    _check(store)
    lines = _header(store, source)
    if not store.root.exists():
        return lines, False
    has = _has_new(store)
    if note := old_layout_note(store.root, has):
        lines.append(note)
    if not has:
        lines.append("No functions or workflows yet.")
    return lines, has


# ── reading ──────────────────────────────────────────────────────────────────

def _used_by(store: Store, warnings: list[str]) -> dict[str, dict[str, list[int]]]:
    """{function name: {workflow name: [versions]}} from every workflow version's uses.json (D9)."""
    out: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for w in store.workflow_names():
        for v in store.workflow_versions(w):
            try:
                steps = store.get_workflow(w, v)["uses"].get("steps") or []
            except StoreError as e:
                warnings.append(f"skipped: {e}")
                continue
            for u in steps:
                if u.get("kind") == "function" and isinstance(u.get("name"), str):
                    if v not in out[u["name"]][w]:
                        out[u["name"]][w].append(v)
    return out


def _used_text(by: dict[str, list[int]]) -> str:
    if not by:
        return "used by none"
    versions = sum(len(v) for v in by.values())
    return f"used by {len(by)} workflow{'s' * (len(by) != 1)} ({versions} version{'s' * (versions != 1)})"


def _function_labels(store: Store, name: str, warnings: list[str]) -> dict:
    try:
        return store.function_labels(name)
    except StoreError as e:
        warnings.append(f"{name}: {e}")
        return {"description": "", "keywords": [], "latest": store.latest_version(name)}


def _workflow_labels(store: Store, name: str, warnings: list[str]) -> dict:
    try:
        return store.workflow_labels(name)
    except StoreError as e:
        warnings.append(f"{name}: {e}")
        return {"description": "", "latest": max(store.workflow_versions(name), default=None)}


def cmd_list(store: Store, source: str, what: str) -> dict:
    lines, has = _start(store, source)
    warnings: list[str] = []
    functions, workflows = [], []
    if has:
        used = _used_by(store, warnings)
        for n in store.function_names() if what in ("all", "functions") else []:
            versions = store.function_versions(n)
            lab = _function_labels(store, n, warnings)
            functions.append({"name": n, "latest": max(versions), "versions": versions, "description": lab.get("description"),
                              "keywords": lab.get("keywords") or [],
                              "used_by": {w: v for w, v in sorted(used.get(n, {}).items())}})
        for w in store.workflow_names() if what in ("all", "workflows") else []:
            versions = store.workflow_versions(w)
            lab = _workflow_labels(store, w, warnings)
            workflows.append({"name": w, "latest": max(versions), "versions": versions, "description": lab.get("description")})
    if what in ("all", "functions") and has:
        lines += ["", f"Functions: {len(functions)}"] + [
            f"- `{f['name']}` v{f['latest']}" + (f" ({len(f['versions'])} versions)" if len(f["versions"]) > 1 else "")
            + f" · {_used_text(f['used_by'])} · {short(f['description']) or '(no description)'}" for f in functions]
    if what in ("all", "workflows") and has:
        lines += ["", f"Workflows: {len(workflows)}"] + [
            f"- `{w['name']}` v{w['latest']}" + (f" ({len(w['versions'])} versions)" if len(w["versions"]) > 1 else "")
            + f" · {short(w['description']) or '(no description)'}" for w in workflows]
    if warnings:
        lines += ["", "Left out (run doctor for details):"] + [f"- {w}" for w in warnings]
    return {"ok": True, "functions": functions, "workflows": workflows, "warnings": warnings, "lines": lines}


def _io(items) -> list[str]:
    out = []
    for i in items or []:
        bits = [f"`{i.get('slot')}`", f"{i.get('gets') or 'one'} {i.get('type') or 'any'}"]
        if i.get("example_file"):
            bits.append(f"({i['example_file']})")
        out.append(" ".join(bits) + (f" — {i['description']}" if i.get("description") else ""))
    return out or ["none"]


def _function_lines(store: Store, name: str, version: int | None, used: dict) -> tuple[dict, list[str]]:
    got = store.get_function(name, version)  # DamagedVersion says why
    versions = store.function_versions(name)
    warnings: list[str] = []
    lab = _function_labels(store, name, warnings)
    spec, meta = got["spec"], got["meta"]
    params = spec.get("params") or {}
    lines = [f"### Function `{name}@v{got['version']}` (versions {', '.join(map(str, versions))}; latest {max(versions)})",
             f"- description: {_one(lab.get('description'))}",
             f"- keywords: {', '.join(lab.get('keywords') or []) or 'none'}"]
    if spec.get("description") != lab.get("description"):
        lines.append(f"- this version's own description: {_one(spec.get('description'))}")
    lines += ["- inputs: " + "; ".join(_io(spec.get("inputs"))), "- outputs: " + "; ".join(_io(spec.get("outputs"))),
              f"- ranked: {'yes' if params.get('ranked') else 'no'}",
              f"- packages: {', '.join(meta.get('packages') or []) or 'none'}",
              f"- secrets: {', '.join(spec.get('secrets') or []) or 'none'}",
              f"- saved from: {meta.get('workflow') or 'unknown'} · created {meta.get('created') or 'unknown'}"]
    if meta.get("derived_from"):
        lines.append(f"- derived from: {meta['derived_from']}")
    if (theirs := meta.get("derived_from_export")):
        lines.append(f"- derived from (in the export it came from): {theirs.get('name')}@v{theirs.get('version')}")
    if (imp := catalog_transfer.imported_versions(store).get(f"{name}@v{got['version']}")):
        lines.append(f"- imported {str(imp.get('imported_at'))[:10]} from an export: verified on the machine that "
                     "saved it, not here")
    if meta.get("change_note"):
        lines.append(f"- what changed: {_one(meta['change_note'])}")
    by = {w: vs for w, vs in used.get(name, {}).items()}
    this = sorted(f"{w} v{v}" for w, vs in by.items() for v in vs
                  if _uses_version(store, w, v, name) == got["version"])
    lines += [f"- {_used_text(by)}" + (f"; this version by {', '.join(this)}" if this else
                                       "; none of them uses this version" if by else ""),
              f"- code hash {meta.get('code_hash')}", f"- spec hash {meta.get('spec_hash')}"]
    return {"kind": "function", "name": name, "version": got["version"], "versions": versions, "labels": lab,
            "spec": spec, "meta": meta, "used_by": by}, lines


def _uses_version(store: Store, w: str, v: int, name: str) -> int | None:
    try:
        for u in store.get_workflow(w, v)["uses"].get("steps") or []:
            if u.get("name") == name:
                return u.get("version")
    except StoreError:
        return None
    return None


def _one(text) -> str:
    return " ".join(str(text or "").split()) or "(none)"


def _workflow_lines(store: Store, name: str, version: int | None) -> tuple[dict, list[str]]:
    versions = store.workflow_versions(name)
    version = max(versions) if version is None else version
    got = store.get_workflow(name, version)  # DamagedVersion: a file is missing or unreadable
    warnings: list[str] = []
    lab = _workflow_labels(store, name, warnings)
    approved = got["approved"]
    stored = approved.get("stored_from") or {}
    lines = [f"### Workflow `{name}-v{version}` (versions {', '.join(map(str, versions))}; latest {max(versions)})",
             f"- description: {_one(lab.get('description'))}",
             f"- saved from: {stored.get('project') or 'unknown'}, session {stored.get('session') or 'unknown'}, "
             f"{stored.get('saved_at') or 'unknown'}", "- steps (the function version each one uses):"]
    for u in got["uses"].get("steps") or []:
        at = f"`{u.get('name')}@v{u.get('version')}`" if u.get("kind") == "function" else f"(a {u.get('kind')!r} step)"
        try:
            store.check_uses([u]) if u.get("kind") == "function" else None
            problem = "" if u.get("kind") in catalog_workflow.KINDS else " — a kind this version of CURATE does not know"
        except LinkProblem as e:
            problem = f" — **broken:** {e}"
        lines.append(f"  - `{u.get('step')}` → {at}{problem}")
    files = sorted(got["files"])
    lines.append(f"- files: {', '.join(files)}")
    return {"kind": "workflow", "name": name, "version": version, "versions": versions, "labels": lab,
            "uses": got["uses"], "stored_from": stored}, lines


FUNCTION_AT = re.compile(r"([a-z0-9_]+)@v([1-9][0-9]*)")


def _targets(store: Store, name: str, kind: str | None) -> list[tuple[str, str, int | None]]:
    """[("function" | "workflow", name, version or None)] that NAME can mean here."""
    name = name.strip().strip("`")
    if m := FUNCTION_AT.fullmatch(name):
        return [("function", m.group(1), int(m.group(2)))] if kind != "workflow" else []
    out = []
    if kind != "workflow" and catalog_store.NAME.fullmatch(name) and store.function_versions(name):
        out.append(("function", name, None))
    if kind != "function":
        try:
            w, v = ids.parse_workflow_id(name)
            if store.workflow_versions(w):
                out.append(("workflow", w, v))
        except (ids.IdError, StoreError):
            pass
        try:
            if store.workflow_versions(name):
                out.append(("workflow", name, None))
        except StoreError:
            pass
    return list(dict.fromkeys(out))


def cmd_show(store: Store, source: str, name: str, kind: str | None) -> dict:
    lines, has = _start(store, source)
    targets = _targets(store, name, kind) if has else []
    if not targets:
        error = f"no {kind or 'function or workflow'} {name!r} in {store.root}"
        return {"ok": False, "error": error, "lines": [*lines, "", error[0].upper() + error[1:] + "."]}
    warnings: list[str] = []
    used = _used_by(store, warnings) if any(t[0] == "function" for t in targets) else {}
    shown, ok = [], True
    if len(targets) > 1:
        lines += ["", f"`{name}` is both a function and a workflow here: both are shown (add --function or --workflow "
                      "for one)."]
    for what, n, v in targets:
        try:
            item, more = (_function_lines(store, n, v, used) if what == "function" else _workflow_lines(store, n, v))
        except StoreError as e:  # damaged, or no such version
            ok = False
            lines += ["", f"### {what.capitalize()} `{n}`" + (f" v{v}" if v else ""), f"- **cannot be shown:** {e}"]
            continue
        shown.append(item)
        lines += ["", *more]
    return {"ok": ok, "shown": shown, "lines": lines}


def cmd_search(store: Store, source: str, query: str, k: int, keywords: bool) -> dict:
    lines, has = _start(store, source)
    mode = "keywords" if keywords else "wide"
    warnings: list[str] = []
    hits = catalog_search.search(store, query, k=k, mode=mode, warnings=warnings) if has else []
    lines += ["", f"Search ({mode}): {_one(query)}"]
    lines += [f"- `{h['name']}@v{h['version']}` · score {h['score']:.2f} · {short(h['description']) or '(no description)'}"
              for h in hits] or ["- nothing found" + ("" if has else " (the catalog is empty)")]
    if warnings:
        lines += [f"- warning: {w}" for w in dict.fromkeys(warnings)]
    return {"ok": True, "mode": mode, "hits": hits, "warnings": warnings, "lines": lines}


# ── changing labels ──────────────────────────────────────────────────────────

LABEL = re.compile(r"(description|keywords)\s*:\s*(.*)", re.I | re.S)


def parse_label(text: str, kind: str) -> dict:
    data: dict = {}
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if not lines:
        raise InputError('the text is empty; write "description: <text>" and/or "keywords: a, b", one per line')
    for line in lines:
        m = LABEL.fullmatch(line)
        if not m:
            raise InputError(f'not a label: {line!r}; write "description: <text>" or "keywords: a, b"')
        what, value = m.group(1).lower(), m.group(2).strip()
        if not value:
            raise InputError(f"{line!r}: nothing after the colon")
        if what in data:
            raise InputError(f"{what} is given twice")
        if what == "keywords":
            if kind == "workflow":
                raise InputError("a workflow has no keywords; its description can be changed")
            words = clean_keywords([w.strip() for w in value.split(",") if w.strip()])
            if not words:
                raise InputError("no keyword is left without stop words and numbers")
            data["keywords"] = words
        else:
            if len(value) > USERS:
                raise InputError(f"the description is {len(value)} characters; at most {USERS}")
            data["description"] = value
    return data


def cmd_label(store: Store, source: str, name: str, kind: str | None, text: str) -> dict:
    lines, has = _start(store, source)
    targets = [t for t in (_targets(store, name, kind) if has else []) if t[2] is None or t[0] == "function"]
    if len(targets) > 1:
        raise InputError(f"`{name}` is both a function and a workflow in this catalog: add --function or --workflow")
    if not targets:
        raise InputError(f"no {kind or 'function or workflow'} {name!r} in {store.root}")
    what, n, version = targets[0]
    if version is not None and what == "function" and version != store.latest_version(n):
        raise InputError(f"labels belong to the function, not to one version: give `{n}`")
    data = parse_label(text, what)
    if what == "function":
        before = store.function_labels(n)
        changed = store.relabel(n, store.latest_version(n), data.get("keywords"), data.get("description"))
        after = store.function_labels(n)
    else:
        before = store.workflow_labels(n)
        changed = store.relabel_workflow(n, data["description"])
        after = store.workflow_labels(n)
    lines += ["", f"{what.capitalize()} `{n}`: " + ("labels changed" if changed else "no change (it already says this)")]
    for k in ("description", "keywords"):
        if k in data and before.get(k) != after.get(k):
            show = (lambda x: _one(x)) if k == "description" else (lambda x: ", ".join(x or []) or "none")
            lines.append(f"- {k}: {show(before.get(k))} → {show(after.get(k))}")
    lines.append("Kept by later saves; no new version.")
    return {"ok": True, "kind": what, "name": n, "changed": changed, "labels": after, "lines": lines}


# ── doctor ───────────────────────────────────────────────────────────────────

def lock_held(root: Path) -> bool:
    """Is a writer holding the catalog's lock? A shared, non-blocking test on the lock file, opened for
    reading only (never created), released at once: a save that starts meanwhile waits a moment, as
    for any writer, and goes on."""
    try:
        fd = os.open(root / LOCK, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # also releases a lock it got
    return False


def _age(when: str | None, now: float) -> str:
    try:
        t = datetime.fromisoformat(str(when)).timestamp()
    except ValueError:
        return "at an unknown time"
    return _ago(now - t)


def _ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(int(seconds // 60), 0)} min ago"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


def _session_gone(r: dict) -> str | None:
    project, session = r.get("project"), r.get("session")
    if not project:
        return None
    if not Path(project).is_dir():
        return "that project folder is no longer there"
    if session and not (Path(project) / ".curate" / "sessions" / session).is_dir():
        return "that session folder is no longer there"
    return None


def doctor(store: Store, source: str) -> list[dict]:
    """[{"check", "status" ok | warn | fail, "text"}]. Reads only. A damaged version or a broken link is
    a warning: it stops nothing (reuse and rebuild leave it out), so it must not read as "not ready"."""
    out, root, now = [], store.root, time.time()

    def add(check, status, text):
        out.append({"check": check, "status": status, "text": text})
    if not root.exists():
        add("folder", "ok", f"{root} (from {source}) does not exist yet; the first save creates it")
        return out
    if not root.is_dir():
        add("folder", "fail", f"{root} (from {source}) is not a folder")
        return out
    marker = root / MARKER
    try:
        store.check_format()
    except CatalogUnavailable as e:
        add("format", "fail", f"{e}. Update curate-skills; until then nothing in it is read or saved")
        return out
    except StoreError as e:
        add("format", "fail", f"{marker} cannot be read ({e})")
        return out
    writable = os.access(root, os.W_OK | os.X_OK)
    has = _has_new(store)
    add("folder", "ok" if writable else "fail",
        f"{root} (from {source})" + (f", format {FORMAT}" if marker.exists() else ", no catalog of the new layout yet")
        + (", writable" if writable else ": **not writable**: Gate 4 cannot approve a new version (it reserves the "
           "number in the catalog) and Gate 5 cannot save"))
    if has and not marker.exists():
        add("format", "warn", f"{root} has folders of the new layout but no {MARKER}; the next save adds it")
    if note := old_layout_note(root, has):
        add("older layout", "ok", note)
    held = lock_held(root)
    if held:
        add("lock", "ok", "a save is in progress (the catalog's lock is held)")
    tmp = root / TMP
    left = sorted(tmp.iterdir()) if tmp.is_dir() else []
    if left:
        newest = max(p.lstat().st_mtime for p in left)
        if held:
            add(".tmp", "ok", f"{TMP}/ has {len(left)} item(s) of the save in progress")
        else:
            add(".tmp", "warn", f"{TMP}/ has {len(left)} leftover(s), the newest from {_ago(now - newest)}, and no save "
                                "is running: a save was stopped. They are not part of the catalog; the next save "
                                "removes them")
    used_names = set()
    for name in store.function_names():
        try:
            versions = store.function_versions(name)
        except StoreError as e:
            add("functions", "warn", str(e))
            continue
        for v in versions:
            try:
                store.get_function(name, v)
            except DamagedVersion as e:
                add("damaged", "warn", f"{e}. Reuse and rebuild leave it out")
        try:
            lab = store.function_labels(name)
            path = store.function_dir(name) / "function.json"
            if path.exists() and json.loads(path.read_text()).get("latest") != lab["latest"]:
                add("labels", "ok", f"function.json of {name} says latest {json.loads(path.read_text()).get('latest')}; "
                                    f"the folders say {lab['latest']} (put right by the next save)")
        except (StoreError, ValueError) as e:
            add("labels", "warn", f"{name}: {e}")
    for w in store.workflow_names():
        used_names.add(w)
        for v in store.workflow_versions(w):
            where = f"workflows/{w}/v{v}"
            try:
                got = store.get_workflow(w, v)
            except DamagedVersion as e:
                add("damaged", "warn", f"{e}. It cannot be rebuilt")
                continue
            if got["uses"].get("format") != catalog_workflow.USES_FORMAT:
                add("links", "warn", f"{where}: uses.json is format {got['uses'].get('format')!r}; this version of "
                                     f"CURATE reads format {catalog_workflow.USES_FORMAT}")
                continue
            for u in got["uses"].get("steps") or []:
                if u.get("kind") not in catalog_workflow.KINDS:
                    add("links", "warn", f"{where}: step {u.get('step')} is of a kind this version of CURATE does not "
                                         f"know ({u.get('kind')!r})")
                    continue
                try:
                    store.check_uses([u])
                except LinkProblem as e:
                    add("links", "warn", f"{where}: {e}. It cannot be rebuilt")
    for w in sorted(set(store._reservation_names()) | used_names):
        published = set(store.workflow_versions(w))
        for n, r in sorted(store.workflow_reservations(w).items()):
            if "unreadable" in r:
                add("reservations", "warn", f"workflows/{w}/{RESERVED}/v{n} cannot be read ({r['unreadable']}); it "
                                            "still holds the number")
                continue
            if n in published:
                add("reservations", "ok", f"{w} v{n} is published; its reservation was left by a save that stopped "
                                          "(the next save of that workflow removes it)")
                continue
            fact = _session_gone(r)
            add("reservations", "warn",
                f"{w} v{n} is reserved for {r.get('project') or 'an unknown project'}, session "
                f"{r.get('session') or 'unknown'}, {_age(r.get('reserved_at'), now)}; nothing is published under it."
                + (f" ({fact}.)" if fact else "") + " It may still be used: doctor does not decide. A number is not "
                "reused; gaps are fine")
    if not any(x["status"] != "ok" for x in out):
        add("summary", "ok", f"{len(store.function_names())} functions and {len(store.workflow_names())} workflows; "
                             "nothing damaged or broken")
    return out


def cmd_doctor(store: Store, source: str) -> dict:
    checks = doctor(store, source)
    mark = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    lines = [f"{mark[c['status']]}  catalog {c['check']}: {c['text']}" for c in checks]
    return {"ok": not any(c["status"] == "fail" for c in checks), "checks": checks, "lines": lines}


# ── export and import ────────────────────────────────────────────────────────

def cmd_export(store: Store, source: str, args) -> dict:
    _check(store)
    lines = _header(store, source)
    if store.root.exists() and (note := old_layout_note(store.root, _has_new(store))):
        lines.append(note)
    got = catalog_transfer.export(store, Path(args.out), args.functions, args.workflows, args.allow_home_path)
    lines += ["", f"Exported to `{got['out']}`: {len(got['functions'])} function versions, {len(got['workflows'])} "
                  "workflow versions."]
    lines += [f"- function `{f}`" for f in got["functions"]] + [f"- workflow `{w}`" for w in got["workflows"]]
    lines += [f"- warning: {w}" for w in got["warnings"]]
    return {"ok": True, **got, "lines": lines}


def cmd_import(store: Store, source: str, args) -> dict:
    _check(store)
    lines = _header(store, source)
    export_ = catalog_transfer.read_export(args.export)
    choices = catalog_transfer.parse_choices(Path(args.choices).read_text(encoding="utf-8")) if args.choices else {}
    if not args.confirm:
        p = catalog_transfer.plan(store, export_, choices)
        return {"ok": True, "plan": p["id"], "questions": p["questions"], "writes": p["writes"],
                "lines": lines + [""] + p["lines"]}
    try:
        got = catalog_transfer.run_import(store, export_, choices, args.confirm)
    except catalog_transfer.PlanChanged as e:
        return {"ok": False, "error": str(e), "lines": lines + [""] + str(e).splitlines()}
    done = got["written"]
    lines += ["", f"Imported (plan {got['plan']['id']}): " + (", ".join(done) if done else
                                                              "nothing to write: everything was already here")]
    return {"ok": True, "plan": got["plan"]["id"], "written": done, "record": got["record"], "lines": lines}


def cmd_rebuild(store: Store, source: str, args) -> dict:
    _check(store)
    lines = _header(store, source)
    project = Path(args.project_dir or ".").resolve()
    try:
        if not args.confirm:
            p = catalog_rebuild.plan(store, args.workflow_id, project, args.test_data)
            return {"ok": True, "plan": p["id"], "to_test": p["to_test"], "running": p["running"],
                    "in_project": p["in_project"], "lines": lines + [""] + p["lines"]}
        got = catalog_rebuild.run(store, args.workflow_id, project, args.confirm, args.test_data,
                                  args.continue_untested)
    except catalog_rebuild.PlanChanged as e:
        return {"ok": False, "error": str(e), "lines": lines + [""] + str(e).splitlines()}
    res = {"ok": not got.get("stopped"), "stopped": got.get("stopped"), "written": got["written"],
           "failed": got["failed"], "untested": got["untested"], "missing": got.get("missing") or [],
           "results": {s: r["result"] for s, r in got["tested"].items()},
           "lines": lines + [""] + catalog_rebuild.result_lines(got)}
    if got.get("stopped") == "not tested here":
        res["options"] = ["Give test data (--test-data <folder>)", "Continue anyway", "Stop"]
    return res


# ── the command line ─────────────────────────────────────────────────────────

def _text(args) -> str:
    """The user's text: from --file, else stdin, as UTF-8; never a shell argument (label)."""
    if getattr(args, "file", None):
        return Path(args.file).read_text(encoding="utf-8")
    return sys.stdin.buffer.read().decode("utf-8")


def main(argv=None) -> int:
    import runstate
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--catalog-dir")
    common.add_argument("--config-catalog-dir", help="plugin setting value; empty = unset")
    runstate.add_session_flag(common)
    p = argparse.ArgumentParser(prog="catalog_cmd.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("where", parents=[common])
    sub.add_parser("init", parents=[common])
    sp = sub.add_parser("list", parents=[common])
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--functions", action="store_true")
    g.add_argument("--workflows", action="store_true")
    for name in ("show", "label"):
        sp = sub.add_parser(name, parents=[common])
        sp.add_argument("name")
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--function", action="store_true")
        g.add_argument("--workflow", action="store_true")
        if name == "label":
            sp.add_argument("--file", help="the user's text (default: stdin)")
    sp = sub.add_parser("search", parents=[common])
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--query")
    g.add_argument("--file", help="the query (default: stdin)")
    sp.add_argument("--k", type=int, default=5)
    sp.add_argument("--keywords", action="store_true", help="search the keywords only (default: wide)")
    sub.add_parser("doctor", parents=[common])
    sp = sub.add_parser("export", parents=[common])
    sp.add_argument("out")
    sp.add_argument("--functions", nargs="+")
    sp.add_argument("--workflows", nargs="+")
    sp.add_argument("--allow-home-path", action="store_true")
    sp = sub.add_parser("import", parents=[common])
    sp.add_argument("export")
    sp.add_argument("--choices", help="the user's choices, one per line: '<function>: next' or '<function>: name <new>'")
    sp.add_argument("--confirm", metavar="ID", help="write the plan with this ID")
    sp = sub.add_parser("rebuild", parents=[common])
    sp.add_argument("workflow_id")
    sp.add_argument("--project-dir", help="the project to put the version into (default: here)")
    sp.add_argument("--test-data", help="a folder of input files for the steps' stub tests (only read)")
    sp.add_argument("--confirm", metavar="ID", help="run the tests and rebuild, for the plan with this ID")
    sp.add_argument("--continue-untested", action="store_true",
                    help="put the version into the project although an imported step was not tested here (recorded)")
    args = p.parse_args(argv)
    if runstate.resolve_args(args, "session"):
        return 2
    try:
        root, source = resolve_catalog_dir(args.catalog_dir, args.session, args.config_catalog_dir)
        store = Store(root)
        kind = "function" if getattr(args, "function", False) else "workflow" if getattr(args, "workflow", False) else None
        if args.cmd == "where":
            lines, has = _start(store, source)
            result = {"ok": True, "exists": root.is_dir(), "functions": len(store.function_names()) if has else 0,
                      "workflows": len(store.workflow_names()) if has else 0, "older_layout": old_entries(root),
                      "lines": lines + ([f"{len(store.function_names())} functions, {len(store.workflow_names())} "
                                         "workflows"] if has else [])}
        elif args.cmd == "init":
            _check(store)
            store.init()
            result = {"ok": True, "lines": _start(store, source)[0] + ["Ready (functions/ and workflows/ are there)."]}
        elif args.cmd == "list":
            result = cmd_list(store, source, "functions" if args.functions else "workflows" if args.workflows else "all")
        elif args.cmd == "show":
            result = cmd_show(store, source, args.name, kind)
        elif args.cmd == "search":
            result = cmd_search(store, source, args.query if args.query is not None else _text(args), args.k,
                                args.keywords)
        elif args.cmd == "label":
            result = cmd_label(store, source, args.name, kind, _text(args))
        elif args.cmd == "export":
            result = cmd_export(store, source, args)
        elif args.cmd == "import":
            result = cmd_import(store, source, args)
        elif args.cmd == "rebuild":
            result = cmd_rebuild(store, source, args)
        else:
            result = cmd_doctor(store, source)
        result.update(catalog_dir=str(root), catalog_dir_source=source)
    except (catalog_transfer.TransferError, catalog_rebuild.RebuildRefused) as e:
        print(json.dumps({"ok": False, "error": str(e), "lines": str(e).splitlines()}, ensure_ascii=False))
        return 2
    except (InputError, StoreError, OSError, ValueError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
