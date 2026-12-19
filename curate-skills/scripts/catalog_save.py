# /// script
# requires-python = "==3.13.*"
# dependencies = ["pydantic==2.11.7", "rank-bm25==0.2.2", "cwl-utils==0.47", "pyyaml==6.0.2", "pegasus-wms.api==5.1.3"]
# ///
"""Gate 5: save a session's functions, and its workflow, to the new catalog (catalog_store.py; step 13).

The layout reuse reads (catalog_reuse.py). `catalog.py save-functions` and `save-workflow` still write the
older layout beside it, for the older catalog commands, until that layout is removed.

Usage (prints JSON {"ok": ...}; exit 0 ok, 1 needs attention, 2 bad input):
  catalog_save.py plan --session S             what a save would do; writes nothing
  catalog_save.py set  --session S --json F    keep keywords and the user's answers in the session, and plan again
  catalog_save.py save --session S --plan ID [--workflow]
                                               save, if the plan is still the one that was shown; with
                                               --workflow also the version Gate 4 published (after its functions)

F: {"keywords": {step: [word, ...]},           proposed for the steps in the plan's "needs_keywords" (4-10 words)
    "user_keywords": {step: [word, ...]},      what the user changed them to: always used
    "answers": {step: "new_version" | "skip" | {"name": other name}}}   to the plan's "questions"

What happens to each step of the workflow:
  skipped      no code, not verified, not a plain function, or the user said so
  linked       it came from the catalog (state "catalog_sources") and its code and interface still have
               that version's hashes: nothing is written, not even its labels
  reuse        a version with this code and interface is there: no new version
  new version  it is the same function: from the catalog function with this name (reused and changed, or
               adapted: its catalog_id is name@v<N>), or from a workflow of the same name, or the same code
               with another interface
  question     another function has this name, or the name is not lower case
The answer to a question may be another name, in the catalog only: the step keeps its own.

Nothing is saved while a question is open. Each function is saved completely or not at all; they are
not one unit, so after an error the same save can be run again (what was saved is then reused). A new
version that came from a catalog version (adapted, or reused and changed) records it as derived_from.

The workflow (catalog_workflow.py) is saved only after all its functions are: if one step is not saved
(not verified, skipped, refused, or its save failed) nothing of the workflow is written, and the functions
that were saved stay. Its uses.json names the function version each step was saved as, with both hashes,
which must still be that version's. The version number is the one Gate 4 published: if the catalog has it
already, with the same files and code, nothing is written; with other content the save is refused.

In the session's state.json:
  catalog_answers    {step: {"code", "keywords", "by", "name", "new_version", "skip"}}, for that code only
  catalog_functions  {step: {"name", "version", "code_hash", "spec_hash"}}: what each step is in the catalog
  catalog_workflow   {"workflow_id", "name", "version"}: the workflow version saved (or found there)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import catalog
import catalog_reuse
import catalog_search
import catalog_workflow
import function_hash
import ids
import runstate
from catalog_store import CatalogUnavailable, DamagedVersion, Store, StoreError, check_name, stored_function, where_from
from catalog_workflow import NotStorable
from curate_models import FunctionSpec, WorkflowSpec
from plain_contract import is_plain

InputError = catalog.InputError
KEYWORDS = (4, 10)  # how many to propose


# ── keywords ─────────────────────────────────────────────────────────────────

def clean_keywords(words) -> list[str]:
    """Split and spelled as the search does it, without stop words, plain numbers and repeats."""
    if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
        raise InputError("keywords must be a list of words")
    return list(dict.fromkeys(w for text in words for w in catalog_search.words(text) if not w.isdecimal()))


def fallback_keywords(function: FunctionSpec) -> list[str]:
    return clean_keywords([function.name, *function_hash.interface(function)["packages"]])


# ── the plan ─────────────────────────────────────────────────────────────────

def _workflow_name(workflow_id: str | None) -> str | None:
    try:
        return ids.parse_workflow_id(workflow_id or "")[0]
    except ids.IdError:
        return None


def _answers(state: dict, node: FunctionSpec) -> dict:
    """The session's answers about a step, if they were about the code it has now."""
    a = (state.get("catalog_answers") or {}).get(node.name) or {}
    return a if a.get("code") == function_hash.code_hash(node.code or "") else {}


def _why_same(store: Store, f: FunctionSpec, workflow_id: str | None) -> tuple[str | None, dict | None]:
    """(why `f` is the function the catalog has under its name, or None; the latest version that can be read)."""
    versions = []
    for v in store.function_versions(f.name):
        try:
            versions.append(store.get_function(f.name, v))
        except DamagedVersion:
            continue
    last, mine = versions[-1] if versions else None, _workflow_name(workflow_id)
    origin = catalog_reuse.parse(f.catalog_id)  # name@v<N>; an id of the older layout does not count
    if origin and origin[1] and origin[0] == f.name:
        if f.source == "adapt":
            return f"adapted from {f.catalog_id}", last
        changed = _changes(store, origin, f)  # reused as is, then changed in this workflow
        return f"from {f.catalog_id}" + (f", changed here: {changed}" if changed else ""), last
    if mine and any(_workflow_name(v["meta"].get("workflow")) == mine for v in versions):
        return f"from the same workflow, {mine}", last
    if any(v["code"] == f.code for v in versions):
        return "the same code with another interface", last
    return None, last


def _changes(store: Store, origin: tuple[str, int], f: FunctionSpec) -> str | None:
    """What differs from the version `f` came from, in words; None if that version cannot be read."""
    try:
        got = store.get_function(*origin)
    except StoreError:
        return None
    before = function_hash.interface({**stored_function(got["name"], got["spec"], got["meta"]), "code": got["code"]})
    after = function_hash.interface(f)
    out = ["code"] if got["code"] != (f.code or "") else []
    for key in ("packages", "secrets"):
        added = [x for x in after[key] if x not in before[key]]
        gone = [x for x in before[key] if x not in after[key]]
        if added or gone:
            out.append(f"{key} " + " ".join([f"+ {x}" for x in added] + [f"− {x}" for x in gone]))
    if after["ranked"] != before["ranked"]:
        out.append("now ranked" if after["ranked"] else "no longer ranked")
    for key in ("inputs", "outputs"):
        if after[key] != before[key]:
            out.append(key)
    return ", ".join(out) or None


def _linked(store: Store, node: FunctionSpec, state: dict) -> dict | None:
    """The catalog version this step came from, if its code and interface still have that version's hashes
    (in the hash formats it was saved with); None if not. DamagedVersion if that version was edited since."""
    src = (state.get("catalog_sources") or {}).get(node.name)
    if not isinstance(src, dict) or not {"name", "version", "code_hash", "spec_hash"} <= set(src):
        return None
    try:
        same = (function_hash.code_hash(node.code or "", function_hash.format_of(src["code_hash"])) == src["code_hash"]
                and function_hash.spec_hash(node, function_hash.format_of(src["spec_hash"])) == src["spec_hash"])
    except (TypeError, ValueError):
        return None
    if not same:
        return None
    try:
        store.get_function(src["name"], src["version"])
    except DamagedVersion:
        raise
    except StoreError:  # deleted since: saved again by the usual rules
        return None
    return src


def _one_line(text) -> str:
    return " ".join(str(text or "").split())


def _label_lines(before: dict | None, after: dict, item: dict, description: str) -> list[str]:
    """Every change to the labels, in full, and a description that was kept."""
    keywords = ", ".join(after.get("keywords") or []) or "none"
    made = " (made from its name and packages: none were proposed)" if item["keywords_from"] == "fallback" else ""
    if before is None:
        return [f"keywords: {keywords}{made}"]
    out = []
    if after.get("description") != before.get("description"):
        out.append(f'description: "{_one_line(before.get("description"))}" → "{_one_line(after.get("description"))}"')
    if after.get("keywords") != before.get("keywords"):
        out.append(f"keywords: {', '.join(map(str, before.get('keywords') or [])) or 'none'} → {keywords}{made}")
    if item["status"] == "reuse" and after.get("latest") != before.get("latest"):
        out.append(f"latest version in function.json: {before.get('latest')} → {after['latest']} (put right)")
    item["changes_labels"] = bool(out)
    if description and description != after.get("description"):
        out.append("its description in the catalog is kept" + (" (edited by hand)" if item["version"] == after["latest"] else ""))
    return out


def _ask(item: dict, question: str, options: list[tuple[str, object]]) -> None:
    item.update(status="ask", question=question,
                options=[{"label": label, "answer": answer} for label, answer in options])


def _plan_step(store: Store, node: FunctionSpec, state: dict, taken: dict[str, str]) -> dict:
    item = {"step": node.name, "name": node.name, "status": "skip", "version": None, "reason": None, "lines": [],
            "keywords": None, "keywords_from": None, "changes_labels": False, "needs_keywords": False, "seen": None}
    status = ((state.get("mga") or {}).get(node.name) or {}).get("status")
    answers = _answers(state, node)
    for skip, reason in (
            (not (node.code or "").strip(), "no code"),
            (status not in catalog.VERIFIED_STATUSES, f"not verified (stub test: {status or 'not run'})"),
            (not is_plain(node.code), "not a plain function (older FaaSr style)"),
            (answers.get("skip"), "you chose not to save it")):
        if skip:
            return {**item, "reason": reason}
    try:
        src = _linked(store, node, state)
    except DamagedVersion as e:
        return {**item, "status": "refused", "reason": f"the version it came from cannot be used: {e}"}
    if src:
        # Linked: the version it came from, unchanged. Its labels are not touched, unlike a step saved or
        # found again below (commit 4), whose description replaces the catalog's: the description a reused
        # or adapted step has in the session may be an adaptation note, and a note is not a catalog
        # description. Which description a save may write is settled at Gate 5 (step 13, commit 8).
        return {**item, "status": "linked", "name": src["name"], "version": src["version"],
                "reason": "unchanged from the catalog"}

    name = item["name"] = answers.get("name") or node.name
    another = ("Save under another name", {"name": "<the name the user gives>"})
    dont = ("Don't save it", "skip")
    try:
        check_name(name)
    except StoreError:
        low = name.lower()
        _ask(item, f"The catalog takes only lower-case names (letters, digits, _), and this step is `{name}`. "
                   "What should happen?", [(f"Save as `{low}`", {"name": low})] * (low.isascii()) + [another, dont])
        return item
    if name in taken:
        _ask(item, f"The step `{taken[name]}` is already being saved as `{name}`. What should happen to `{node.name}`?",
             [another, dont])
        return item
    taken[name] = node.name

    f = node.model_copy(update={"name": name})
    entry_words, by = answers.get("keywords"), answers.get("by")
    try:
        item["seen"] = store.seen(name)
        have = store.function_versions(name)
        same = store.find_version(name, f)
        if same:
            store.get_function(name, same)  # refused if damaged
        labels = store.function_labels(name) if have else None
        has_words = bool(labels and labels.get("keywords"))
        item["needs_keywords"] = not has_words and not entry_words
        if have and not same:
            why, last = _why_same(store, f, state.get("workflow_id"))
            if why is None and not answers.get("new_version"):
                there = (f"v{last['version']}, from {last['meta'].get('workflow') or 'an unknown workflow'}: "
                         f"\"{_one_line(last['spec'].get('description'))}\"" if last else "its versions cannot be read")
                _ask(item, f"`{name}` is already in the catalog ({there}). This one is from "
                           f"{state.get('workflow_id') or 'this session'}: \"{_one_line(f.description)}\". What should happen?",
                     [(f"Save as `{name}@v{max(have) + 1}`", "new_version"), another, dont])
                return item
            item["reason"] = why or "as you chose"
        item["status"] = "reuse" if same else "save"
        item["version"] = same or max(have, default=0) + 1
        if entry_words and (by == "user" or not has_words):
            item.update(keywords=entry_words, keywords_from=by)
        elif not have:
            item.update(keywords=fallback_keywords(f), keywords_from="fallback")
        before, after = store.next_labels(name, item["version"], f.description, item["keywords"], relabel=True)
        item["lines"] = _label_lines(before, after, item, f.description)
    except CatalogUnavailable:
        raise
    except (StoreError, ValueError) as e:
        item.update(status="refused", reason=str(e), needs_keywords=False)
    return item


def _nodes(state: dict) -> list[FunctionSpec]:
    if not state.get("spec"):
        raise InputError("this session has no workflow spec yet")
    return WorkflowSpec.model_validate(state["spec"]).nodes


def _store(state: dict) -> Store:
    if not state.get("catalog_dir"):
        raise InputError("this session has no catalog folder in its state")
    return Store(Path(state["catalog_dir"]).expanduser())


def _blocked(item: dict) -> str:
    if item["status"] == "ask":
        return "waits for your answer"
    if item["status"] == "refused":
        return f"cannot be saved ({item['reason']})"
    return item["reason"]


def _plan_workflow(store: Store, state: dict, steps: list[dict]) -> dict:
    """The workflow part of the plan: "none" (no published version), "refused", "save" or "same"."""
    wid = state.get("workflow_id")
    item = {"workflow_id": wid, "status": "none", "reason": None, "name": None, "version": None, "seen": None, "from": None}
    if not wid:
        return {**item, "reason": "no published version to store (Gate 4 approval publishes it)"}
    try:
        pub = catalog_workflow.published(state)
    except (NotStorable, ids.IdError) as e:
        return {**item, "status": "refused", "reason": str(e)}
    item.update(name=pub["name"], version=pub["version"])
    blocked = [f"step `{i['step']}` {_blocked(i)}" if i["status"] == "ask" else f"step `{i['step']}`: {_blocked(i)}"
               for i in steps if i["status"] not in ("save", "reuse", "linked")]
    if blocked:
        return {**item, "status": "refused", "reason": "; ".join(blocked) + ". A workflow is saved only with all its "
                "functions; the verified functions can still be saved"}
    nodes = {n.name: n for n in _nodes(state)}
    hashes = {step: function_hash.code_hash(code) for step, code in pub["code"].items()}
    if differ := [step for step, h in hashes.items() if step not in nodes or function_hash.code_hash(nodes[step].code or "") != h]:
        return {**item, "status": "refused", "reason": f"step(s) {', '.join(differ)} differ from the published version"}
    return {**item, **catalog_workflow.plan(store, state, pub, hashes, project=_project_of(state))}


def _project_of(state: dict):
    """The session's project, as Gate 4 named it in its reservation."""
    if state.get("project_dir"):
        return Path(state["project_dir"])
    return ids.project_of_path(state["run_dir"]) if state.get("run_dir") else None


def make_plan(state: dict) -> dict:
    """What a save would do now, from the session's state and its catalog. Writes nothing."""
    store, taken = _store(state), {}
    store.check_format()
    steps = [_plan_step(store, n, state, taken) for n in _nodes(state)]
    workflow = _plan_workflow(store, state, steps)
    text = json.dumps([str(store.root), state.get("workflow_id"), steps, workflow], sort_keys=True)
    plan = {"plan": hashlib.sha256(text.encode()).hexdigest()[:8], "catalog_dir": str(store.root), "steps": steps,
            "workflow": workflow,
            "needs_keywords": [i["step"] for i in steps if i["needs_keywords"]],
            "questions": [{k: i[k] for k in ("step", "question", "options")} for i in steps if i["status"] == "ask"]}
    return {**plan, "lines": plan_lines(plan), "workflow_line": workflow_line(workflow)}


def workflow_line(w: dict) -> str:
    if w["status"] == "none":
        return f"- {w['reason']}"
    at = f"`{w['workflow_id']}`"
    if w["status"] == "refused":
        return f"- {at} — **cannot be saved:** {w['reason']}"
    if w["status"] == "same":
        return f"- {at} — already in the catalog {w['from']}: nothing to write"
    return f"- {at} — new version {w['version']} of `{w['name']}`, using the function versions above (uses.json)"


def plan_lines(plan: dict) -> list[str]:
    """The plan for the user: each step, with every label change under it."""
    out = []
    for i in plan["steps"]:
        step, at = f"- `{i['step']}`", f"`{i['name']}@v{i['version']}`"
        if i["name"] != i["step"]:
            at += f" (the step stays `{i['step']}`)"
        if i["status"] == "skip":
            out.append(f"{step} — skipped: {i['reason']}")
        elif i["status"] == "refused":
            out.append(f"{step} — **cannot be saved:** {i['reason']}")
        elif i["status"] == "ask":
            out.append(f"{step} — **needs your answer:** {i['question']}")
        elif i["status"] == "linked":
            out.append(f"{step} — {at}, reused unchanged: nothing to write")
        elif i["status"] == "reuse":
            out.append(f"{step} — already there as {at}: " + ("no new version, labels change" if i["changes_labels"] else "no change"))
        elif i["version"] == 1:
            out.append(f"{step} — new function {at}")
        else:
            out.append(f"{step} — new version {at} ({i['reason']})")
        out += [f"  - {line}" for line in i["lines"]]
    return out


def preview_lines(state: dict) -> list[str]:
    """For Gate 5's preview (spec.save_preview)."""
    plan = make_plan(state)
    return ["Functions in the catalog (the layout reuse reads; the older layout is still written beside it):",
            *plan["lines"], "", "Workflow in the catalog (Save workflow and Save both save its functions first):",
            plan["workflow_line"], "", f"Plan `{plan['plan']}`: if the catalog or your answers change after this, "
            "the save stops and shows a new plan."]


# ── commands ─────────────────────────────────────────────────────────────────

def set_answers(session: Path, data) -> dict:
    if not isinstance(data, dict) or (unknown := set(data) - {"keywords", "user_keywords", "answers"}):
        raise InputError("the file must be an object with keywords, user_keywords and answers"
                         + (f", not {', '.join(sorted(unknown))}" if isinstance(data, dict) else ""))
    if not all(isinstance(v, dict) for v in data.values()):
        raise InputError("keywords, user_keywords and answers must each be an object {step: ...}")
    kept: list[str] = []

    def change(state: dict) -> None:
        _refuse_execution(state)
        nodes = {n.name: n for n in _nodes(state)}
        if unknown := sorted({step for part in data.values() for step in part} - set(nodes)):
            raise InputError(f"no such step: {', '.join(unknown)} (steps: {', '.join(nodes)})")
        answers = {k: v for k, v in (state.get("catalog_answers") or {}).items() if k in nodes}

        def entry(step: str) -> dict:
            answers[step] = _answers({"catalog_answers": answers}, nodes[step]) or \
                {"code": function_hash.code_hash(nodes[step].code or "")}
            return answers[step]
        for step, given in (data.get("keywords") or {}).items():
            words, e = clean_keywords(given), entry(step)
            if not KEYWORDS[0] <= len(words) <= KEYWORDS[1]:
                raise InputError(f"{step}: propose {KEYWORDS[0]} to {KEYWORDS[1]} keywords; without stop words, "
                                 f"numbers and repeats these are {len(words)}: {', '.join(words)}")
            if e.get("by") == "user":
                kept.append(step)
            else:
                e.update(keywords=words, by="proposed")
        for step, given in (data.get("user_keywords") or {}).items():
            if not (words := clean_keywords(given)):
                raise InputError(f"{step}: no keyword is left without stop words and numbers")
            entry(step).update(keywords=words, by="user")
        for step, given in (data.get("answers") or {}).items():
            e = entry(step)
            if given == "skip":
                e.update(skip=True)
            elif given == "new_version":
                e.update(skip=False, new_version=True)
            elif isinstance(given, dict) and set(given) == {"name"}:
                e.update(skip=False, new_version=False, name=check_name(given["name"]))
            else:
                raise InputError(f'{step}: an answer is "new_version", "skip" or {{"name": "..."}}, not {given!r}')
        state["catalog_answers"] = answers
    state = runstate.update(session, change)
    return {"ok": True, **({"kept_the_users_keywords": kept} if kept else {}), **make_plan(state)}


def _refuse_execution(state: dict) -> None:
    if runstate.is_execution(state):
        raise InputError("this is a run (an execution) of a published version: its functions are saved by the "
                         "session that approved it")


def save(session: Path, plan_id: str, workflow: bool = False) -> dict:
    state = runstate.load(session)
    _refuse_execution(state)
    if problem := catalog.deployed_run_problem(state):
        raise InputError(problem)
    plan = make_plan(state)
    if plan["questions"]:
        return {"ok": False, "error": "nothing was saved: a question is open", **plan}
    if plan["plan"] != plan_id:
        return {"ok": False, "error": "nothing was saved: the catalog, the session or the answers changed after the plan "
                                      f"{plan_id} was shown; show the new one first", **plan}
    nodes, store = {n.name: n for n in _nodes(state)}, _store(state)
    todo = [i for i in plan["steps"] if i["status"] in ("save", "reuse", "linked")]
    failed = [{"step": i["step"], "reason": i["reason"]} for i in plan["steps"] if i["status"] == "refused"]
    saved, stopped = [], None

    def record(item: dict | None) -> None:
        def change(s: dict) -> None:
            now = {n: function_hash.code_hash(f.code or "") for n, f in nodes.items()}
            known = {k: v for k, v in (s.get("catalog_functions") or {}).items() if v.get("code_hash") == now.get(k)}
            if item:
                f = nodes[item["step"]]
                known[item["step"]] = {"name": item["name"], "version": item["version"],
                                       "code_hash": now[item["step"]], "spec_hash": function_hash.spec_hash(f)}
            s["catalog_functions"] = known
        runstate.update(session, change)
    try:
        record(None)  # forget what is no longer so
        while todo:
            i = todo[0]
            try:
                created = False
                if i["status"] == "save" or i["changes_labels"]:
                    f = nodes[i["step"]].model_copy(update={"name": i["name"]})
                    origin = catalog_reuse.parse(f.catalog_id)  # name@v<N>: the catalog version it came from
                    created = store.save_function(f, workflow=state.get("workflow_id") or "", keywords=i["keywords"],
                                                  relabel=True, expect=i["seen"],
                                                  derived_from=catalog_reuse.label(*origin) if origin and origin[1]
                                                  else None)["created"]
                saved.append({"step": i["step"], "name": i["name"], "version": i["version"], "created": created,
                              "labels_changed": i["changes_labels"], **({"linked": True} if i["status"] == "linked" else {})})
                record(i)
            except CatalogUnavailable:
                raise
            except (StoreError, ValueError) as e:
                failed.append({"step": i["step"], "reason": str(e)})
            todo.pop(0)
    except (CatalogUnavailable, OSError) as e:
        stopped = str(e)
        if todo and any(x["step"] == todo[0]["step"] for x in saved):
            todo.pop(0)  # saved, but the session could not be written
    wf = _save_workflow(session, store, plan, failed or stopped or todo) if workflow else None
    return {"ok": not (failed or stopped) and (wf is None or wf["ok"]), "catalog_dir": str(store.root), "saved": saved,
            "failed": failed, "not_tried": [i["step"] for i in todo], **({"workflow": wf} if wf else {}),
            "skipped": [{"step": i["step"], "reason": i["reason"]} for i in plan["steps"] if i["status"] == "skip"],
            **({"error": f"stopped: {stopped}"} if stopped else {})}


def _save_workflow(session: Path, store: Store, plan: dict, functions_failed) -> dict:
    """After the functions: the workflow, all at once or nothing of it."""
    w = plan["workflow"]
    out = {"ok": False, "workflow_id": w["workflow_id"], "saved": False, "already_there": False}
    nothing = "Nothing of the workflow was written; the functions above that were saved stay saved."
    if w["status"] in ("none", "refused"):
        return {**out, "reason": f"{w['reason']}. {nothing}"}
    if functions_failed:
        return {**out, "reason": f"not all its functions were saved (see failed and not_tried). {nothing}"}
    try:
        state = runstate.load(session)
        pub = catalog_workflow.published(state)
        files = catalog_workflow.files_to_store(pub, catalog_workflow.uses(pub, state.get("catalog_functions") or {}),
                                                _project_of(state) or ids.project_of_path(session), state.get("run_id"))
        got = store.save_workflow(pub["name"], pub["version"], files, expect=w["seen"])
    except (NotStorable, StoreError, OSError) as e:
        return {**out, "reason": f"{e}. {nothing}"}
    out.update(ok=True, name=got["name"], version=got["version"], saved=got["created"], already_there=not got["created"])
    if not got["created"]:
        out["from"] = where_from({"stored_from": got.get("stored_from") or {}})
    try:
        runstate.update(session, lambda s: s.update(catalog_workflow={"workflow_id": pub["workflow_id"], "name": got["name"],
                                                                      "version": got["version"]}))
    except OSError as e:
        out.update(ok=False, reason=f"the workflow is in the catalog, but the session could not record it: {e}")
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="catalog_save.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd in ("plan", "set", "save"):
        sp = sub.add_parser(cmd)
        runstate.add_session_flag(sp)
        if cmd == "set":
            sp.add_argument("--json", required=True)
        if cmd == "save":
            sp.add_argument("--plan", required=True, help="the plan's ID, as the user saw it")
            sp.add_argument("--workflow", action="store_true", help="also save the workflow, after its functions")
    args = p.parse_args(argv)
    if runstate.resolve_args(args, "session"):
        return 2
    try:
        if not args.session:
            raise InputError("pass --session")
        session = Path(args.session)
        if args.cmd == "plan":
            state = runstate.load(session)
            _refuse_execution(state)
            result = {"ok": True, **make_plan(state)}
        elif args.cmd == "set":
            result = set_answers(session, json.loads(Path(args.json).read_text()))
        else:
            result = save(session, args.plan, args.workflow)
    except (InputError, StoreError, OSError, ValueError) as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
