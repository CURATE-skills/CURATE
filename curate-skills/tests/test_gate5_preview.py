"""Gate 5's preview and questions (step 13, commit 8): which description a save writes, the user's edits
in "Other", the adaptation note, package changes, the options, and a compact preview."""
import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import catalog_save as V
import catalog_store as CS
import spec as S
from conftest import call, ok
from curate_models import FunctionSpec, IOSpec, WorkflowSpec
from test_catalog_reuse import CODE, adapted, cat, finished, fn, reused
from test_catalog_store import tree
from test_catalog_workflow import WORDCOUNT, published_session

PLUGIN = Path(__file__).resolve().parents[1]
UUID = "6b447849-58a8-4439-aa3d-8a148670ddef"
KW = ["split", "text", "chunks", "batches"]


def state(run) -> dict:
    return json.loads((run / "state.json").read_text())


def write_state(run, **changes):
    s = state(run)
    s.update(changes)
    (run / "state.json").write_text(json.dumps(s))


def plan(run, capsys) -> dict:
    return ok(V, ["plan", "--session", str(run)], capsys)


def step(p: dict, name="split") -> dict:
    return next(i for i in p["steps"] if i["step"] == name)


def put(run, capsys, code=0, **data) -> dict:
    f = run / "work" / "catalog-save.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps(data))
    got, out = call(V, ["set", "--session", str(run), "--json", str(f)], capsys)
    assert got == code, out
    return out


def edit(run, capsys, text: str, code=0, stdin=False, monkeypatch=None) -> dict:
    if stdin:
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode("utf-8")), encoding="utf-8"))
        got, out = call(V, ["edit", "--session", str(run)], capsys)
    else:
        f = run / "work" / "gate5-other.txt"
        f.parent.mkdir(exist_ok=True)
        f.write_text(text, encoding="utf-8")
        got, out = call(V, ["edit", "--session", str(run), "--file", str(f)], capsys)
    assert got == code, out
    return out


def save(run, capsys, code=0, workflow=False) -> dict:
    p = plan(run, capsys)["plan"]
    got, out = call(V, ["save", "--session", str(run), "--plan", p, *(["--workflow"] if workflow else [])], capsys)
    assert got == code, out
    return out


def root(tmp_path) -> Path:
    return tmp_path / "catalog"


def labels(tmp_path, name="split") -> dict:
    return json.loads((root(tmp_path) / "functions" / name / "function.json").read_text())


def meta(tmp_path, name, version) -> dict:
    return json.loads((root(tmp_path) / "functions" / name / f"v{version}" / "meta.json").read_text())


def spec_json(tmp_path, name, version) -> dict:
    return json.loads((root(tmp_path) / "functions" / name / f"v{version}" / "spec.json").read_text())


def done(make_run, base, node, status="reused", stored=None, sources=True, **more):
    """finished() with its own catalog under `base`, and more state."""
    run = finished(make_run, base, node, status=status, stored=stored, sources=sources)
    write_state(run, catalog_dir=str(base / "catalog"), **more)
    return run


def fresh(make_run, tmp_path, status="reused"):
    """A session with one new step, `cut` (the catalog has another function, split)."""
    return finished(make_run, tmp_path, fn("cut"), status=status, sources=False)


def gate5(run, capsys) -> dict:
    return ok(S, ["show", "--session", str(run), "--gate", "5"], capsys)


# ── 1. which steps need a description written ────────────────────────────────

@pytest.mark.parametrize("node, why", [
    (adapted(), "adapted from a catalog function"),
    (adapted(catalog_id=UUID), "adapted from an entry of the older layout"),
    (fn(source="adapt", origin_kind="cache", origin_name="split", code=CODE + "# again\n"),
     "adapted from this session's earlier code (spec.py decide_node)"),
    (reused(code=CODE + "# changed at Gate 3\n"), "reused, then changed at Gate 3"),
])
def test_a_step_adapted_or_changed_needs_a_description(make_run, capsys, tmp_path, node, why):
    run = finished(make_run, tmp_path, node, workflow_id="word-count-v2")  # a new version: no question first
    p = plan(run, capsys)
    (need,) = p["needs_description"]
    assert need["step"] == "split" and step(p)["adapted"], why


@pytest.mark.parametrize("node", [fn(), fn(source="cached", origin_kind="cache", origin_name="split"),
                                  fn(source="user_provided", user_model_mode="adapt")])
def test_a_step_not_adapted_keeps_its_own(make_run, capsys, tmp_path, node):
    s = cat(tmp_path)
    s.init()
    run = make_run(spec=WorkflowSpec(name="w", entry="split", nodes=[node]), stage="finalize", workflow_id="w-v1",
                   mga={"split": {"status": "passed"}}, validation={"ok": True})
    p = plan(run, capsys)
    assert p["needs_description"] == [] and step(p)["description_from"] == "session"
    put(run, capsys, code=2, descriptions={"split": "Claude's."})  # not asked for one


def test_a_linked_step_needs_none(make_run, capsys, tmp_path):
    p = plan(finished(make_run, tmp_path, reused(description="An adaptation note.")), capsys)
    assert p["needs_description"] == [] and step(p)["status"] == "linked"


def test_without_claudes_text_the_catalogs_then_the_origins_then_its_own(make_run, capsys, tmp_path):
    # the same name: the catalog's current description (not the adaptation note in the session)
    run = finished(make_run, tmp_path, adapted(description="Sort the keys too."))
    i = step(plan(run, capsys))
    assert (i["description"], i["description_from"]) == ("The split step.", "catalog")
    # another name: its origin's
    run = done(make_run, tmp_path / "b", adapted("cut", description="Sort the keys too."))
    i = step(plan(run, capsys), "cut")
    assert (i["description"], i["description_from"], i["description_origin"]) == ("The split step.", "origin", "split@v1")
    assert '  - description: "The split step." (from split@v1)' in plan(run, capsys)["lines"]
    # an id of the older layout (its entry is not read, even if the file is there): its own, and the preview
    # says it may be the change it was asked for
    run = done(make_run, tmp_path / "d", adapted("cut", catalog_id=UUID, description="Sort the keys too."))
    old = root(tmp_path / "d") / "functions" / f"{UUID}.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(json.dumps({"id": UUID, "function_spec": {"name": "download_ghcn_station",
                                                             "description": "Download one station's daily data."}}))
    before = old.read_bytes()
    i = step(plan(run, capsys), "cut")
    assert (i["description"], i["description_from"]) == ("Sort the keys too.", "note")
    assert '  - description: "Sort the keys too." (from this session; it may contain the change request)' in \
        plan(run, capsys)["lines"]
    assert old.read_bytes() == before


# ── adaptation notes ─────────────────────────────────────────────────────────

def test_apply_candidates_records_the_notes_and_later_starts_carry_them(make_run, capsys, tmp_path):
    from test_catalog_reuse import SKELETON, apply, write
    cat(tmp_path).save_function(FunctionSpec(name="split_text", description="split text into chunks",
                                             code="def main(inputs, outputs, params):\n    pass\n"))
    run = make_run()
    ok(S, ["skeleton", "--session", str(run), "--json", write(run, "skeleton.json", SKELETON)], capsys)
    ok(S, ["approve", "--session", str(run), "--gate", "1"], capsys)
    apply(run, capsys, [{"node": "split_words", "decision": "adapt", "catalog_id": "split_text@v1",
                         "adaptation_notes": "Also drop empty lines."},
                        {"node": "map_words", "decision": "new", "adaptation_notes": "ignored: not adapted"},
                        {"node": "reduce_counts", "decision": "new"}])
    assert state(run)["adaptation_notes"] == {"split_words": "Also drop empty lines."}
    assert all("adaptation_notes" in S.START_COPY[at] for at in ("resolve", "generate", "emit", "finalize"))


def test_the_note_is_kept_with_a_new_version_and_left_out_otherwise(make_run, capsys, tmp_path):
    run = done(make_run, tmp_path, adapted(dependencies=["pandas"]), adaptation_notes={"split": "Sort the keys."})
    p = plan(run, capsys)
    assert p["needs_description"] == [{"step": "split", "name": "split", "from": "split@v1",
                                       "description": "The split step.", "note": "Sort the keys."}]
    put(run, capsys, descriptions={"split": "Split a text into sorted chunks."})
    lines = plan(run, capsys)["lines"]
    assert lines[1:] == ["- `split` → new version `split@v2` (adapted from split@v1; changed: code, packages + pandas)",
                         '  - description: "The split step." → "Split a text into sorted chunks." (written by Claude)',
                         '  - what changed: "Sort the keys."']
    save(run, capsys)
    m = meta(tmp_path, "split", 2)
    assert m["change_note"] == "Sort the keys." and m["derived_from"] == "split@v1"
    assert spec_json(tmp_path, "split", 2)["description"] == "Split a text into sorted chunks."
    assert labels(tmp_path)["description"] == "Split a text into sorted chunks."
    # no note: no field
    run = done(make_run, tmp_path / "b", adapted())
    save(run, capsys)
    assert "change_note" not in meta(tmp_path / "b", "split", 2)


def test_an_adapted_step_under_another_name_is_a_new_function_with_its_origin(make_run, capsys, tmp_path):
    """Point 5: the step keeps its name; the catalog's split stays as it is."""
    run = done(make_run, tmp_path, adapted("plot_winter", dependencies=["matplotlib"]),
               adaptation_notes={"plot_winter": "Legend outside."})
    line = plan(run, capsys)["lines"][1]
    assert line.startswith("- `plot_winter` → new `plot_winter@v1` (adapted from split@v1; changed: code, "
                           "packages + matplotlib) · keywords:")
    save(run, capsys)
    assert meta(tmp_path, "plot_winter", 1)["derived_from"] == "split@v1"
    assert meta(tmp_path, "plot_winter", 1)["change_note"] == "Legend outside."
    assert cat(tmp_path).function_versions("split") == [1]


# ── 4. package changes, one wording ──────────────────────────────────────────

@pytest.mark.parametrize("node, stored, line", [
    (adapted(dependencies=["pandas"]), None,
     "- `split` → new version `split@v2` (adapted from split@v1; changed: code, packages + pandas)"),
    (adapted(), None, "- `split` → new version `split@v2` (adapted from split@v1; changed: code)"),
    (reused(), None, "- linked, reused unchanged (nothing to write): `split@v1`"),
    (reused(dependencies=["pandas"]), fn(dependencies=["numpy"]),
     "- `split` → new version `split@v2` (from split@v1; changed: packages + pandas − numpy)"),
], ids=["adapted-new-packages", "adapted-none", "reused-unchanged", "reused-packages-changed"])
def test_package_changes(make_run, capsys, tmp_path, node, stored, line):
    assert plan(finished(make_run, tmp_path, node, stored=stored), capsys)["lines"][1] == line


# ── 2 and 3. which description wins, and what the preview calls it ───────────

def test_the_order_user_then_hand_then_claude(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, adapted())
    path = root(tmp_path) / "functions/split/function.json"
    path.write_text(json.dumps({**labels(tmp_path), "description": "Mine, by hand."}))
    put(run, capsys, descriptions={"split": "Split a text into chunks."})
    p = plan(run, capsys)
    assert step(p)["description_from"] == "hand"
    assert p["lines"][2] == ('  - description: the catalog\'s is kept, edited by hand ("Mine, by hand."); '
                             "the text Claude wrote is in review/gate5.md")
    assert '  - not used: "Split a text into chunks." (written by Claude)' in p["detail_lines"]
    gate5(run, capsys)
    assert 'not used: "Split a text into chunks." (written by Claude)' in (run / "review" / "gate5.md").read_text()
    save(run, capsys)
    assert labels(tmp_path)["description"] == "Mine, by hand."
    assert spec_json(tmp_path, "split", 2)["description"] == "Split a text into chunks."  # the version: Claude's
    # the user's edit wins over the hand edit, and is kept by later saves
    edit(run, capsys, "description for split: Cuts text into N parts.")
    p = plan(run, capsys)
    assert step(p)["description_from"] == "user" and step(p)["status"] == "reuse"
    assert p["lines"][2] == '  - description: "Mine, by hand." → "Cuts text into N parts." (edited by you)'
    save(run, capsys)
    got = labels(tmp_path)
    assert got["description"] == "Cuts text into N parts." and got["description_written"] == "Split a text into chunks."
    later = finished(make_run, tmp_path, adapted(code=CODE + "# v3\n"), stored=None)  # another session, Claude again
    put(later, capsys, descriptions={"split": "Something else."})
    assert step(plan(later, capsys))["description_from"] == "hand"
    save(later, capsys)
    assert labels(tmp_path)["description"] == "Cuts text into N parts." and labels(tmp_path)["latest"] == 3


def test_claudes_text_never_replaces_the_users(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, adapted())
    edit(run, capsys, "description for split: Mine.")
    out = put(run, capsys, descriptions={"split": "Claude's."})
    assert out["kept_the_users_descriptions"] == ["split"] and step(out)["description_from"] == "user"


def test_written_by_claude_only_for_what_claude_wrote(make_run, capsys, tmp_path):
    """Point 3: a step not adapted (generate_text in word-count v2) has its new text "from this session"."""
    s = cat(tmp_path)
    s.save_function(fn("generate_text", description="Old text."), workflow="word-count-v1")
    run = make_run(spec=WorkflowSpec(name="word_count", entry="generate_text", nodes=[
        fn("generate_text", description="Generate the benchmark input text.", code=CODE + "# v2\n")]),
        stage="finalize", workflow_id="word-count-v2", mga={"generate_text": {"status": "passed"}}, validation={"ok": True})
    lines = plan(run, capsys)["lines"]
    assert lines[1:] == ["- `generate_text` → new version `generate_text@v2` (from the same workflow, word-count)",
                         '  - description: "Old text." → "Generate the benchmark input text." (from this session)']
    assert not any("Claude" in line for line in lines)


def test_shortened_texts_that_look_the_same(make_run, capsys, tmp_path):
    first = "Split the text into chunks of equal size for the map step."
    run = finished(make_run, tmp_path, reused(code=CODE + "# 2\n"), stored=fn(description=first + " Old details."))
    edit(run, capsys, f"description for split: {first} New details.")
    (line,) = [x for x in plan(run, capsys)["lines"] if "description:" in x]
    assert line == (f'  - description: "{first} …" → "{first} …" (edited by you) — the shortened texts look the same, '
                    "but the full texts differ: see review/gate5.md")
    detail = [x for x in plan(run, capsys)["detail_lines"] if "description:" in x]
    assert detail == [f'  - description: "{first} Old details." → "{first} New details." (edited by you)']


def test_a_long_first_sentence_is_cut():
    assert V.short("x" * 300) == "x" * 159 + "…" and V.short("One. Two.") == "One. …" and V.short("One.") == "One."


# ── 4. "Other": the edits ────────────────────────────────────────────────────

TRICKY = 'He said "don\'t" `rm -rf` $(whoami) and ${HOME} — Größe, 日本語, naïve ✓'


@pytest.mark.parametrize("stdin", [False, True], ids=["file", "stdin"])
def test_edits_read_from_a_file_or_stdin_keep_the_text_as_it_is(make_run, capsys, tmp_path, monkeypatch, stdin):
    run = fresh(make_run, tmp_path)
    before = tree(root(tmp_path))
    out = edit(run, capsys, f"description for cut: {TRICKY}\nKeywords for `cut`: Größe, tally, $(x)",
               stdin=stdin, monkeypatch=monkeypatch)
    assert out["edited"] == ["cut"]
    a = state(run)["catalog_answers"]["cut"]
    assert a["user_description"] == TRICKY
    assert a["keywords"] == ["grösse", "tally", "x"] and a["by"] == "user"
    assert tree(root(tmp_path)) == before  # an edit never saves anything
    save(run, capsys)
    assert labels(tmp_path, "cut")["description"] == TRICKY


def test_text_that_is_not_an_edit_changes_nothing(make_run, capsys, tmp_path):
    run = fresh(make_run, tmp_path)
    before = (run / "state.json").read_text()
    for text in ("Why is map a new function?", "description for cut: ok\nand also save it please", "   "):
        out = edit(run, capsys, text, code=1)
        assert out["not_an_edit"] and "nothing was changed" in out["error"] and out["lines"]
        assert (run / "state.json").read_text() == before


@pytest.mark.parametrize("text, why", [
    ("description for nope: x", "no step 'nope'"), ("description for cut:   ", "nothing after the colon"),
    ("keywords for the workflow: a", "a workflow has no keywords"),
    ("description for cut: " + "x" * 2001, "at most 2000"),
    ("keywords for cut: the, 7", "no keyword is left"),
])
def test_edits_that_cannot_be_made_change_nothing(make_run, capsys, tmp_path, text, why):
    run = fresh(make_run, tmp_path)
    before = (run / "state.json").read_text()
    out = edit(run, capsys, text, code=2)
    assert why in out["error"] and (run / "state.json").read_text() == before


def test_a_skipped_step_cannot_be_edited(make_run, capsys, tmp_path):
    run = fresh(make_run, tmp_path, status="failed")
    out = edit(run, capsys, "description for cut: x", code=2)
    assert "`cut` is not saved (not verified (stub test: failed))" in out["error"]


def test_the_plan_changes_after_an_edit(make_run, capsys, tmp_path):
    run = fresh(make_run, tmp_path)
    first = plan(run, capsys)["plan"]
    edit(run, capsys, "keywords for cut: tally, chop")
    second = plan(run, capsys)["plan"]
    assert second != first
    got, out = call(V, ["save", "--session", str(run), "--plan", first], capsys)
    assert got == 1 and "changed after the plan" in out["error"]


def test_a_linked_step_with_edits_gets_its_own_line_and_only_its_labels_change(make_run, capsys, tmp_path):
    run = finished(make_run, tmp_path, reused())
    before = tree(root(tmp_path) / "functions/split/v1")
    edit(run, capsys, "description for split: Cut a text.\nkeywords for split: cut, chop")
    p = plan(run, capsys)
    assert p["lines"][1:] == ["- `split` → linked `split@v1`, reused unchanged; its labels change",
                              '  - description: "The split step." → "Cut a text." (edited by you)',
                              "  - keywords: none → cut, chop (edited by you)"]
    out = save(run, capsys)
    assert out["saved"][0]["linked"] and not out["saved"][0]["created"]
    assert tree(root(tmp_path) / "functions/split/v1") == before
    got = labels(tmp_path)
    assert (got["description"], got["keywords"], got["description_written"]) == ("Cut a text.", ["cut", "chop"],
                                                                                "The split step.")
    assert plan(run, capsys)["lines"][1:] == ["- linked, reused unchanged (nothing to write): `split@v1`"]


def test_edits_for_other_code_are_shown_not_dropped(make_run, capsys, tmp_path):
    """Point 7."""
    run = fresh(make_run, tmp_path)
    edit(run, capsys, "description for cut: Mine.\nkeywords for cut: tally, chop")
    s = state(run)
    s["spec"]["nodes"][0]["code"] += "# revised\n"
    (run / "state.json").write_text(json.dumps(s))
    p = plan(run, capsys)
    assert p["stale"] == [{"step": "cut", "what": 'description "Mine."; keywords tally, chop'}]
    assert p["lines"][-2:] == ["Edits that no longer apply (made for code the step no longer has; make them again "
                               "if they still fit):", '- `cut`: description "Mine."; keywords tally, chop']
    assert step(p, "cut")["description_from"] == "session"  # not used
    edit(run, capsys, "description for cut: Mine again.")  # made again: it applies, and nothing is stale
    assert plan(run, capsys)["stale"] == []


# ── the workflow: description, options, refusals ─────────────────────────────

def test_the_workflows_description(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    edit(run, capsys, "description for the workflow: Count words with map and reduce.")
    w = plan(run, capsys)["workflow_line"]
    assert w.splitlines()[1] == '  - description: "Count words with map and reduce." (edited by you)'
    save(run, capsys, workflow=True)
    folder = Path(state(run)["catalog_dir"]) / "workflows/mapreduce-wordcount"
    assert json.loads((folder / "workflow.json").read_text())["description"] == "Count words with map and reduce."
    assert "Count words" not in (folder / "v1/approved.json").read_text()  # the version is as published
    # a later save without an edit keeps it: it is not a version's description
    write_state(run, catalog_workflow_answers=None)
    save(run, capsys, workflow=True)
    assert json.loads((folder / "workflow.json").read_text())["description"] == "Count words with map and reduce."


def test_a_refused_workflow_cannot_be_described_but_its_functions_can(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT, mga={"reduce": "failed"})
    p = plan(run, capsys)
    assert p["workflow"]["status"] == "refused" and p["options"] == ["Save functions only", "Don't save"]
    out = edit(run, capsys, "description for the workflow: x", code=2)
    assert "the workflow cannot be saved" in out["error"]
    edit(run, capsys, "description for map: Count words in one batch.")  # after the refusal: still fine
    assert step(plan(run, capsys), "map")["description_from"] == "user"


@pytest.mark.parametrize("statuses, options", [
    ({}, ["Save functions only", "Save functions and workflow", "Don't save"]),
    ({"reduce": "failed"}, ["Save functions only", "Don't save"]),
    ({k: "failed" for k in ("generate_text", "split", "map", "shuffle", "reduce")}, ["Don't save", "Stop here"]),
], ids=["all", "workflow-refused", "nothing"])
def test_the_options_are_what_can_be_saved(make_run, capsys, tmp_path, statuses, options):
    run = published_session(make_run, tmp_path, WORDCOUNT, mga=statuses)
    assert plan(run, capsys)["options"] == options and gate5(run, capsys)["options"] == options


# ── 6. compact, also with many functions ─────────────────────────────────────

def test_twelve_functions_counts_first_and_folded(make_run, capsys, tmp_path):
    s = cat(tmp_path)
    nodes, sources = [], {}
    for i in range(6):  # six linked
        s.save_function(fn(f"kept{i}", description=f"Kept {i}."), workflow="other-v1")
        nodes.append(fn(f"kept{i}", description=f"Kept {i}.", source="catalog", catalog_id=f"kept{i}@v1"))
        sources[f"kept{i}"] = {"name": f"kept{i}", "version": 1, **{k: s.get_function(f"kept{i}", 1)["meta"][k]
                                                                     for k in ("code_hash", "spec_hash")}}
    nodes += [fn(f"new{i}", description=f"New {i}. " + "Long detail. " * 30) for i in range(4)]
    nodes += [fn("bad1"), fn("bad2")]
    run = make_run(spec=WorkflowSpec(name="big", entry="kept0", nodes=nodes), stage="finalize", workflow_id="big-v1",
                   mga={n.name: {"status": "failed" if n.name.startswith("bad") else "passed"} for n in nodes},
                   validation={"ok": True}, catalog_sources=sources)
    lines = plan(run, capsys)["lines"]
    assert lines[0] == "Functions: 12 — 4 new, 6 linked, 2 skipped"
    assert lines[-2] == "- linked, reused unchanged (nothing to write): " + ", ".join(f"`kept{i}@v1`" for i in range(6))
    assert lines[-1] == ("- skipped: `bad1` (not verified (stub test: failed)), `bad2` (not verified (stub test: failed))")
    assert len(lines) == 1 + 4 * 2 + 2 and max(map(len, lines)) < 260
    assert '  - description: "New 0. …" (from this session)' in lines
    detail = plan(run, capsys)["detail_lines"]
    assert len(detail) == 1 + 6 + 4 * 2 + 2 and any("Long detail. Long detail." in x for x in detail)


def test_the_unchanged_case(make_run, capsys, tmp_path):
    run = published_session(make_run, tmp_path, WORDCOUNT)
    save(run, capsys, workflow=True)
    p = plan(run, capsys)
    assert p["lines"][0] == "Functions: 5 — 5 already there"
    assert all(x.endswith("(no change)") for x in p["lines"][1:])
    assert p["workflow_line"].endswith(": nothing to write")
    assert p["needs_keywords"] == [] and p["needs_description"] == [] and p["stale"] == []


# ── the instructions ─────────────────────────────────────────────────────────

def test_the_instructions():
    fin = " ".join((PLUGIN / "references/stages/finalize.md").read_text().split())
    for text in ("`needs_description`", "1 to 3 sentences", "Describe what the function does now, as if it had been written this way from the start.",
                 '"Other" never saves anything by itself', "`catalog_save.py edit --session <session> --file <that file>`",
                 "never pass the text as an argument", "**Save functions only**", "**Save functions and workflow**",
                 "the user's edit in this session", "a description edited by hand in the catalog earlier: kept",
                 "`change_note`"):
        assert text in fin, text
    assert "Save both" not in fin
    assert "First `catalog_save.py save --session <session> --plan <id>`" in fin
    assert "older layout:" not in fin and "catalog.py" not in fin.replace("catalog_save.py", "")


def test_edit_runs_from_its_header(make_run, tmp_path):
    run = fresh(make_run, tmp_path)
    p = subprocess.run(["uv", "run", "--quiet", str(PLUGIN / "scripts/catalog_save.py"), "edit", "--session", str(run)],
                       input="keywords for cut: tally, Größe".encode(), capture_output=True)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["edited"] == ["cut"]


def test_a_finished_session_with_an_old_uuid_origin_saves_and_leaves_the_old_file_alone(make_run, capsys, tmp_path):
    """Step 13, commit 11b: an old session (its step adapted from an entry of the older layout) still plans and
    saves; the step becomes a new function with its own description, marked as possibly the change request, and
    the older layout's file is neither read nor changed."""
    run = done(make_run, tmp_path / "d", adapted("cut", catalog_id=UUID, description="Sort the keys too."))
    old = root(tmp_path / "d") / "functions" / f"{UUID}.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text('{"id": "%s", "function_spec": {"name": "download_ghcn_station"}}' % UUID)
    before = old.read_bytes()
    out = save(run, capsys)
    assert [(x["name"], x["version"], x["created"]) for x in out["saved"]] == [("cut", 1, True)]
    assert meta(tmp_path / "d", "cut", 1).get("derived_from") is None  # a uuid is not a name@version origin
    assert spec_json(tmp_path / "d", "cut", 1)["description"] == "Sort the keys too."
    assert old.read_bytes() == before


def test_several_edits_pasted_on_one_line_are_split_at_each_step(make_run, capsys, tmp_path):
    """Checks on maxwell: an "Other" box joined three edits into one line, and all of it became the first step's
    description. Each "description for <step>:" / "keywords for <step>:" / "description for the workflow:" whose
    target exists starts a new edit, with or without a line break."""
    run = done(make_run, tmp_path / "d", fn("cut"))
    two = {**state(run)["spec"], "nodes": [*state(run)["spec"]["nodes"], {**state(run)["spec"]["nodes"][0], "name": "glue"}]}
    write_state(run, spec=two, mga={"cut": {"status": "reused"}, "glue": {"status": "reused"}})
    text = ("description for cut: Cut the text into lines. description for glue: Join the lines again, "
            "as in `description for x: y`. keywords for cut: cut, lines")
    out = edit(run, capsys, text)
    assert out["edited"] == ["cut", "glue"]
    a = state(run)["catalog_answers"]
    assert a["cut"]["user_description"] == "Cut the text into lines."
    assert a["glue"]["user_description"] == "Join the lines again, as in `description for x: y`."
    assert a["cut"]["keywords"] == ["cut", "lines"]
    # the same three on separate lines give the same answers
    run2 = done(make_run, tmp_path / "e", fn("cut"))
    two = {**state(run2)["spec"], "nodes": [*state(run2)["spec"]["nodes"], {**state(run2)["spec"]["nodes"][0], "name": "glue"}]}
    write_state(run2, spec=two, mga={"cut": {"status": "reused"}, "glue": {"status": "reused"}})
    edit(run2, capsys, text.replace(". description", ".\ndescription").replace(" keywords", "\nkeywords"))
    assert state(run2)["catalog_answers"] == a
