"""scripts/catalog_save.py: Gate 5 saves a session's functions to the new catalog (step 13)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import catalog
import catalog_save as V
import catalog_search
import catalog_reuse as R
import catalog_store as CS
import function_hash as H
import spec as S
from conftest import call, ok
from curate_models import CatalogEntry, FunctionSpec, IOSpec, WorkflowSpec
from test_catalog_store import tree

PLUGIN = Path(__file__).resolve().parents[1]
E2 = PLUGIN / "tests" / "fixtures" / "catalog-e2-mapreduce"
CODE = "def main(inputs, outputs, params):\n    pass\n"
KW = ["split", "text", "chunks", "batches"]


def fn(name="split", **kw) -> FunctionSpec:
    return FunctionSpec(**{"name": name, "description": f"The {name} step.", "code": CODE + f"# {name}\n",
                           "inputs": [IOSpec(name="a.txt", type="text")], "outputs": [IOSpec(name=f"{name}.csv")], **kw})


@pytest.fixture
def session(make_run):
    """session(nodes, workflow_id=..., statuses=...) -> a finished session on the test's catalog."""
    def _make(*nodes, workflow_id="word-count-v1", statuses=None, **state):
        spec = WorkflowSpec(name="word_count", entry=nodes[0].name, nodes=list(nodes))
        mga = {n.name: {"status": (statuses or {}).get(n.name, "passed")} for n in nodes}
        run = make_run(spec=spec, stage="finalize", workflow_id=workflow_id, mga=mga,
                       validation={"ok": True, "level": "faasr_py"}, **state)
        if "catalog_sources" not in state:  # what reuse recorded for a step it took from this catalog
            s = json.loads((run / "state.json").read_text())
            sources = {}
            for n in nodes:
                parsed = R.parse(n.catalog_id)
                if n.origin_kind == "catalog" and parsed and parsed[1]:
                    try:
                        sources[n.name] = R.record(CS.Store(s["catalog_dir"]).get_function(*parsed))
                    except CS.StoreError:
                        pass
            s["catalog_sources"] = sources
            (run / "state.json").write_text(json.dumps(s))
        return run
    return _make


def state(run) -> dict:
    return json.loads((run / "state.json").read_text())


def store(run) -> CS.Store:
    return CS.Store(state(run)["catalog_dir"])


def plan(run, capsys) -> dict:
    return ok(V, ["plan", "--session", str(run)], capsys)


def step(p: dict, name="split") -> dict:
    return next(i for i in p["steps"] if i["step"] == name)


def put(run, capsys, code=0, **data) -> dict:
    f = run / "work" / "catalog-save.json"
    f.write_text(json.dumps(data))
    got, out = call(V, ["set", "--session", str(run), "--json", str(f)], capsys)
    assert got == code, out
    return out


def save(run, capsys, code=0, plan_id=None) -> dict:
    got, out = call(V, ["save", "--session", str(run), "--plan", plan_id or plan(run, capsys)["plan"]], capsys)
    assert got == code, out
    return out


def labels(run, name="split") -> dict:
    return json.loads((store(run).root / "functions" / name / "function.json").read_text())


# ── the save rules ───────────────────────────────────────────────────────────

def test_a_new_function(session, capsys):
    run = session(fn(dependencies=["pandas"]))
    assert plan(run, capsys)["needs_keywords"] == ["split"]
    out = put(run, capsys, keywords={"split": KW})
    assert out["lines"] == ["Functions: 1 — 1 new", "- `split` → new `split@v1` · keywords: split, text, chunks, batches",
                            '  - description: "The split step." (from this session)']
    assert not store(run).root.exists()  # plan and set write nothing to the catalog
    assert save(run, capsys)["saved"] == [
        {"step": "split", "name": "split", "version": 1, "created": True, "labels_changed": False}]
    got = store(run).get_function("split")
    assert got["code"] == fn().code and got["meta"]["workflow"] == "word-count-v1" and got["meta"]["packages"] == ["pandas"]
    assert labels(run) == {"name": "split", "description": "The split step.", "keywords": KW, "latest": 1}
    assert sorted(p.name for p in (store(run).root / "functions/split/v1").iterdir()) == ["main.py", "meta.json", "spec.json"]


def test_an_identical_save_changes_nothing(session, capsys):
    run = session(fn())
    put(run, capsys, keywords={"split": KW})
    save(run, capsys)
    before = tree(store(run).root)
    for again in (run, session(fn(), workflow_id="word-count-v2"), session(fn(), workflow_id="genome-v1")):
        p = plan(again, capsys)  # the same code and interface: the same function, whatever workflow it is from
        assert p["lines"] == ["Functions: 1 — 1 already there", "- `split` → already there as `split@v1` (no change)"]
        assert p["needs_keywords"] == []
        assert save(again, capsys)["saved"][0]["created"] is False
        assert tree(store(run).root) == before


@pytest.mark.parametrize("change", [
    {"code": CODE + "# other\n"}, {"dependencies": ["numpy"]}, {"secrets": ["API_KEY"]}, {"rank": 3},
    {"inputs": [IOSpec(name="a.txt", type="csv")]}], ids=["code", "packages", "secrets", "ranked", "input-type"])
def test_changed_code_or_interface_is_the_next_version(session, capsys, change):
    run = session(fn())
    save(run, capsys)
    v1 = tree(store(run).root / "functions/split/v1")
    new = session(fn(**change), workflow_id="word-count-v2")
    assert plan(new, capsys)["lines"][1:] == ["- `split` → new version `split@v2` (from the same workflow, word-count)"]
    assert save(new, capsys)["saved"] == [
        {"step": "split", "name": "split", "version": 2, "created": True, "labels_changed": False}]
    assert tree(store(run).root / "functions/split/v1") == v1 and labels(run)["latest"] == 2


def test_an_older_identical_version_is_reused(session, capsys):
    first = session(fn())
    save(first, capsys)
    save(session(fn(code=CODE + "# 2\n", description="Second.")), capsys)
    before = tree(store(first).root)
    back = session(fn(description="Words of its own."))
    assert plan(back, capsys)["lines"][1:] == ["- `split` → already there as `split@v1` (no change)",
                                               '  - description: the catalog\'s is kept: it is the latest version\'s ("Second.")']
    save(back, capsys)
    assert tree(store(first).root) == before and state(back)["catalog_functions"]["split"]["version"] == 1


def test_only_labels_changed(session, capsys):
    """No new version; every change is listed before it is made."""
    run = session(fn())
    put(run, capsys, keywords={"split": KW})
    save(run, capsys)
    v1 = tree(store(run).root / "functions/split/v1")
    new = session(fn(description="Cut a text\ninto parts."))
    out = put(new, capsys, user_keywords={"split": ["cut", "parts"]})
    assert out["lines"][1:] == ["- `split` → already there as `split@v1` (its labels change)",
                                '  - description: "The split step." → "Cut a text into parts." (from this session)',
                                "  - keywords: split, text, chunks, batches → cut, parts (edited by you)"]
    assert labels(run)["description"] == "The split step."
    assert save(new, capsys)["saved"] == [
        {"step": "split", "name": "split", "version": 1, "created": False, "labels_changed": True}]
    assert (labels(run)["description"], labels(run)["keywords"]) == ("Cut a text\ninto parts.", ["cut", "parts"])
    assert tree(store(run).root / "functions/split/v1") == v1
    assert plan(new, capsys)["lines"][1:] == ["- `split` → already there as `split@v1` (no change)"]
    # a description a save wrote is not taken for one edited by hand
    third = session(fn(description="Third.", code=CODE + "# 3\n"))
    assert '  - description: "Cut a text into parts." → "Third." (from this session)' in plan(third, capsys)["lines"]
    save(third, capsys)
    assert labels(run) == {"name": "split", "description": "Third.", "keywords": ["cut", "parts"], "latest": 2}


def test_labels_edited_by_hand_are_kept(session, capsys):
    run = session(fn())
    save(run, capsys)
    path = store(run).root / "functions/split/function.json"
    path.write_text(json.dumps({**labels(run), "description": "Mine.", "keywords": ["mine"], "note": "x"}))
    before = tree(store(run).root)
    same = session(fn(description="Not mine."))
    put(same, capsys, keywords={"split": KW})  # proposed, though there are some
    assert plan(same, capsys)["lines"][1:] == ["- `split` → already there as `split@v1` (no change)",
                                               '  - description: the catalog\'s is kept, edited by hand ("Mine.")']
    save(same, capsys)
    assert tree(store(run).root) == before
    for i in (2, 3):  # also over new versions
        new = session(fn(description="Not mine.", code=CODE + f"# {i}\n"))
        assert plan(new, capsys)["lines"][2:] == ['  - description: the catalog\'s is kept, edited by hand ("Mine.")']
        save(new, capsys)
        assert labels(run) == {"name": "split", "description": "Mine.", "keywords": ["mine"], "latest": i, "note": "x"}


@pytest.mark.parametrize("node, status, reason", [
    (fn(code=None), "passed", "no code"),
    (fn(), "failed", "not verified (stub test: failed)"),
    (fn(), "external_only", "not verified (stub test: external_only)"),
    (fn(), "reused_failed", "not verified (stub test: reused_failed)"),
    (fn(), None, "not verified (stub test: not run)"),
    (fn(code="def split(folder, input1, output1):\n    faasr_get_file()\n"), "passed", "not a plain function (older FaaSr style)"),
], ids=["no-code", "failed", "external-only", "reused-failed", "not-run", "faasr-style"])
def test_what_is_skipped(session, capsys, node, status, reason):
    run = session(node, fn("other"), statuses={"split": status})
    p = plan(run, capsys)
    assert p["lines"][0] == "Functions: 2 — 1 new, 1 skipped" and p["lines"][-1] == f"- skipped: `split` ({reason})"
    assert p["needs_keywords"] == ["other"]
    out = save(run, capsys)
    assert out["skipped"] == [{"step": "split", "reason": reason}] and store(run).function_names() == ["other"]
    assert list(state(run)["catalog_functions"]) == ["other"]


def test_a_cached_function_is_saved(session, capsys):
    run = session(fn(source="cached", origin_kind="cache", origin_name="split"), statuses={"split": "reused"})
    assert save(run, capsys)["saved"][0]["created"]


# ── the same name ────────────────────────────────────────────────────────────

def other(**kw) -> FunctionSpec:
    return fn(**{"code": CODE + "# reads\n", "description": "Splits reads by barcode.", **kw})


@pytest.mark.parametrize("node, workflow_id, why", [
    (other(source="adapt", origin_kind="catalog", origin_name="split", catalog_id="split@v1"), "genome-v1",
     "adapted from split@v1; changed: code"),
    (other(), "word-count-v7", "from the same workflow, word-count"),
    (fn(dependencies=["numpy"]), "genome-v1", "the same code with another interface"),
])
def test_the_same_function_is_the_next_version_without_a_question(session, capsys, node, workflow_id, why):
    save(session(fn()), capsys)
    p = plan(session(node, workflow_id=workflow_id), capsys)
    assert step(p)["status"] == "save" and step(p)["version"] == 2 and step(p)["reason"] == why and not p["questions"]


@pytest.mark.parametrize("node, workflow_id", [
    (other(), "genome-v1"), (other(), None), (other(), "word-count-2-v1"),
    (other(source="adapt", origin_kind="catalog", origin_name="cut", catalog_id="cut@v1"), "genome-v1"),
    # an entry of the older layout is not the catalog function with this name (step 13, commit 5, Q2)
    (other(source="adapt", origin_kind="catalog", origin_name="split",
           catalog_id="6b447849-0000-4000-8000-000000000000"), "genome-v1"),
    (other(source="adapt", origin_kind="cache", origin_name="split"), "genome-v1")])
def test_another_function_with_the_name_is_a_question(session, capsys, node, workflow_id):
    first = session(fn())
    save(first, capsys)
    before = tree(store(first).root)
    run = session(node, fn("fine"), workflow_id=workflow_id)
    p = plan(run, capsys)
    (q,) = p["questions"]
    assert q["step"] == "split" and q["question"] == (
        '`split` is already in the catalog (v1, from word-count-v1: "The split step."). This one is from '
        f'{workflow_id or "this session"}: "Splits reads by barcode.". What should happen?')
    assert [o["label"] for o in q["options"]] == ["Save as `split@v2`", "Save under another name", "Don't save it"]
    assert "**needs your answer:**" in p["lines"][1]
    out = save(run, capsys, code=1)
    assert "a question is open" in out["error"] and tree(store(first).root) == before  # also not the step without one


def test_the_three_answers(session, capsys):
    first = session(fn())
    save(first, capsys)
    run = session(other(), workflow_id="genome-v1")
    put(run, capsys, answers={"split": "skip"})
    assert plan(run, capsys)["lines"] == ["Functions: 1 — 1 skipped", "- skipped: `split` (you chose not to save it)"]
    put(run, capsys, answers={"split": "new_version"})
    assert plan(run, capsys)["lines"][1] == "- `split` → new version `split@v2` (as you chose)"
    put(run, capsys, answers={"split": {"name": "split_reads"}})
    p = plan(run, capsys)
    assert p["lines"][1] == "- `split` → new `split_reads@v1` (the step stays `split`) · keywords: split, reads " \
        "(made from its name and packages: none were proposed)"
    save(run, capsys)
    assert store(run).function_names() == ["split", "split_reads"] and store(run).function_versions("split") == [1]
    assert labels(run, "split_reads")["name"] == "split_reads"
    # both names stay in the session, with what commit 6 needs to link to the version
    assert state(run)["catalog_functions"] == {"split": {"name": "split_reads", "version": 1,
                                                         "code_hash": H.code_hash(other().code),
                                                         "spec_hash": H.spec_hash(other())}}
    assert state(run)["spec"]["nodes"][0]["name"] == "split"
    assert plan(run, capsys)["lines"][1] == \
        "- `split` → already there as `split_reads@v1` (the step stays `split`) (no change)"


def test_the_other_name_is_taken_too(session, capsys):
    save(session(fn(), fn("cut")), capsys)
    run = session(other(), workflow_id="genome-v1")
    put(run, capsys, answers={"split": "new_version"})
    p = put(run, capsys, answers={"split": {"name": "cut"}})  # the earlier "new version" was about `split`
    assert p["questions"][0]["question"].startswith("`cut` is already in the catalog")
    p = put(run, capsys, answers={"split": "new_version"})
    assert p["lines"][1] == "- `split` → new version `cut@v2` (the step stays `split`) (as you chose)"


def test_two_steps_with_one_name(session, capsys):
    run = session(fn("a1"), fn("b1"))
    p = put(run, capsys, answers={"b1": {"name": "a1"}})
    assert "The step `a1` is already being saved as `a1`" in p["questions"][0]["question"]


@pytest.mark.parametrize("there", [False, True])
def test_a_name_with_capitals(session, capsys, there):
    if there:
        save(session(fn()), capsys)
    run = session(fn("Split", code=fn().code + "# 2\n"))
    q = plan(run, capsys)["questions"][0]
    assert "only lower-case names" in q["question"] and q["options"][0]["answer"] == {"name": "split"}
    p = put(run, capsys, answers={"Split": q["options"][0]["answer"]})
    assert step(p, "Split")["version"] == (2 if there else 1)
    save(run, capsys)
    assert [x.name for x in (store(run).root / "functions").iterdir()] == ["split"]


def test_an_answer_counts_only_for_the_code_it_was_about(session, capsys):
    save(session(fn()), capsys)
    run = session(other(), workflow_id="genome-v1")
    put(run, capsys, answers={"split": "new_version"}, keywords={"split": KW})
    s = state(run)
    s["spec"]["nodes"][0]["code"] += "# revised\n"
    (run / "state.json").write_text(json.dumps(s))
    assert plan(run, capsys)["questions"]


@pytest.mark.parametrize("data, why", [
    ({"answers": {"split": "yes"}}, "an answer is"), ({"answers": {"nope": "skip"}}, "no such step: nope"),
    ({"answers": {"split": {"name": "Bad Name"}}}, "lower-case"), ({"answer": {}}, "not answer"), ([], "must be an object"),
    ({"keywords": ["a"]}, "must each be an object"), ({"keywords": {"split": "a b c d"}}, "a list of words"),
    ({"keywords": {"split": ["one", "two", "the", "7"]}}, "4 to 10 keywords"),
    ({"keywords": {"split": [f"w{i}" for i in range(11)]}}, "are 11"), ({"user_keywords": {"split": ["the", "3"]}}, "no keyword is left"),
])
def test_bad_answers_change_nothing(session, capsys, data, why):
    run = session(fn())
    before = (run / "state.json").read_text()
    f = run / "work" / "a.json"
    f.write_text(json.dumps(data))
    code, out = call(V, ["set", "--session", str(run), "--json", str(f)], capsys)
    assert code == 2 and why in out["error"] and (run / "state.json").read_text() == before


# ── keywords ─────────────────────────────────────────────────────────────────

def test_cleaning():
    assert V.clean_keywords(["Count", "counts,", "count", "the", "2025", "key-value", "Größe", "x2"]) == \
        ["count", "counts", "key", "value", "grösse", "x2"]


def test_the_fallback(session, capsys):
    run = session(fn("split_the_text", dependencies=["scikit-learn"]))
    assert plan(run, capsys)["lines"][1] == "- `split_the_text` → new `split_the_text@v1` · keywords: split, text, " \
        "scikit, learn (made from its name and packages: none were proposed)"
    save(run, capsys)
    assert labels(run, "split_the_text")["keywords"] == ["split", "text", "scikit", "learn"]


def test_the_users_keywords_win(session, capsys):
    run = session(fn())
    put(run, capsys, keywords={"split": KW}, user_keywords={"split": ["Tally", "cut"]})
    out = put(run, capsys, keywords={"split": KW})
    assert out["kept_the_users_keywords"] == ["split"] and out["lines"][1] == "- `split` → new `split@v1` · keywords: tally, cut"
    save(run, capsys)
    assert labels(run)["keywords"] == ["tally", "cut"]


KEYWORDS = {"generate_text": "generate random text words sample synthetic test input vocabulary",
            "split": "split divide text file chunks batches shards partition",
            "map": "map count counts word words occurrences frequency parallel",
            "shuffle": "shuffle group regroup key keys partition sort",
            "reduce": "reduce sum total totals combine merge aggregate"}


def e2_session(session):
    (wf,) = catalog.Catalog(E2).workflows.values()
    return session(*wf.workflow_spec.nodes, workflow_id="mapreduce-v1")


def test_the_search_targets_on_the_word_count_catalog(session, capsys):
    run = e2_session(session)
    put(run, capsys, keywords={k: v.split() for k, v in KEYWORDS.items()})
    save(run, capsys)
    for mode in catalog_search.MODES:
        def found(query):
            return [h["name"] for h in catalog_search.search(store(run), query, mode=mode)]
        assert found("group by key before reducing")[0] == "shuffle" and "map" in found("count words in parallel")
        assert found("combine word counts from all shards into totals")[0] == "reduce"
        for n in state(run)["spec"]["nodes"]:  # reuse's own query; keywords alone do not always put it first
            hits = found(catalog.node_query(FunctionSpec(**n)))
            assert hits[0] == n["name"] if mode == "wide" else n["name"] in hits


# ── the folder ───────────────────────────────────────────────────────────────

def test_a_folder_with_only_the_older_layout(session, capsys):
    run = session(fn())
    root = store(run).root
    shutil.copytree(E2, root)
    old = tree(root)
    plan(run, capsys)
    assert tree(root) == old  # no marker yet
    save(run, capsys)
    now = tree(root)
    assert {k: now.get(k) for k in old} == old and json.loads((root / CS.MARKER).read_text())["format"] == 2
    assert store(run).function_names() == ["split"]  # the older `split` is not the one in the way
    assert len(catalog.Catalog(root).functions) == 5


def test_the_sessions_folder_is_used_whatever_is_set_now(session, capsys, monkeypatch, tmp_path):
    run = session(fn())
    monkeypatch.setenv("CURATE_CATALOG_DIR", str(tmp_path / "elsewhere"))
    assert plan(run, capsys)["catalog_dir"] == state(run)["catalog_dir"] == save(run, capsys)["catalog_dir"]
    assert not (tmp_path / "elsewhere").exists()


def test_the_older_save_is_as_before(session, capsys):
    """Before or after the new one, it stores the same entries."""
    def entries(run):
        ok(catalog, ["save-functions", "--session", str(run), "--only-verified"], capsys)
        got = [e.model_dump(exclude={"id"}) for e in catalog.Catalog(store(run).root).functions.values()]
        shutil.rmtree(store(run).root)
        return got
    run = session(fn())
    alone = entries(run)
    save(run, capsys)
    assert entries(run) == alone and [CatalogEntry(**e).function_spec.name for e in alone] == ["split"]


# ── failures ─────────────────────────────────────────────────────────────────

def test_a_changed_catalog_needs_a_new_plan(session, capsys):
    run = session(fn())
    shown = plan(run, capsys)["plan"]
    save(session(fn(code=CODE + "# theirs\n")), capsys)
    before = tree(store(run).root)
    out = save(run, capsys, code=1, plan_id=shown)
    assert "changed after the plan" in out["error"] and out["plan"] != shown and tree(store(run).root) == before
    assert save(run, capsys, plan_id=out["plan"])["saved"][0]["version"] == 2


def test_labels_edited_after_the_plan_need_a_new_one(session, capsys):
    save(session(fn()), capsys)
    run = session(fn(description="New."))
    shown = plan(run, capsys)["plan"]
    path = store(run).root / "functions/split/function.json"
    path.write_text(json.dumps({**labels(run), "description": "Mine."}))
    save(run, capsys, code=1, plan_id=shown)
    assert labels(run)["description"] == "Mine."


def test_a_change_between_the_last_look_and_the_lock(session, capsys, monkeypatch):
    """Another session gets the lock first: that function is refused, the others are saved."""
    run, p = session(fn(), fn("cut")), None
    p = plan(run, capsys)["plan"]
    real, done = CS.Store.save_function, []

    def late(self, f, **kw):
        if not done:
            done.append(real(self, fn(code=CODE + "# theirs\n")))
        return real(self, f, **kw)
    monkeypatch.setattr(CS.Store, "save_function", late)
    out = save(run, capsys, code=1, plan_id=p)
    assert out["failed"] == [{"step": "split", "reason": "function split was changed in the catalog meanwhile"}]
    assert [x["step"] for x in out["saved"]] == ["cut"] and store(run).function_versions("split") == [1]
    assert list(state(run)["catalog_functions"]) == ["cut"]


def test_the_lock_is_held(session, capsys, monkeypatch):
    run = session(fn(), fn("cut"))
    save(session(fn("first")), capsys)
    before = tree(store(run).root)
    monkeypatch.setenv(CS.LOCK_TIMEOUT_ENV, "0.1")
    with CS.Store(store(run).root).lock():
        before = tree(store(run).root)
        out = save(run, capsys, code=1)
        assert tree(store(run).root) == before
    assert "stopped: the catalog is busy" in out["error"] and out["saved"] == [] and out["not_tried"] == ["split", "cut"]
    assert len(save(run, capsys)["saved"]) == 2  # the same save again


def test_stopped_half_way(session, capsys, monkeypatch):
    run = session(fn("a1"), fn("b1"), fn("c1"))
    real = CS.Store.publish

    def full(self, dest, files):
        if "b1" in str(dest):
            raise OSError(28, "No space left on device")
        return real(self, dest, files)
    with monkeypatch.context() as m:
        m.setattr(CS.Store, "publish", full)
        out = save(run, capsys, code=1)
    assert "No space left" in out["error"] and [x["step"] for x in out["saved"]] == ["a1"] and out["not_tried"] == ["b1", "c1"]
    assert store(run).function_names() == ["a1"] and list(state(run)["catalog_functions"]) == ["a1"]
    again = save(run, capsys)
    assert [(x["step"], x["created"]) for x in again["saved"]] == [("a1", False), ("b1", True), ("c1", True)]
    assert list(state(run)["catalog_functions"]) == ["a1", "b1", "c1"]


def damage(run, version: int, file="main.py"):
    f = store(run).root / f"functions/split/v{version}" / file
    f.chmod(0o644)
    f.write_text("{")


def test_a_damaged_identical_version_is_refused_and_the_others_saved(session, capsys):
    run = session(fn(), fn("cut"))
    save(session(fn()), capsys)
    damage(run, 1)
    p = plan(run, capsys)
    assert "**cannot be saved:** function split@v1 was changed after it was saved" in p["lines"][1]
    out = save(run, capsys, code=1)
    assert [x["step"] for x in out["failed"]] == ["split"] and [x["step"] for x in out["saved"]] == ["cut"]


def test_a_damaged_older_version(session, capsys):
    """New code is still the next version; if nothing says what the function was, that is a question."""
    save(session(fn()), capsys)
    run = session(fn(code=CODE + "# 2\n"))
    damage(run, 1)
    q = plan(run, capsys)["questions"][0]
    assert "(its versions cannot be read)" in q["question"]
    put(run, capsys, answers={"split": "new_version"})
    assert save(run, capsys)["saved"][0]["version"] == 2


@pytest.mark.parametrize("what", ["labels", "packages"])
def test_a_function_that_cannot_be_saved(session, capsys, what):
    save(session(fn()), capsys)
    run = session(fn(dependencies=["numpy==1.26"] if what == "packages" else []), fn("cut"))
    if what == "labels":
        (store(run).root / "functions/split/function.json").write_text("{broken")
    p = plan(run, capsys)
    assert step(p)["status"] == "refused" and ("function.json cannot be read" if what == "labels" else "numpy==1.26") in p["lines"][1]
    assert [x["step"] for x in save(run, capsys, code=1)["saved"]] == ["cut"]


def test_a_newer_catalog(session, capsys):
    run = session(fn())
    store(run).init()
    (store(run).root / CS.MARKER).write_text('{"format": 3}')
    for argv in (["plan"], ["save", "--plan", "x"]):
        code, out = call(V, [argv[0], "--session", str(run), *argv[1:]], capsys)
        assert code == 2 and "format 3" in out["error"]
    md = ok(S, ["show", "--session", str(run), "--gate", "5"], capsys)["markdown"]
    assert "Functions in the catalog: could not preview" in md and "The older catalog layout is still written" in md


def test_what_the_older_save_refuses_is_refused(session, capsys):
    run = session(fn(), deploy_choice="yes", deploy={"x": 1}, monitor={"result": "failure"})
    p = plan(run, capsys)["plan"]
    code, out = call(V, ["save", "--session", str(run), "--plan", p], capsys)
    assert code == 2 and "has not been confirmed to work" in out["error"] and not store(run).root.exists()
    s = state(run)
    (run / "state.json").write_text(json.dumps({**s, "kind": "execution"}))
    code, out = call(V, ["plan", "--session", str(run)], capsys)
    assert code == 2 and "saved by the session that approved it" in out["error"]


# ── Gate 5 and the instructions ──────────────────────────────────────────────

def test_gate_5_shows_the_plan_and_the_save_does_it(session, capsys):
    run = session(fn(), fn("cut", source="catalog"), fn("bad"), statuses={"bad": "failed"})
    put(run, capsys, keywords={"split": KW})
    md = ok(S, ["show", "--session", str(run), "--gate", "5"], capsys)["markdown"]
    p = plan(run, capsys)
    assert "\n".join(p["lines"]) in md and not store(run).root.exists()
    shown = re.search(r"Plan `([0-9a-f]{8})`", md).group(1)
    out = save(run, capsys, plan_id=shown)
    assert [(x["name"], x["version"]) for x in out["saved"]] == [(i["name"], i["version"]) for i in p["steps"] if i["status"] == "save"]


def test_the_instructions():
    fin = " ".join((PLUGIN / "references/stages/finalize.md").read_text().split())
    for text in ("`catalog_save.py plan --session <session>`", "`catalog_save.py set --session <session> --json <that file>`",
                 "`catalog_save.py save --session <session> --plan <id>`", "4 to 10 keywords", "someone would search for this function by",
                 "different forms where people use both (`count`, `counts`)", "not words that only describe its input data",
                 "Never choose an answer yourself", "`catalog_save.py edit --session <session> --file <that file>`"):
        assert text in fin, text
    assert fin.index("`needs_keywords`") < fin.index("`spec.py show --session <session> --gate 5`") < fin.index("catalog_save.py save")


def test_the_script_runs_from_its_header(session):
    run = session(fn())
    p = subprocess.run(["uv", "run", "--quiet", str(PLUGIN / "scripts/catalog_save.py"), "plan", "--session", str(run)],
                       capture_output=True, text=True)
    assert p.returncode == 0 and json.loads(p.stdout)["steps"][0]["version"] == 1, p.stderr
