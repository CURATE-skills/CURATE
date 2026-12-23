"""Every gate shows its full content (and saves it to review/gate<N>.md) before it asks."""
import json
from pathlib import Path

import pytest

import spec as S
from conftest import ok
from test_spec import seeded_catalog  # noqa: F401  (fixture)
from curate_models import FunctionSpec, WorkflowSpec

ROOT = Path(__file__).resolve().parents[1]


def weather():
    return WorkflowSpec(
        name="weather", description="compare winter weather", entry="download",
        nodes=[FunctionSpec(name="download", description="Download the station CSV.",
                            code="def main(inputs, outputs, params):\n    return 'csv'\n",
                            dependencies=["requests"]),
               FunctionSpec(name="process", rank=3, description="One variable per rank.",
                            code="def main(inputs, outputs, params):\n    pass  # process\n"),
               FunctionSpec(name="plot", description="Plot three panels.", source="catalog",
                            origin_kind="catalog", origin_name="plot0",
                            code="def main(inputs, outputs, params):\n    pass  # plot\n")],
        edges=[{"from_node": "download", "to_node": "process"}, {"from_node": "process", "to_node": "plot"}])


def show(run, gate, capsys):
    return ok(S, ["show", "--session", str(run), "--gate", str(gate)], capsys)


def test_gate1_shows_one_block_per_step_in_order(make_run, capsys):
    run = make_run(skeleton_draft={"spec": json.loads(weather().model_dump_json())})
    md = show(run, 1, capsys)["markdown"]
    blocks = md.split("```text\n")[1].split("\n```")[0].split("\n\n")
    assert [b.splitlines() for b in blocks] == [
        ["1. download", "   Download the station CSV."],
        ["2. process  · 3 ranks", "   One variable per rank."],
        ["3. plot", "   Plot three panels."]]
    assert "| # |" not in md  # no wide table


def test_gate2_shows_one_block_per_function(make_run, capsys):
    run = make_run(spec=weather())
    md = show(run, 2, capsys)["markdown"]
    blocks = md.split("```text\n")[1].split("\n```")[0]
    assert blocks.split("\n\n")[0].splitlines() == [
        "download  [new]", "  in:  —", "  out: —", "  packages: requests · secrets: —"]
    assert "process  [new] · 3 ranks" in blocks and "plot  [catalog] ← [catalog] plot0" in blocks
    assert "| Function |" not in md  # no wide table: it wraps in a terminal


def test_gate3_is_short_per_function_and_full_code_is_on_request(make_run, capsys):
    run = make_run(spec=weather(), mga={"download": {"status": "passed", "attempts": 1},
                                        "process": {"status": "failed", "attempts": 2,
                                                    "last_output_tail": "=== rank 1/3 ===\nline a\nline b\nValueError: rank out of range\n"},
                                        "plot": {"status": "reused"}})
    out = show(run, 3, capsys)
    md = out["markdown"]
    blocks = md.split("```text\n")[1].split("\n```")[0].split("\n\n")
    run_rel = __import__("os").path.relpath(run, json.loads((run / "state.json").read_text())["project_dir"])
    assert blocks[0].splitlines() == [
        "download  [new] · stub test: passed", "  Download the station CSV.", "  in:  —", "  out: —",
        f"  code: 2 lines · {run_rel}/functions/download/download.py", "  assumptions made while coding: none"]
    assert blocks[1].splitlines()[0] == "process  [new] · 3 ranks · stub test: failed (2 attempts)"
    assert "  last test lines:\n    line a\n    line b\n    ValueError: rank out of range" in blocks[1]
    assert "  kept (not regenerated)" in blocks[2] and "stub test: passed (not regenerated)" in blocks[2]
    assert "def main(" not in md and "```python" not in md  # no code in the default display
    assert "**Show the full code**" in md and out["options"] == ["Approve", "Show the full code", "Stop here"]
    full = ok(S, ["show", "--session", str(run), "--gate", "3", "--full"], capsys)
    main = "def main(inputs, outputs, params):\n"
    for body in (main + "    return 'csv'", main + "    pass  # process", main + "    pass  # plot"):
        assert f"```python\n{body}\n```" in full["markdown"]
    assert full["markdown"].endswith(out["marker"])
    review = (run / "review" / "gate3.md").read_text()
    assert review.startswith(md) and main + "    return 'csv'" in review  # full code kept on file
    code, err = __import__("conftest").call(S, ["show", "--session", str(run), "--gate", "2", "--full"], capsys)
    assert code == 2 and "only for Gate 3" in err["error"]


def test_gate4_shows_the_workflow_and_every_file_in_the_draft(make_run, capsys, tmp_path):
    draft = tmp_path / "draft"
    (draft / "functions").mkdir(parents=True)
    for f, text in {"workflow.yml": "{}", "functions/download.py": "x", "inputs.yml": "r",
                    "functions/.DS_Store": "junk"}.items():
        (draft / f).write_text(text)
    run = make_run(spec=weather(), draft_dir=str(draft), validation={"ok": True, "level": "faasr_py"})
    md = show(run, 4, capsys)["markdown"]
    assert "**weather** — compare winter weather" in md
    blocks = md.split("```text\n")[1].split("\n```")[0].split("\n\n")
    assert blocks[1].splitlines() == ["2. process  [new] · 3 ranks", "   One variable per rank.", "   in:  —", "   out: —"]
    assert "Files in the workflow draft" not in md  # Gate 4 shows no file lists; the review file has them
    full = (run / "review" / "gate4.md").read_text()
    files = full.split("Files in the workflow draft (what Gate 4 approves):")[1].split("\n\n")[0].strip().splitlines()
    assert files == ["- `functions/download.py` (1 bytes)", "- `inputs.yml` (1 bytes)", "- `workflow.yml` (2 bytes)"]


def test_gate5_shows_the_run_summary_and_what_would_be_saved(make_run, capsys):
    run = make_run(spec=weather(), stage="finalize", validation={"ok": True, "level": "faasr_py"},
                   mga={"download": {"status": "passed"}, "process": {"status": "failed"},
                        "plot": {"status": "reused"}})
    out = show(run, 5, capsys)
    md = out["markdown"]
    assert md.startswith("## Run summary — weather") and "### What would be saved" in md
    assert "Functions: 3 — 2 new, 1 skipped" in md and "- skipped: `process` (not verified (stub test: failed))" in md
    assert "- `download` → new `download@v1` · keywords: download, requests" in md
    assert "Workflow: none to save: no published version to store (Gate 4 approval publishes it)" in md
    assert "The older catalog layout is still written beside this one until it is removed." in md
    assert out["header"] == "Gate 5" and out["question"] == "Save to the catalog?"
    assert out["options"] == ["Save functions only", "Don't save"]  # no published version: no workflow to save
    assert not list((Path(json.loads((run / "state.json").read_text())["catalog_dir"])).rglob("*.json"))  # dry run


@pytest.mark.parametrize("gate", [1, 2, 3, 4, 5])
def test_show_saves_the_same_content_to_the_runs_review_folder(make_run, capsys, gate):
    run = make_run(skeleton_draft={"spec": json.loads(weather().model_dump_json())}, spec=weather(),
                   stage="finalize", validation={"ok": True, "level": "faasr_py"}, bundle_dir="/b")
    out = show(run, gate, capsys)
    review = run / "review" / f"gate{gate}.md"
    if gate == 4:  # the review file is the detailed Gate 4: the same start, then the full lists
        body, marker = out["markdown"].rsplit("\n\n", 1)
        text = review.read_text()
        assert text.startswith(body + "\n\n## Full details") and text.endswith(marker + "\n")
    elif gate == 5:  # the detailed Gate 5: the same summary, then every step and text in full
        summary = out["markdown"].split("### What would be saved")[0]
        text = review.read_text()
        assert text.startswith(summary) and "the save stops and shows a new plan" in text
        assert text.endswith(out["marker"] + "\n")
    else:
        assert review.read_text().startswith(out["markdown"]) and out["review_file"] == str(review)
    if gate not in (3, 4, 5):
        assert review.read_text() == out["markdown"] + "\n"
    assert out["review_line"] == f"Full review: {review}"


def test_gate4_gives_current_deploy_advice(make_run, capsys, tmp_path):
    md = show(make_run(spec=weather(), validation={"ok": True, "level": "faasr_py"}), 4, capsys)["markdown"]
    assert "Placeholders are filled from your settings at deploy; run `/curate-skills:curate-doctor --deploy --online` " \
           "if you haven't." in md and "before deploying" not in md


def test_every_gate_prints_the_content_then_asks():
    gates = " ".join((ROOT / "references" / "gates.md").read_text().split())
    assert "then its `review_line`** (`Full review: <path>`" in gates
    assert "**Print the content first, then ask — never ask before printing it**" in gates
    for stage in ("skeleton", "resolve", "generate", "emit", "finalize"):
        text = " ".join((ROOT / "references" / "stages" / f"{stage}.md").read_text().split())
        assert "`spec.py show --session <session> --gate" in text, stage
        assert "review_line" in text and "never ask before printing it" in text, stage
    fin = " ".join((ROOT / "references" / "stages" / "finalize.md").read_text().split())
    assert fin.index("`spec.py show --session <session> --gate 5`") < fin.index("**Gate 5 — ask**")


# ── assumptions: resolve records them (Gate 2), curate-mga reports more (Gate 3) ──

WINDOW = '"extend that window by 30 days" -> 30 days added after the end date, baseline only'
UNITS = "precipitation units -> tenths of mm in the data, converted to mm"


def test_merge_resolved_requires_the_assumptions_list(make_run, capsys, seeded_catalog, monkeypatch):
    import test_spec as T
    saved = dict(T.RESOLVED)
    monkeypatch.setattr(T, "RESOLVED", {k: v for k, v in saved.items() if k != "assumptions"})
    run, (code, out) = T.resolved_run(make_run, capsys, seeded_catalog)
    assert code == 2 and 'needs "assumptions": {"affects_results"' in out["error"] and "[] if there are none" in out["error"]
    monkeypatch.setattr(T, "RESOLVED", {**saved, "assumptions": ["  leap days ->  29 Feb dropped "]})
    run, (code, out) = T.resolved_run(make_run, capsys, seeded_catalog)
    assert code == 0, out
    assert json.loads((run / "state.json").read_text())["spec"]["assumptions"] == ["leap days -> 29 Feb dropped"]
    monkeypatch.setattr(T, "RESOLVED", {**saved, "assumptions": []})  # empty is fine; the field is required
    run, (code, out) = T.resolved_run(make_run, capsys, seeded_catalog)
    assert code == 0, out
    grouped = {"affects_results": [WINDOW], "presentation": ["panel layout -> stacked"]}
    monkeypatch.setattr(T, "RESOLVED", {**saved, "assumptions": grouped})
    run, (code, out) = T.resolved_run(make_run, capsys, seeded_catalog)
    sp = json.loads((run / "state.json").read_text())["spec"]
    assert code == 0 and sp["assumptions"] == [WINDOW] and sp["presentation_assumptions"] == ["panel layout -> stacked"]
    monkeypatch.setattr(T, "RESOLVED", {**saved, "assumptions": {"other": ["x"]}})
    run, (code, out) = T.resolved_run(make_run, capsys, seeded_catalog)
    assert code == 2


LAYOUT = "panel layout -> three panels stacked vertically, shared x-axis"
SOURCE = "data source -> https://www.ncei.noaa.gov/.../USC00351862.csv"


BASE_312 = ("**Base image:** python:3.12-slim: every function runs on it, with only the pip packages listed for "
            "it installed on top")  # a spec from before base_image: the base it was emitted with


def test_gate2_prints_the_assumptions_by_impact(make_run, capsys):
    spec = weather().model_copy(update={"assumptions": [WINDOW, UNITS], "presentation_assumptions": [LAYOUT, SOURCE]})
    md = show(make_run(spec=spec), 2, capsys)["markdown"]
    section = md.split("### Assumptions")[1].split("\n\n— end of")[0]
    assert section.strip().splitlines()[1:] == ["", BASE_312, "", "**Affects the results**", f"- {WINDOW}", f"- {UNITS}", "",
                                                "**Presentation and format**", f"- {LAYOUT}", f"- {SOURCE}"]
    assert "ask for it as a change" in section and "?" not in section  # informational: no question
    md = show(make_run(spec=weather()), 2, capsys)["markdown"]
    assert md.split("### Assumptions")[1].split("\n\n— end of")[0].strip().endswith("- none")


def test_a_plain_list_from_an_older_run_is_sorted_by_topic():
    lines = [LAYOUT, WINDOW, "file formats -> CSV and PNG (150 dpi)", UNITS, SOURCE,
             "leap days -> Feb 29 dropped", "missing values -> skipped"]
    results, presentation = S.split_assumptions(lines)
    assert results == [WINDOW, UNITS, "leap days -> Feb 29 dropped", "missing values -> skipped"]
    assert presentation == [LAYOUT, "file formats -> CSV and PNG (150 dpi)", SOURCE]


def test_mga_assumptions_are_recorded_and_listed_at_gate3(make_run, capsys):
    import scratch
    run = make_run(spec=weather(), mga={"download": {"status": "pending"}, "process": {"status": "pending"},
                                        "plot": {"status": "reused"}})
    for name, text in (("download", "none\n"),
                       ("process", "- leap days -> 29 Feb dropped from the baseline\n\nmissing values -> skipped\n")):
        (run / "functions" / name).mkdir(parents=True, exist_ok=True)
        (run / "functions" / name / "assumptions.txt").write_text(text)
        ok(scratch, ["record", "--session", str(run), "--node", name, "--status", "passed"], capsys)
    mga = json.loads((run / "state.json").read_text())["mga"]
    assert mga["download"]["assumptions"] == []
    assert mga["process"]["assumptions"] == ["leap days -> 29 Feb dropped from the baseline", "missing values -> skipped"]
    md = show(run, 3, capsys)["markdown"]
    process = md.split("\nprocess  ")[1].split("\n\n")[0]
    assert process.endswith("  assumptions made while coding: \n    - leap days -> 29 Feb dropped from the baseline\n"
                            "    - missing values -> skipped")
    assert md.split("\ndownload  ")[1].split("\n\n")[0].endswith("  assumptions made while coding: none")


@pytest.mark.parametrize("choice,expected", [
    ("yes", "Input files you must provide in S3 (none = nothing to do):\n- `wx/station_ids.txt` — "),
    ("pegasus", "Input files you must provide (none = nothing to do):\n- `station_ids.txt` — "),
    ("no", "Input files you must provide (none = nothing to do):\n- `station_ids.txt` — "),
])
def test_the_summary_names_where_inputs_go_only_for_the_target_that_ran(make_run, capsys, choice, expected):
    from curate_models import IOSpec
    spec = weather().model_copy(update={"folder": "wx"})
    spec.nodes[0].inputs = [IOSpec(name="station_ids.txt", description="one id per line")]
    md = ok(S, ["summary", "--session", str(make_run(spec=spec, stage="finalize", deploy_choice=choice))],
            capsys)["markdown"]
    assert expected in md


def test_the_summary_repeats_only_assumptions_already_shown(make_run, capsys):
    spec = weather().model_copy(update={"assumptions": [WINDOW], "presentation_assumptions": [LAYOUT]})
    run = make_run(spec=spec, stage="finalize", validation={"ok": True, "level": "faasr_py"},
                   mga={"process": {"status": "passed", "assumptions": ["leap days -> dropped"]}})
    md = ok(S, ["summary", "--session", str(run)], capsys)["markdown"]
    section = md.split("Assumptions (shown at Gates 2 and 3):")[1].split("\n\nDecisions:")[0].strip().splitlines()
    assert section == ["**Affects the results**", f"- {WINDOW}", "", "**Presentation and format**", f"- {LAYOUT}",
                       "", "**Made while coding**", "- `process`: leap days -> dropped"]
    assert "Assumptions" not in ok(S, ["summary", "--session", str(make_run(spec=weather(), stage="finalize"))],
                                   capsys)["markdown"]


def test_prompts_ask_for_assumptions():
    resolve = " ".join((ROOT / "references" / "prompts" / "wca-resolve.md").read_text().split())
    assert '"assumptions": { "affects_results": [' in resolve and "`<sketch phrase or topic> -> <reading used>`" in resolve
    results = resolve.split("- `affects_results`")[1].split("- `presentation`")[0]
    for topic in ("time windows", "date ranges", "missing or flagged data", "leap days", "units", "aggregation"):
        assert topic in results, topic
    presentation = resolve.split("- `presentation`")[1].split("Write the same reading")[0]
    for topic in ("layout", "file formats", "dpi", "data source URL"):
        assert topic in presentation, topic
    assert "the field itself is required" in resolve and "ordinary change request" in resolve
    mga = " ".join((ROOT / "agents" / "curate-mga.md").read_text().split())
    assert "Write `<your folder>/assumptions.txt`" in mga and "assumptions: <number of lines" in mga



def test_long_step_descriptions_wrap_inside_the_block(make_run, capsys):
    spec = json.loads(weather().model_dump_json())
    spec["nodes"][1]["description"] = "For each variable take the values from 2025-01-01 to 2025-03-01, " * 4
    md = show(make_run(skeleton_draft={"spec": spec}), 1, capsys)["markdown"]
    block = md.split("2. process  · 3 ranks\n")[1].split("\n\n")[0].splitlines()
    assert len(block) > 1 and all(l.startswith("   ") and len(l) <= 99 for l in block)


def test_every_skill_and_stage_file_asks_for_the_plain_script_form():
    rule = ("Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable "
            "assignments, no `&&` chains, no subshells.")
    files = sorted(ROOT.glob("skills/*/SKILL.md")) + sorted(ROOT.glob("references/stages/*.md"))
    assert len(files) >= 20
    for f in files:
        text = " ".join(f.read_text().split())
        if f.parent.name == "curate-doctor":  # doctor runs on the system python3, not uv
            assert ("Run the script in the plain form `python3 <plugin>/scripts/doctor.py …`: no variable "
                    "assignments, no `&&` chains, no subshells.") in text
        else:
            assert rule in text, f.relative_to(ROOT)

# ── Gate 1: the outline in the question text (experiment, results log #51) ──

def test_gate1_question_carries_the_whole_outline_verbatim(make_run, capsys):
    run = make_run(skeleton_draft={"spec": json.loads(weather().model_dump_json())})
    out = show(run, 1, capsys)
    q = out["question"]
    assert q.startswith("weather\n\n1. download\n   Download the station CSV.\n\n2. process  · 3 ranks")
    assert q.endswith('Approve this skeleton (the steps and their order)? (Type in "Other" to request changes.)')
    assert "download → process ×3" in q and "```" not in q  # graph included; plain text, no fences
    blocks = out["markdown"].split("```text\n")[1].split("\n```")[0]
    assert blocks in q  # the same step blocks as the printed display
    assert not out["markdown"].endswith(q)  # the printed content is kept as well
    skel = " ".join((ROOT / "references" / "stages" / "skeleton.md").read_text().split())
    assert "pass it as the question text **exactly as returned**" in skel and "still print the `markdown`" in skel


def test_other_gates_keep_the_short_question(make_run, capsys):
    run = make_run(spec=weather(), validation={"ok": True, "level": "faasr_py"}, bundle_dir="/b")
    assert show(run, 2, capsys)["question"] == 'Approve the reuse decisions, files and data flow? (Type in "Other" to request changes.)'


# ── Gate 4: what Approve & deploy would write ──

def test_gate4_lists_what_deploy_would_write_without_any_network_call(make_run, capsys, tmp_path, monkeypatch):
    import emit
    monkeypatch.setenv("FAASR_GH_USERNAME", "alice")
    monkeypatch.setenv("FAASR_ACTION_REPO", "faasr-actions")
    monkeypatch.setenv("FAASR_S3_BUCKET", "my-bucket")
    run = make_run(spec=weather())
    out = emit.main(["bundle", "--session", str(run)])
    capsys.readouterr()
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    md = show(run, 4, capsys)["markdown"]
    # Gate 4 itself: one short FaaSr line, no file list; the deployment is named after the version
    # Gate 4 publishes (one deployment per version)
    assert "**FaaSr (cloud)**: repo `alice/faasr-actions`, branch `main`, deploys as `weather-v1`" in md
    assert "### Deploy would write" not in md and "functions/weather" not in md
    full = (run / "review" / "gate4.md").read_text()  # the full list stays in the review file
    section = full.split("### Deploy would write")[1].split("### Pegasus run would write")[0]
    assert "If you choose **Approve & deploy to FaaSr (cloud)** (nothing is written now" in section
    assert "Deploys as: `weather-v1` (name from: the version's workflow id)" in section
    assert "GitHub (`alice/faasr-actions`, branch `main`), the version's deployment" in section
    assert "- `workflows/weather-v1/<run-id>.json`" in section and "- outputs folder: `weather-v1/<run-id>/`" in section
    for path in ("functions/weather-v1/download.py", "workflows/weather-v1/deployment.json",
                 ".github/workflows/weather-v1-download.yml"):
        assert f"- `{path}`" in section, path
    assert "S3 (`my-bucket`), written when the workflow runs:" in section
    assert "- logs folder: `FaaSrLog/weather-v1/<invocation timestamp>/<invocation id>/`" in section
    assert "- input files you must provide in S3: none" in md
    assert ("Input files you must provide for **FaaSr**, in S3 (none = nothing to do; for Pegasus, see its "
            "section below):\n- none") in full
    assert "Files to upload before running" not in md


def test_gate4_deploy_section_marks_settings_not_set_yet(make_run, capsys, tmp_path, monkeypatch):
    import emit
    for k in ("FAASR_GH_USERNAME", "FAASR_ACTION_REPO", "FAASR_S3_BUCKET"):
        monkeypatch.delenv(k, raising=False)
    run = make_run(spec=weather())
    emit.main(["bundle", "--session", str(run)])
    capsys.readouterr()
    md = show(run, 4, capsys)["markdown"]
    assert "**FaaSr (cloud)**: repo `<FAASR_GH_USERNAME>/<FAASR_ACTION_REPO>`" in md
    assert "- not set yet in your deploy settings: " in md and "FAASR_S3_BUCKET" in md
    section = (run / "review" / "gate4.md").read_text().split("### Deploy would write")[1]
    assert "GitHub (`<FAASR_GH_USERNAME>/<FAASR_ACTION_REPO>`" in section
    assert "Not set yet in your deploy settings:" in section and "FAASR_S3_BUCKET" in section


def test_gate4_for_plain_steps_shows_both_targets_and_the_unchanged_function_files(make_run, capsys, tmp_path,
                                                                                    monkeypatch):
    """Where the plain contract (phases 1-2) meets the short Gate 4: the Pegasus summary builds the
    plain IR, and the detailed review lists each plain step's wrapper and its unchanged function."""
    import re
    import emit
    from test_spec_mapping import e2_spec as plain_e2_spec
    monkeypatch.setenv("FAASR_GH_USERNAME", "alice")
    monkeypatch.setenv("FAASR_ACTION_REPO", "faasr-actions")
    run = make_run(spec=plain_e2_spec())
    emit.main(["bundle", "--session", str(run)])
    capsys.readouterr()
    md = show(run, 4, capsys)["markdown"]
    assert re.search(r"\*\*Pegasus\*\* on this machine: `mapreduce-word-count[^`]*`, 11 jobs, runtime docker", md), md
    new = re.search(r"deploys as `([^`]+)`", md).group(1)
    full = (run / "review" / "gate4.md").read_text()
    for step in ("generate_text", "split", "map", "shuffle", "reduce"):
        assert f"- `functions/{new}/{step}.py`" in full and f"- `functions/{new}/{step}_main.py`" in full, step


def test_kind_and_read_survive_parsing_and_show_at_the_gates(make_run, capsys):
    raw = {"name": "w", "entry": "a", "nodes": [
        {"name": "a", "rank": 2, "outputs": [{"name": "p_{rank}.txt"}]},
        {"name": "b", "rank": 2, "inputs": [{"name": "p_{rank}.txt", "read": "all"}], "outputs": [{"name": "q_{rank}"}]},
        {"name": "c", "inputs": [{"name": "q_{rank}", "kind": "folder"}], "outputs": [{"name": "s.txt"}]}],
        "edges": [{"from_node": "a", "to_node": "b"}, {"from_node": "b", "to_node": "c"}]}
    spec = S.parse_workflow_spec(raw)
    assert spec.nodes[1].inputs[0].read == "all" and spec.nodes[2].inputs[0].kind == "folder"
    coerced = S._coerce_iospecs([{"name": "x_{rank}", "kind": "folder", "read": "all"}, "y.txt"])
    assert (coerced[0].kind, coerced[0].read, coerced[1].kind) == ("folder", "all", "file")
    run = make_run(spec=spec)
    md = show(run, 2, capsys)["markdown"]
    assert "in:  p_{rank}.txt (all copies)" in md and "in:  q_{rank} (folder)" in md
    bad = {**raw, "nodes": [raw["nodes"][0], {**raw["nodes"][2], "inputs": [{"name": "q", "kind": "dir"}]}]}
    with pytest.raises(S.InputError, match=r"step c, file 'q': kind: .*\(kind is file or folder; read is own or all\)"):
        S.parse_workflow_spec(bad)


def test_gate3_shows_empty_external_inputs(make_run, capsys):
    run = make_run(spec=weather(), mga={"download": {"status": "passed", "attempts": 1,
                                                     "empty_external_inputs": ["station.csv"]},
                                        "process": {"status": "passed"}, "plot": {"status": "reused"}})
    md = show(run, 3, capsys)["markdown"]
    block = md.split("\ndownload  ", 1)[1].split("\n\n", 1)[0]
    assert "! ran on an EMPTY stand-in for external input station.csv; provide a real file" in block
