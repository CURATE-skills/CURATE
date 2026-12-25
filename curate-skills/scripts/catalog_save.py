# /// script
# requires-python = "==3.13.*"
# dependencies = ["pydantic==2.11.7", "rank-bm25==0.2.2", "cwl-utils==0.47", "pyyaml==6.0.2", "pegasus-wms.api==5.1.3"]
# ///
"""Gate 5: save a session's functions, and its workflow, to the new catalog (catalog_store.py; step 13).

The layout reuse reads (catalog_reuse.py). Files of the older layout (functions/<uuid>.json) are never read,
changed or deleted.

Usage (prints JSON {"ok": ...}; exit 0 ok, 1 needs attention, 2 bad input):
  catalog_save.py plan --session S             what a save would do; writes nothing
  catalog_save.py set  --session S --json F    keep keywords and the user's answers in the session, and plan again
  catalog_save.py edit --session S [--file T]  the user's "Other" text at Gate 5 (T, or stdin): the edits it names,
                                               one or more, on one line or several ("description for <step>: …",
                                               "keywords for <step>: a, b",
                                               "description for the workflow: …"); not_an_edit if it is not one
  catalog_save.py save --session S --plan ID [--workflow]
                                               save, if the plan is still the one that was shown; with
                                               --workflow also the version Gate 4 published (after its functions)

F: {"keywords": {step: [word, ...]},           proposed for the steps in the plan's "needs_keywords" (4-10 words)
    "user_keywords": {step: [word, ...]},      what the user changed them to: always used
    "descriptions": {step: text},              by Claude, for the steps in "needs_description" (1-3 sentences)
    "user_descriptions": {step: text},         the user's: always used, and kept by later saves
    "workflow_description": text,              the user's, for the workflow's workflow.json
    "answers": {step: "new_version" | "skip" | {"name": other name}}}   to the plan's "questions"

What happens to each step of the workflow:
  skipped      no code, not verified, not a plain function, or the user said so
  linked       it came from the catalog (state "catalog_sources") and its code and interface still have
               that version's hashes: nothing is written, not even its labels, unless the user edits them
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
  catalog_answers    {step: {"code", "keywords", "by", "proposed_description", "user_description", "name",
                     "new_version", "skip"}}, for that code only (the preview lists the user's that no longer apply)
  catalog_workflow_answers  {"workflow_id", "description"}: the user's description of the workflow

The description a save writes (plan item "description_from"): the user's edit; else one edited by hand in
the catalog is kept; else, for a step adapted or changed from an existing function (its origin: a catalog
version, an id of the older layout (whose entry is not read), or this session's earlier code), what Claude wrote, the catalog's
current one, its origin's, and only then its own (it may still be the change it was asked for); for any
other step its own. An adapted step's adaptation note (state "adaptation_notes") is kept with the new
version as meta.json "change_note".
  catalog_functions  {step: {"name", "version", "code_hash", "spec_hash"}}: what each step is in the catalog
  catalog_workflow   {"workflow_id", "name", "version"}: the workflow version saved (or found there)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

import catalog_reuse
import catalog_store
import catalog_search
import catalog_workflow
import function_hash
import ids
import runstate
from catalog_store import CatalogUnavailable, DamagedVersion, Store, StoreError, check_name, stored_function, where_from
from catalog_workflow import NotStorable
from curate_models import FunctionSpec, WorkflowSpec
from plain_contract import is_plain

InputError = catalog_store.InputError
VERIFIED_STATUSES = {"passed", "reused"}


def deployed_run_problem(state: dict) -> str | None:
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
        changed = _changes(store, origin, f)  # adapted, or reused as is and then changed in this workflow
        how = "adapted from" if f.source == "adapt" else "from"
        return f"{how} {f.catalog_id}" + (f"; changed: {changed}" if changed else ""), last
    if mine and any(_workflow_name(v["meta"].get("workflow")) == mine for v in versions):
        return f"from the same workflow, {mine}", last
    if any(v["code"] == f.code for v in versions):
        return "the same code with another interface", last
    return None, last


def _stored(store: Store, origin: tuple[str, int]) -> dict | None:
    """A catalog version as a function (spec fields and code); None if it cannot be read."""
    try:
        got = store.get_function(*origin)
    except StoreError:
        return None
    return {**stored_function(got["name"], got["spec"], got["meta"]), "code": got["code"]}


def _changes(store: Store, origin: tuple[str, int], f: FunctionSpec) -> str | None:
    """What differs from the version `f` came from, in words; None if that version cannot be read."""
    return _differences(_stored(store, origin), f)


def _differences(was: dict | None, f: FunctionSpec) -> str | None:
    if was is None:
        return None
    before, after = function_hash.interface(was), function_hash.interface(f)
    out = ["code"] if (was.get("code") or "") != (f.code or "") else []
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


SHORT = 160  # a description in the preview: its first sentence, at most this long (review/gate5.md has it all)
FULL = "review/gate5.md"


def short(text) -> str:
    """The first sentence, at most SHORT characters; "…" if anything is left out."""
    t = _one_line(text)
    m = re.match(r"(.+?[.!?])(?:\s|$)", t)
    first = m.group(1) if m else t
    if len(first) > SHORT:
        return first[:SHORT - 1].rstrip() + "…"
    return first + (" …" if len(first) < len(t) else "")


# Where the description a save writes comes from (plan item "description_from"), as the preview says it.
SOURCES = {"user": "edited by you", "claude": "written by Claude", "catalog": "kept from the catalog",
           "session": "from this session", "note": "from this session; it may contain the change request"}


def _origin(store: Store, node: FunctionSpec) -> dict | None:
    """Where a step adapted or changed from an existing function came from: {"label", "description",
    "function"} (the description and function None if they cannot be read). None for one that was not
    (new, or the user's own model). An id of the older layout (a uuid) still makes the step adapted, but its
    entry is not read: with no description from Claude, the step keeps its own, marked as possibly holding
    the change request."""
    cid = node.catalog_id
    parsed = catalog_reuse.parse(cid)
    if parsed and parsed[1]:
        was = _stored(store, parsed)
        return {"label": cid, "description": (was or {}).get("description"), "function": was}
    if cid:  # an id of the older layout: the entry is not read
        return {"label": f"{cid} (older catalog layout, not read)", "description": None, "function": None,
                "brief": "a function in the older catalog layout, which is no longer read"}  # the preview; gate5.md keeps the id
    if node.origin_kind == "cache" and node.source == "adapt":
        return {"label": "this session's earlier code", "description": None, "function": None}
    return None


def _description(store: Store, name: str, f: FunctionSpec, answers: dict, origin: dict | None,
                 have: list[int]) -> tuple[str, str, str | None]:
    """(the description a save writes into the version, where it is from, the origin's label if from there).
    A step not adapted or changed from an existing function: its own. One that was: what Claude wrote at
    finalize; if nothing, the catalog's current one, then its origin's; only if neither, its own, which
    may still be the change it was asked for. The user's edit is not this: it goes to function.json."""
    if origin is None:
        return f.description, "session", None
    if answers.get("proposed_description"):
        return answers["proposed_description"], "claude", None
    if have:
        try:
            current = store.function_labels(name).get("description")
        except StoreError:
            current = None
        if isinstance(current, str) and current.strip():
            return current, "catalog", None
    if origin["description"]:
        return origin["description"], "origin", origin["label"]
    return f.description, "note" if f.source == "adapt" else "session", None


def _ask(item: dict, question: str, options: list[tuple[str, object]]) -> None:
    item.update(status="ask", question=question,
                options=[{"label": label, "answer": answer} for label, answer in options])


def _user(answers: dict) -> tuple[str | None, list[str] | None]:
    """The user's own description and keywords for a step, if any."""
    return (answers.get("user_description"),
            answers.get("keywords") if answers.get("by") == "user" else None)


def _labels(before: dict | None, after: dict) -> dict:
    keep = ("description", "keywords", "latest")
    return {"before": {k: before.get(k) for k in keep} if before is not None else None,
            "after": {k: after.get(k) for k in keep}}


def _plan_step(store: Store, node: FunctionSpec, state: dict, taken: dict[str, str]) -> dict:
    item = {"step": node.name, "name": node.name, "status": "skip", "version": None, "reason": None,
            "keywords": None, "keywords_from": None, "changes_labels": False, "needs_keywords": False, "seen": None,
            "labels": None, "description_from": None, "description_origin": None, "description_unused": None,
            "user_description": None, "adapted": False, "origin": None, "change_note": None, "description": None,
            "description_unused_from": None, "needs_description": False}
    status = ((state.get("mga") or {}).get(node.name) or {}).get("status")
    answers = _answers(state, node)
    for skip, reason in (
            (not (node.code or "").strip(), "no code"),
            (status not in VERIFIED_STATUSES, f"not verified (stub test: {status or 'not run'})"),
            (not is_plain(node.code), "not a plain function (older FaaSr style)"),
            (answers.get("skip"), "you chose not to save it")):
        if skip:
            return {**item, "reason": reason}
    user_description, user_keywords = _user(answers)
    try:
        src = _linked(store, node, state)
    except DamagedVersion as e:
        return {**item, "status": "refused", "reason": f"the version it came from cannot be used: {e}"}
    if src:
        # Linked: the version it came from, unchanged: nothing is written, not even its labels, unless the
        # user edited them at Gate 5. Its description in the session is not used: it may be an adaptation
        # note, and a note is not a catalog description (a step saved or found again below writes the
        # description _description chooses).
        item.update(status="linked", name=src["name"], version=src["version"], reason="unchanged from the catalog")
        if user_description is not None or user_keywords is not None:
            try:
                item["seen"] = store.seen(src["name"])
                before, after = store.next_labels(src["name"], src["version"], None, user_keywords,
                                                  user_keywords is not None, user_description)
            except CatalogUnavailable:
                raise
            except (StoreError, ValueError) as e:
                return {**item, "status": "refused", "reason": str(e)}
            item.update(labels=_labels(before, after), changes_labels=any(
                            after.get(k) != (before or {}).get(k) for k in ("description", "keywords")), keywords=user_keywords,
                        keywords_from="user" if user_keywords is not None else None, user_description=user_description,
                        description_from="user" if user_description is not None else None)
        return item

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
    origin = _origin(store, node)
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
        if origin and not (item["reason"] or "").startswith(("adapted from", "from " + str(node.catalog_id))):
            changed = _differences(origin["function"], f)
            how = "adapted from" if node.source == "adapt" else "from"
            item["reason"], item["reason_brief"] = ("; ".join(x for x in (item["reason"], f"{how} {origin[key]}"
                                                     + (f"; changed: {changed}" if changed else "")) if x)
                                                     for key in ("label", "brief" if "brief" in origin else "label"))
        item["status"] = "reuse" if same else "save"
        item["version"] = same or max(have, default=0) + 1
        if entry_words and (by == "user" or not has_words):
            item.update(keywords=entry_words, keywords_from=by)
        elif not have:
            item.update(keywords=fallback_keywords(f), keywords_from="fallback")
        text, source, from_label = _description(store, name, f, answers, origin, have)
        item.update(adapted=origin is not None, origin=origin and origin["label"], description_from=source,
                    description_origin=from_label, user_description=user_description,
                    needs_description=origin is not None and source != "claude" and user_description is None)
        if origin is not None and node.source == "adapt":
            item["change_note"] = (state.get("adaptation_notes") or {}).get(node.name) or None
        before, after = store.next_labels(name, item["version"], text, item["keywords"], relabel=True,
                                          user_description=user_description)
        item["labels"] = _labels(before, after)
        item["changes_labels"] = before is not None and any(after.get(k) != before.get(k) for k in (
            "description", "keywords", *(("latest",) if item["status"] == "reuse" else ())))
        if user_description is not None:
            item["description_from"] = "user"
        elif after["description"] != text:
            # the catalog's is kept: edited by hand (for the latest version), or a newer version's
            item["description_unused_from"] = _source(item)
            item["description_from"] = "hand" if item["version"] == after["latest"] else "newer"
            item["description_unused"] = text
        item["description"] = text
    except CatalogUnavailable:
        raise
    except (StoreError, ValueError) as e:
        item.update(status="refused", reason=str(e), needs_keywords=False, needs_description=False)
    return item


def _stale(state: dict, nodes: list[FunctionSpec]) -> list[dict]:
    """The user's edits and answers that were for code a step no longer has: shown, not used, not dropped."""
    now = {n.name: function_hash.code_hash(n.code or "") for n in nodes}
    out = []
    for step, a in sorted((state.get("catalog_answers") or {}).items()):
        if step not in now or not isinstance(a, dict) or a.get("code") == now[step]:
            continue
        what = [f'description "{short(a.get("user_description"))}"' if a.get("user_description") else None,
                f"keywords {', '.join(a.get('keywords') or [])}" if a.get("by") == "user" else None,
                f"the name `{a['name']}`" if a.get("name") else None,
                "a new version" if a.get("new_version") else None, "don't save it" if a.get("skip") else None]
        if what := [w for w in what if w]:
            out.append({"step": step, "what": "; ".join(what)})
    w = state.get("catalog_workflow_answers") or {}
    if w.get("description") and w.get("workflow_id") != state.get("workflow_id"):
        out.append({"step": None, "what": f'workflow description "{short(w["description"])}" (it was for '
                                          f'{w.get("workflow_id")})'})
    return out


def _nodes(state: dict) -> list[FunctionSpec]:
    """The steps, each with a catalog_id (name@v<N>) only if this session checked it against this catalog
    (state "catalog_sources", made at reuse): a catalog_id that came with the spec (an imported workflow, a
    version from elsewhere) names a function of the catalog it was saved in, which may not be this one's."""
    if not state.get("spec"):
        raise InputError("this session has no workflow spec yet")
    sources = state.get("catalog_sources") or {}
    out = []
    for n in WorkflowSpec.model_validate(state["spec"]).nodes:
        parsed = catalog_reuse.parse(n.catalog_id)
        if parsed and parsed[1]:
            src = sources.get(n.name)
            if not (isinstance(src, dict) and catalog_reuse.label(src.get("name"), src.get("version")) == n.catalog_id):
                n = n.model_copy(update={"catalog_id": None})
        out.append(n)
    return out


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
    item = {"workflow_id": wid, "status": "none", "reason": None, "name": None, "version": None, "seen": None, "from": None,
            "user_description": None, "description_before": None}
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
    item.update(catalog_workflow.plan(store, state, pub, hashes, project=_project_of(state)))
    w = state.get("catalog_workflow_answers") or {}
    if item["status"] in ("save", "same") and w.get("description") and w.get("workflow_id") == wid:
        try:
            item["description_before"] = store.workflow_labels(item["name"]).get("description")
        except StoreError:
            item["description_before"] = None
        item["user_description"] = w["description"]
    return item


def _project_of(state: dict):
    """The session's project, as Gate 4 named it in its reservation."""
    if state.get("project_dir"):
        return Path(state["project_dir"])
    return ids.project_of_path(state["run_dir"]) if state.get("run_dir") else None


def make_plan(state: dict) -> dict:
    """What a save would do now, from the session's state and its catalog. Writes nothing."""
    store, taken = _store(state), {}
    store.check_format()
    nodes = _nodes(state)
    steps = [_plan_step(store, n, state, taken) for n in nodes]
    workflow = _plan_workflow(store, state, steps)
    stale = _stale(state, nodes)
    text = json.dumps([str(store.root), state.get("workflow_id"), steps, workflow, stale], sort_keys=True)
    plan = {"plan": hashlib.sha256(text.encode()).hexdigest()[:8], "catalog_dir": str(store.root), "steps": steps,
            "workflow": workflow, "stale": stale,
            "needs_keywords": [i["step"] for i in steps if i["needs_keywords"]],
            "needs_description": [{"step": i["step"], "name": i["name"], "from": i["origin"],
                                   "description": i["description"] if i["description_from"] != "note" else None,
                                   "note": i["change_note"]} for i in steps if i.get("needs_description")],
            "questions": [{k: i[k] for k in ("step", "question", "options")} for i in steps if i["status"] == "ask"]}
    return {**plan, "lines": plan_lines(plan), "detail_lines": plan_lines(plan, detailed=True),
            "workflow_line": workflow_line(workflow), "options": options(plan)}


# ── what the user sees ───────────────────────────────────────────────────────

def _text(value, detailed: bool) -> str:
    return f'"{_one_line(value) if detailed else short(value)}"'


def _source(i: dict) -> str:
    if i["description_from"] == "origin":
        return f"from {i['description_origin']}"
    return SOURCES[i["description_from"]]


def _description_lines(i: dict, detailed: bool) -> list[str]:
    if not i["labels"] or not i["description_from"]:
        return []
    before, after = (i["labels"] or {}).get("before"), (i["labels"] or {}).get("after") or {}
    new, how = after.get("description"), i["description_from"]
    if how in ("hand", "newer"):
        kept = ("the catalog's is kept, edited by hand" if how == "hand" else
                "the catalog's is kept: it is the latest version's")
        out = [f"description: {kept} ({_text(new, detailed)})"]
        unused, by = i["description_unused"], i["description_unused_from"]
        if how == "hand" and unused and detailed:
            out.append(f"not used: {_text(unused, True)} ({by})")
        elif how == "hand" and unused and by == SOURCES["claude"]:
            out[-1] += f"; the text Claude wrote is in {FULL}"
        return out
    if before is None:
        return [f"description: {_text(new, detailed)} ({_source(i)})"]
    old = before.get("description")
    if old == new:
        return []
    line = f"description: {_text(old, detailed)} → {_text(new, detailed)} ({_source(i)})"
    if not detailed and short(old) == short(new):
        line += f" — the shortened texts look the same, but the full texts differ: see {FULL}"
    return [line]


def _keyword_lines(i: dict) -> list[str]:
    before, after = (i["labels"] or {}).get("before"), (i["labels"] or {}).get("after") or {}
    made = " (made from its name and packages: none were proposed)" if i["keywords_from"] == "fallback" else ""
    by = " (edited by you)" if i["keywords_from"] == "user" else ""
    words = ", ".join(after.get("keywords") or []) or "none"
    if before is None:
        return []  # on the step's line
    if after.get("keywords") == before.get("keywords"):
        return []
    return [f"keywords: {', '.join(map(str, before.get('keywords') or [])) or 'none'} → {words}{made}{by}"]


def _step_lines(i: dict, detailed: bool) -> list[str]:
    at = f"`{i['name']}@v{i['version']}`"
    reason = i["reason"] if detailed else i.get("reason_brief") or i["reason"]
    if i["name"] != i["step"]:
        at += f" (the step stays `{i['step']}`)"
    head = f"- `{i['step']}` → "
    if i["status"] == "linked":
        head += f"linked {at}, reused unchanged" + ("; its labels change" if i["changes_labels"] else ": nothing to write")
    elif i["status"] == "reuse":
        head += f"already there as {at}" + (" (its labels change)" if i["changes_labels"] else " (no change)")
    elif i["version"] == 1:
        words = ", ".join((i["labels"] or {}).get("after", {}).get("keywords") or []) or "none"
        made = " (made from its name and packages: none were proposed)" if i["keywords_from"] == "fallback" else ""
        head += f"new {at}" + (f" ({reason})" if reason else "") + f" · keywords: {words}{made}"
    else:
        head += f"new version {at} ({reason})"
    out = [head]
    sub = _description_lines(i, detailed) + _keyword_lines(i)
    after, before = (i["labels"] or {}).get("after") or {}, (i["labels"] or {}).get("before")
    if i["status"] == "reuse" and before is not None and after.get("latest") != before.get("latest"):
        sub.append(f"latest version in function.json: {before.get('latest')} → {after['latest']} (put right)")
    if i["change_note"] and i["status"] == "save":
        sub.append(f"what changed: {_text(i['change_note'], detailed)}")
    return out + [f"  - {line}" for line in sub]


def plan_lines(plan: dict, detailed: bool = False) -> list[str]:
    """The plan for the user: counts first, then each step that writes something or needs something, with
    its label changes under it; steps linked unchanged and skipped steps on one line each. `detailed` (the
    review file): every step on its own line, and every text in full."""
    steps = plan["steps"]
    kinds = (("new", lambda i: i["status"] == "save" and i["version"] == 1),
             ("new version", lambda i: i["status"] == "save" and i["version"] > 1),
             ("already there", lambda i: i["status"] == "reuse"), ("linked", lambda i: i["status"] == "linked"),
             ("skipped", lambda i: i["status"] == "skip"), ("need your answer", lambda i: i["status"] == "ask"),
             ("cannot be saved", lambda i: i["status"] == "refused"))
    counts = [(label, sum(map(test, steps))) for label, test in kinds]
    plural = {"new version": "new versions"}
    out = [f"Functions: {len(steps)} — " + ", ".join(f"{n} {plural.get(label, label) if n > 1 else label}"
                                                     for label, n in counts if n)]
    folded_linked = [i for i in steps if i["status"] == "linked" and not i["changes_labels"] and not detailed]
    folded_skip = [i for i in steps if i["status"] == "skip" and not detailed]
    for i in steps:
        if i in folded_linked or i in folded_skip:
            continue
        if i["status"] == "skip":
            out.append(f"- `{i['step']}` → skipped: {i['reason']}")
        elif i["status"] == "refused":
            out.append(f"- `{i['step']}` → **cannot be saved:** {i['reason']}")
        elif i["status"] == "ask":
            out.append(f"- `{i['step']}` → **needs your answer:** {i['question']}")
        else:
            out += _step_lines(i, detailed)
    if folded_linked:
        out.append("- linked, reused unchanged (nothing to write): " + ", ".join(
            f"`{i['name']}@v{i['version']}`" + (f" (step `{i['step']}`)" if i["name"] != i["step"] else "")
            for i in folded_linked))
    if folded_skip:
        out.append("- skipped: " + ", ".join(f"`{i['step']}` ({i['reason']})" for i in folded_skip))
    if plan.get("stale"):
        out += ["", "Edits that no longer apply (made for code the step no longer has; make them again if they still fit):"]
        out += [f"- {'`' + x['step'] + '`' if x['step'] else 'the workflow'}: {x['what']}" for x in plan["stale"]]
    return out


def workflow_line(w: dict, detailed: bool = False) -> str:
    if w["status"] == "none":
        return f"Workflow: none to save: {w['reason']}"
    at = f"Workflow: `{w['workflow_id']}` → "
    if w["status"] == "refused":
        return at + f"**cannot be saved:** {w['reason']}"
    described = ""
    if w.get("user_description") and w["user_description"] != w.get("description_before"):
        described = (f"\n  - description: " + (f"{_text(w['description_before'], detailed)} → "
                                               if w.get("description_before") else "")
                     + f"{_text(w['user_description'], detailed)} (edited by you)")
    if w["status"] == "same":
        return at + f"already in the catalog {w['from']}: " + \
            ("only its description changes" if described else "nothing to write") + described
    return at + f"new version {w['version']} of `{w['name']}`" + described


def options(plan: dict) -> list[str]:
    """Gate 5's options: "Save functions only" if a function can be saved, "Save functions and workflow"
    if the workflow can; "Stop here" only when nothing can be saved (a question needs two options)."""
    functions = any(i["status"] in ("save", "reuse", "linked") for i in plan["steps"])
    workflow = plan["workflow"]["status"] in ("save", "same")
    out = (["Save functions only"] if functions else []) + (["Save functions and workflow"] if workflow else [])
    return out + ["Don't save"] + ([] if out else ["Stop here"])


EDITING = ('To change a description or keywords, choose "Other" and type one or more of: '
           '`description for <step>: <text>`, `keywords for <step>: word, word`, or `description for the workflow: <text>`.')


def preview_lines(state: dict, detailed: bool = False) -> list[str]:
    """For Gate 5's preview (spec.save_preview): the functions, then the workflow."""
    plan = make_plan(state)
    return [f"Plan `{plan['plan']}`" + ("" if not detailed else ": if the catalog or your answers change after this, "
                                         "the save stops and shows a new plan"), "",
            *(plan["detail_lines"] if detailed else plan["lines"]), "", workflow_line(plan["workflow"], detailed)]


# ── commands ─────────────────────────────────────────────────────────────────

PARTS = ("keywords", "user_keywords", "descriptions", "user_descriptions", "answers")
CLAUDES, USERS = 600, 2000  # longest description Claude (1-3 sentences) and the user may write


def _a_description(step: str, text, longest: int) -> str:
    if not isinstance(text, str) or not text.strip():
        raise InputError(f"{step}: a description is text, and not empty")
    if len(text := text.strip()) > longest:
        raise InputError(f"{step}: the description is {len(text)} characters; at most {longest}")
    return text


def set_answers(session: Path, data) -> dict:
    if not isinstance(data, dict) or (unknown := set(data) - {*PARTS, "workflow_description"}):
        raise InputError(f"the file must be an object with {', '.join(PARTS)} and workflow_description"
                         + (f", not {', '.join(sorted(unknown))}" if isinstance(data, dict) else ""))
    if not all(isinstance(data[k], dict) for k in PARTS if k in data):
        raise InputError(f"{', '.join(PARTS)} must each be an object {{step: ...}}")
    kept: list[str] = []
    kept_descriptions: list[str] = []

    def change(state: dict) -> None:
        _refuse_execution(state)
        nodes = {n.name: n for n in _nodes(state)}
        if unknown := sorted({step for part in PARTS for step in data.get(part) or {}} - set(nodes)):
            raise InputError(f"no such step: {', '.join(unknown)} (steps: {', '.join(nodes)})")
        if data.get("descriptions"):
            plan = {i["step"]: i for i in make_plan(state)["steps"]}
            if wrong := sorted(s for s in data["descriptions"] if not plan[s]["adapted"]
                               or plan[s]["status"] not in ("save", "reuse")):
                raise InputError(f"Claude writes descriptions only for the steps in the plan's needs_description, "
                                 f"not {', '.join(wrong)}: a step not adapted keeps its own")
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
        for step, given in (data.get("descriptions") or {}).items():
            text, e = _a_description(step, given, CLAUDES), entry(step)
            e.update(proposed_description=text)  # kept: if the user's edit goes, Claude's is next
            if e.get("user_description"):
                kept_descriptions.append(step)
        for step, given in (data.get("user_descriptions") or {}).items():
            entry(step).update(user_description=_a_description(step, given, USERS))
        if "workflow_description" in data:
            if not state.get("workflow_id"):
                raise InputError("this session has no published workflow version to describe")
            state["catalog_workflow_answers"] = {"workflow_id": state["workflow_id"], "description":
                                                 _a_description("the workflow", data["workflow_description"], USERS)}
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
    return {"ok": True, **({"kept_the_users_keywords": kept} if kept else {}),
            **({"kept_the_users_descriptions": kept_descriptions} if kept_descriptions else {}), **make_plan(state)}


EDIT = re.compile(r"(description|keywords)\s+for\s+(.+?)\s*:\s*(.*)", re.I | re.S)
WORKFLOW = ("the workflow", "workflow")


def parse_edits(text: str, state: dict) -> dict:
    """The user's "Other" text at Gate 5 as set_answers data. NotAnEdit if a line is not an edit (the text is
    a question or a request: nothing is changed); InputError for an edit that cannot be made."""
    if not text.strip():
        raise NotAnEdit("the text is empty")
    plan = make_plan(state)
    steps = {i["step"]: i for i in plan["steps"]}
    by_name = {i["name"]: i for i in plan["steps"] if i["status"] in ("save", "reuse", "linked")}
    w = plan["workflow"]
    workflow_names = {*WORKFLOW, *(x for x in (w["workflow_id"], w["name"]) if x)}
    data: dict = {}
    for line in _edit_parts(text, {*steps, *by_name, *workflow_names}):
        m = EDIT.fullmatch(line)
        if not m:
            raise NotAnEdit(f"not an edit: {line!r}")
        what, target, value = m.group(1).lower(), m.group(2).strip().strip("`'\"").strip(), m.group(3).strip()
        if not value:
            raise InputError(f"{line!r}: nothing after the colon")
        if target.lower() in workflow_names:
            if what == "keywords":
                raise InputError("a workflow has no keywords; its description can be changed")
            if w["status"] not in ("save", "same"):
                raise InputError(f"the workflow cannot be saved ({w['reason']}), so its description cannot be changed")
            data["workflow_description"] = value
            continue
        item = steps.get(target) or by_name.get(target)
        if item is None:
            raise InputError(f"no step {target!r}; the steps are {', '.join(f'`{s}`' for s in steps)}, and the workflow")
        if item["status"] not in ("save", "reuse", "linked"):
            raise InputError(f"`{item['step']}` is not saved ({_blocked(item)}), so its {what} cannot be changed")
        if what == "keywords":
            data.setdefault("user_keywords", {})[item["step"]] = [w.strip() for w in value.split(",") if w.strip()]
        else:
            data.setdefault("user_descriptions", {})[item["step"]] = value
    return data


def _edit_parts(text: str, targets: set[str]) -> list[str]:
    """The edits in the "Other" text, one per part: a part starts at each "description for <step>:",
    "keywords for <step>:" or "description for the workflow:" whose target exists, with or without a line break
    before it (a pasted box often joins the lines). A line break still ends an edit: every other line must be an
    edit itself, so a request written below an edit is not taken into its text."""
    alts = "|".join(re.escape(t) for t in sorted(targets, key=len, reverse=True))
    starts = [m.start() for m in re.finditer(rf"(?<![\w-])(?:description|keywords)\s+for\s+[`'\"]?(?:{alts})[`'\"]?\s*:",
                                             text, re.I)] if alts else []
    cuts = sorted({0, *starts, *(m.end() for m in re.finditer(r"\n", text))})
    return [part for a, b in zip(cuts, [*cuts[1:], len(text)]) if (part := text[a:b].strip())]


class NotAnEdit(Exception):
    pass


def edit(session: Path, text: str) -> dict:
    """Gate 5's "Other" text: make the edits it names (descriptions, keywords) and plan again; or, if it is
    not one, change nothing. Either way the preview is shown again and the user asked again."""
    state = runstate.load(session)
    _refuse_execution(state)
    try:
        data = parse_edits(text, state)
    except NotAnEdit as e:
        return {"ok": False, "not_an_edit": True, "error": f"{e}; nothing was changed. If it asks for something "
                "else, answer it, then show the preview and ask again", **make_plan(state)}
    return {**set_answers(session, data), "edited": sorted({s for part in data.values() if isinstance(part, dict)
                                                           for s in part} | ({"the workflow"} if
                                                           "workflow_description" in data else set()))}


def _refuse_execution(state: dict) -> None:
    if runstate.is_execution(state):
        raise InputError("this is a run (an execution) of a published version: its functions are saved by the "
                         "session that approved it")


def save(session: Path, plan_id: str, workflow: bool = False) -> dict:
    state = runstate.load(session)
    _refuse_execution(state)
    if problem := deployed_run_problem(state):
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
                if i["status"] == "linked" and i["changes_labels"]:  # the user's edits: labels only
                    store.relabel(i["name"], i["version"], i["keywords"] if i["keywords_from"] == "user" else None,
                                  i["user_description"], expect=i["seen"])
                elif i["status"] == "save" or i["changes_labels"]:
                    f = nodes[i["step"]].model_copy(update={"name": i["name"], "description": i["description"]})
                    origin = catalog_reuse.parse(f.catalog_id)  # name@v<N>: the catalog version it came from
                    created = store.save_function(f, workflow=state.get("workflow_id") or "", keywords=i["keywords"],
                                                  relabel=True, expect=i["seen"],
                                                  derived_from=catalog_reuse.label(*origin) if origin and origin[1]
                                                  else None, user_description=i["user_description"],
                                                  change_note=i["change_note"])["created"]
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
        got = store.save_workflow(pub["name"], pub["version"], files, expect=w["seen"],
                                  description=w.get("user_description"))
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
    for cmd in ("plan", "set", "edit", "save"):
        sp = sub.add_parser(cmd)
        runstate.add_session_flag(sp)
        if cmd == "set":
            sp.add_argument("--json", required=True)
        if cmd == "edit":
            sp.add_argument("--file", help="the user's text (default: read from stdin)")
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
        elif args.cmd == "edit":
            text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.buffer.read().decode("utf-8")
            result = edit(session, text)
        else:
            result = save(session, args.plan, args.workflow)
    except (InputError, StoreError, OSError, ValueError) as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
