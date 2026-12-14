"""Step 10: no per-run image. Gate 4 and "Start this run?" have no image option, an old
CURATE_PEGASUS_IMAGE is one warning and changes nothing, prepare pins host, runtime and the base
image, Gate 5 shows the step images; and the run's outputs/ folder. No Pegasus, HTCondor, Docker or ssh."""
import json
from pathlib import Path

import pytest

import runstate

import envfile
import pegasus_deploy as PD
import pegasus_monitor as PM
import spec as S
from conftest import ok
from test_pegasus_deploy import Fake, peg_run, run_steps  # noqa: F401  (fixtures)
from test_pegasus_monitor import ALL, JOBS, Host, launched, poll, report, st  # noqa: F401
from test_start import source_run, state  # noqa: F401  (fixture)

yaml = pytest.importorskip("yaml")
GONE = "CURATE_PEGASUS_IMAGE is no longer used; the base image is chosen at Gate 2"


def at_gate4(run):
    s = state(run)
    s["stage"] = "gate4"
    runstate.save(run, s)


# ── no per-run image ──

def test_the_image_option_and_command_are_gone(source_run, capsys):  # noqa: F811
    at_gate4(source_run)
    before = (source_run / "state.json").read_text()
    out = ok(S, ["show", "--session", str(source_run), "--gate", "4"], capsys)
    assert not any("image…" in o or "different image" in o for o in out["options"])
    for argv in (["pegasus-image", "--session", str(source_run), "--image", "docker://me/tools:2"],
                 ["approve", "--session", str(source_run), "--gate", "4", "--on-duplicate", "keep",
                  "--deploy", "pegasus", "--image", "docker://me/tools:2"]):
        with pytest.raises(SystemExit) as e:  # argparse: unknown command / argument
            S.main(argv)
        assert e.value.code == 2
    capsys.readouterr()
    assert (source_run / "state.json").read_text() == before


def test_approve_pegasus_records_no_image(source_run, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CURATE_PEGASUS_IMAGE", "docker:///me/img:1")  # old setting: ignored
    at_gate4(source_run)
    out = ok(S, ["approve", "--session", str(source_run), "--gate", "4", "--on-duplicate", "keep", "--deploy", "pegasus"],
             capsys)
    assert out["deploy"] == "pegasus" and out["stage"] == "deploy"
    s = state(source_run)
    assert s["pegasus"] is None and "image" not in s["history"][-1] and s["deploy_choice"] == "pegasus"


# ── prepare pins host, runtime and the base; an old setting is a warning ──

@pytest.mark.parametrize("where", ["env", "file"])
def test_an_old_image_setting_is_one_preflight_warning_and_the_run_continues(peg_run, monkeypatch, tmp_path, where):  # noqa: F811
    monkeypatch.setattr(PD, "RUN", Fake(tmp_path))
    f = tmp_path / ".env"
    f.write_text("CURATE_PEGASUS_IMAGE=docker:///me/img:1\n" if where == "file" else "")
    monkeypatch.setattr(envfile, "default_path", lambda: f)
    if where == "env":
        monkeypatch.setenv("CURATE_PEGASUS_IMAGE", "docker:///me/img:1")
    pf = PD.preflight(str(peg_run))
    assert pf["ok"] and pf["problems"] == [] and len(pf["warnings"]) == 1
    assert pf["warnings"][0].startswith(GONE) and pf["summary"].count(f"- warning: {GONE}") == 1
    assert "me/img:1" not in pf["summary"]
    run_steps(peg_run, "prepare", "launch")  # the run goes on, with the step images
    assert state(peg_run)["stage"] == "monitor"


def test_prepare_pins_host_runtime_and_base(peg_run, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(PD, "RUN", Fake(tmp_path))
    run_steps(peg_run, "prepare")
    rec = state(peg_run)["pegasus"]
    assert rec["runtime"] == "docker" and rec["host"] is None and rec["base_image"].startswith("python:")
    assert "image" not in rec and "image_source" not in rec
    import cwl_pegasus as CP
    wf = yaml.safe_load((Path(state(peg_run)["execution"]["bundle_dir"]) / "workflow.yml").read_text())
    assert all("image" not in t for t in CP.metadata(wf)["transformations"].values())
    monkeypatch.setenv("CURATE_PEGASUS_IMAGE", "docker:///something/else:9")  # not watched
    assert PD.preflight(str(peg_run))["ok"]
    monkeypatch.setenv("CURATE_PEGASUS_RUNTIME", "singularity")  # the runtime still is
    assert any("runtime: pinned 'docker', now 'singularity'" in p for p in PD.preflight(str(peg_run))["problems"])


def test_gate5_shows_the_step_images(launched, monkeypatch, capsys):  # noqa: F811
    out = poll(launched, Host([ALL], collect=report()), monkeypatch)
    assert out["result"] == "success"
    md = ok(S, ["show", "--session", str(launched), "--gate", "5"], capsys)["markdown"]
    assert "- Images: 1 from python:" in md and "(1 built, 0 reused)" in md and "- Image: `" not in md


@pytest.mark.parametrize("host, shown", [(None, "this machine"), ("maxwell", "maxwell")])
@pytest.mark.parametrize("one, two, counts", [("built", "built", "2 built, 0 reused"),
                                              ("reused", "reused", "0 built, 2 reused"),
                                              ("built", "reused", "1 built, 1 reused")])
def test_gate5_lists_each_image(launched, monkeypatch, capsys, host, shown, one, two, counts):  # noqa: F811
    poll(launched, Host([ALL], collect=report()), monkeypatch)
    h1, h2 = "47e8937b1a40", "c69561804e6e"
    s = state(launched)
    s["pegasus"].update(host=host, images={
        st_: {"image_hash": h, "image_source": src, "base_image": "python:3.13-slim"}
        for st_, h, src in (("compare", h1, one), ("fetch", h2, two), ("plot", h2, two))})
    want = [f"- Images: 2 from python:3.13-slim ({counts})",
            f"  - {h1} ({one}): compare -> {shown}:~/curate-images/{h1}.tar",
            f"  - {h2} ({two}): fetch, plot -> {shown}:~/curate-images/{h2}.tar"]
    assert PM.images_lines(s["pegasus"]) == want
    s["monitor"]["summary"] = PM.summary_md(s["pegasus"], "success", {}, None, None)
    runstate.save(launched, s)
    md = ok(S, ["show", "--session", str(launched), "--gate", "5"], capsys)["markdown"]
    assert "\n".join(want) in md


def test_the_instructions_keep_the_images_block_verbatim():
    """The end-of-run summary and the launch message are written by the model from these files."""
    plugin = Path(__file__).resolve().parents[1]
    text = {f: " ".join((plugin / f).read_text().split()) for f in (
        "skills/curate/SKILL.md", "references/stages/finalize.md", "references/stages/deploy-pegasus.md")}
    assert 'must include that line and the per-image lines under it, copied verbatim' in text["skills/curate/SKILL.md"]
    fin = text["references/stages/finalize.md"]
    assert "copy that line and the indented per-image lines under it verbatim" in fin and "include the images block verbatim" in fin
    assert "print all of it verbatim, every image line on its own line" in text["references/stages/deploy-pegasus.md"]


def test_start_at_deploy_has_no_image_option(source_run, capsys):  # noqa: F811
    from test_start import start
    code, out = start(capsys, source_run, "deploy", "--from-run", state(source_run)["run_id"])
    assert code == 0 and len(out["start_options"]) == 3 and out["start_options"][2] == "Stop"
    new = Path(out["run"])
    res = ok(S, ["confirm-start", "--session", str(new), "--deploy", "pegasus"], capsys)
    assert res["deploy_choice"] == "pegasus"
    s = state(new)
    assert s["pegasus"] is None and "image" not in s["history"][-1]


# ── the run's outputs/ ──

def outdir_of(run):
    s = state(run)
    return Path(s["execution"]["dir"]) / "outputs"


def test_success_output_folder(launched, monkeypatch):  # noqa: F811
    work = Path(state(launched)["pegasus"]["work_dir"])
    (work / "deliver" / "results").mkdir(parents=True)
    for i in range(1, 6):
        (work / "deliver" / "results" / f"word_count_{i}.json").write_text(f'{{"w{i}": 1000}}')
    (work / "run-report.json").write_text(json.dumps(report()))
    out = poll(launched, Host([ALL], collect=report()), monkeypatch)
    d = outdir_of(launched)
    assert out["lines"][-1] == f"✓ workflow succeeded (11 jobs; results in {d})"
    assert sorted(p.name for p in (d / "results").iterdir()) == [f"word_count_{i}.json" for i in range(1, 6)]
    assert (d / "run-report.json").is_file() and not (d / "FAILED.txt").exists()
    assert state(launched)["monitor"]["output_dir"] == str(d)


def test_failure_copies_partial_outputs_with_a_marker_once_per_launch(launched, monkeypatch, capsys):  # noqa: F811
    work = Path(state(launched)["pegasus"]["work_dir"])
    (work / "deliver" / "results").mkdir(parents=True)
    (work / "deliver" / "results" / "word_count_1.json").write_text("{}")
    rep = report("failure (DAGMan status 1)", delivered=["results/word_count_1.json"],
                 missing=[f"word_count_{i}.json" for i in range(2, 6)])
    (work / "run-report.json").write_text(json.dumps(rep))
    failed = st("failure", done=JOBS[:7], failed=["reduce__2"], exit_=1)  # up to reduce__1
    out = poll(launched, Host([failed], collect=rep), monkeypatch)
    d = outdir_of(launched)
    assert out["result"] == "failure" and out["lines"][-1].endswith(f"; partial outputs in {d}")
    assert (d / "results" / "word_count_1.json").is_file() and (d / "run-report.json").is_file()
    marker = (d / "FAILED.txt").read_text()
    assert marker.startswith("This Pegasus run FAILED: step reduce failed; DAGMan exit 1; missing outputs:")
    details = Path(marker.rsplit("Details: ", 1)[1].strip())
    assert details == d.parent / "monitor-report.md" and details.is_file()  # the report it names exists
    assert "(partial; marked FAILED)" in state(launched)["monitor"]["summary"]
    # a re-check of the same launch uses the same outputs/
    ok(S, ["begin", "--session", str(launched), "--stage", "monitor"], capsys)
    out = poll(launched, Host([failed], collect=rep), monkeypatch)
    assert out["lines"][-1].endswith(f"; partial outputs in {d}")
    assert not Path(f"{d}-2").exists()


def test_a_recheck_fills_in_the_one_outputs_folder(launched, monkeypatch, capsys):  # noqa: F811
    """A run has exactly one outputs/: a later collect of the same launch (a re-check) keeps files
    with the same bytes, adds the missing ones and never overwrites a file edited by hand."""
    work = Path(state(launched)["pegasus"]["work_dir"])
    res = work / "deliver" / "results"
    res.mkdir(parents=True)
    for i in (1, 2):
        (res / f"word_count_{i}.json").write_text(f'{{"w{i}": 1}}')
    rep = report("failure (DAGMan status 1)", delivered=["results/word_count_1.json", "results/word_count_2.json"],
                 missing=[f"word_count_{i}.json" for i in range(3, 6)])
    (work / "run-report.json").write_text(json.dumps(rep))
    failed = st("failure", done=JOBS[:7], failed=["reduce__3"], exit_=1)
    poll(launched, Host([failed], collect=rep), monkeypatch)
    d = outdir_of(launched)
    assert (d / "FAILED.txt").is_file()
    (d / "results" / "word_count_2.json").write_text("edited by hand")
    # the same Pegasus run folder finishes (e.g. repaired by hand); the re-check collects again
    for i in range(3, 6):
        (res / f"word_count_{i}.json").write_text(f'{{"w{i}": 1}}')
    (work / "run-report.json").write_text(json.dumps(report()))
    ok(S, ["begin", "--session", str(launched), "--stage", "monitor"], capsys)
    out = poll(launched, Host([ALL], collect=report()), monkeypatch)
    assert out["result"] == "success" and out["lines"][-1].endswith(f"results in {d})")
    assert "! 1 file(s) not copied" in out["lines"][-2] and "word_count_2.json" in out["lines"][-2]
    assert (d / "results" / "word_count_2.json").read_text() == "edited by hand"
    assert sorted(p.name for p in (d / "results").iterdir()) == [f"word_count_{i}.json" for i in range(1, 6)]
    assert not (d / "FAILED.txt").exists()  # CURATE's own marker goes once the run succeeded
    assert json.loads((d / "run-report.json").read_text())["status"] == "success"
    m = json.loads((d / "manifest.json").read_text())
    assert len(m["copies"]) == 2 and m["result"] == "success"
    assert {f["path"]: f["status"] for f in m["files"]} == {
        "results/word_count_1.json": "kept", **{f"results/word_count_{i}.json": "added" for i in range(3, 6)}}
    assert [x["path"] for x in m["skipped"]] == ["results/word_count_2.json"]
    assert sorted(p.name for p in d.parent.iterdir() if p.name.startswith("outputs")) == ["outputs"]  # no outputs-2/
    assert state(launched)["monitor"]["output_skipped"][0]["path"] == "results/word_count_2.json"


def test_report_only_writes_no_output_folder(launched, monkeypatch):  # noqa: F811
    poll(launched, Host([ALL], collect=report()), monkeypatch, report_only=True)
    assert not outdir_of(launched).exists()


# ── state written before step 10: old fields are read or ignored, never errors ──

OLD_IMG = "docker:///python:3.12-slim"


def make_old(rec: dict, image_choice: bool = False) -> dict:
    """A Pegasus record as runs before step 10 wrote it: one image, where it came from, no step images."""
    rec = {k: v for k, v in rec.items() if k not in ("images", "base_image")}
    rec.update(image=OLD_IMG, image_source="the built-in default")
    if image_choice:
        rec.update(image_choice=OLD_IMG, image_source="chosen at Gate 4, this run only")
    return rec


def old_bundle(bundle: Path):
    """The bundle's workflow.yml as prepare wrote it before step 10: an image per transformation, no
    curate.images."""
    p = bundle / "workflow.yml"
    doc = yaml.safe_load(p.read_text())
    meta = doc["metadata"]
    meta.pop("curate.images", None)
    tr = json.loads(meta["curate.transformations"])
    meta["curate.transformations"] = json.dumps({k: {**v, "image": OLD_IMG} for k, v in tr.items()})
    p.write_text(yaml.safe_dump(doc, sort_keys=False))


def test_a_run_prepared_before_step_images_is_monitored_collected_and_finalized(launched, monkeypatch, capsys):  # noqa: F811
    s = state(launched)
    s["pegasus"] = make_old(s["pegasus"], image_choice=True)
    s["history"][-1]["image"] = OLD_IMG
    runstate.save(launched, s)
    ex_dir = Path(s["execution"]["dir"])
    if (ex_dir / "state.json").is_file() and runstate.load(ex_dir).get("pegasus"):
        e = runstate.load(ex_dir)
        e["pegasus"] = make_old(e["pegasus"], image_choice=True)
        runstate.save(ex_dir, e)
    old_bundle(Path(s["execution"]["bundle_dir"]))
    work = Path(s["pegasus"]["work_dir"])
    (work / "deliver" / "results").mkdir(parents=True)
    (work / "deliver" / "results" / "word_count_1.json").write_text("{}")
    out = poll(launched, Host([ALL], collect=report()), monkeypatch)
    assert out["result"] == "success" and out["stage"] == "finalize"
    s = state(launched)
    assert s["monitor"]["result"] == "success" and s["pegasus"]["image"] == OLD_IMG  # kept as written
    assert (Path(s["execution"]["dir"]) / "outputs" / "results" / "word_count_1.json").is_file()  # collected
    assert S.require_problems(S.load_state(launched), "finalize") == []
    md = ok(S, ["show", "--session", str(launched), "--gate", "5"], capsys)["markdown"]
    assert f"- Image: `{OLD_IMG}`" in md and "- Images:" not in md  # the one image it ran in
    assert "curate-images" not in md and PM.images_lines(state(launched)["pegasus"]) == [f"- Image: `{OLD_IMG}`"]
    assert PM.image_list({}, "maxwell") == []


def test_start_at_deploy_from_a_version_approved_with_an_image_choice(peg_run, monkeypatch, tmp_path, capsys):  # noqa: F811
    """The approving session has history[-1]["image"] and an old run record with image fields (the
    first run of the version, launched before step 10); --start-at deploy --workflow starts a new run
    from that version and runs it with step images."""
    monkeypatch.setattr(PD, "RUN", Fake(tmp_path))
    run_steps(peg_run, "prepare", "launch")
    s = state(peg_run)
    s["pegasus"] = make_old(s["pegasus"], image_choice=True)
    s["history"][-1]["image"] = OLD_IMG
    for h in s["history"]:
        if h.get("gate") == 4:
            h["image"] = OLD_IMG
    runstate.save(peg_run, s)
    ex_dir = Path(s["execution"]["dir"])
    e = runstate.load(ex_dir)
    if e.get("pegasus"):
        e["pegasus"] = make_old(e["pegasus"], image_choice=True)
        runstate.save(ex_dir, e)
    old_bundle(Path(s["execution"]["bundle_dir"]))
    monkeypatch.chdir(s["project_dir"])

    from test_start import start
    code, out = start(capsys, peg_run, "deploy", "--workflow", s["workflow_id"])
    assert code == 0, out
    assert out["start_options"][1].startswith("Yes, run on Pegasus (this machine · 1 image from python:")
    new = Path(out["run"])
    res = ok(S, ["confirm-start", "--run", out["reference"], "--deploy", "pegasus"], capsys)
    assert res["deploy_choice"] == "pegasus"
    ns = state(new)
    assert ns["pegasus"] is None and "image" not in ns["history"][-1]
    run_steps(new, "prepare", "launch")
    rec = state(new)["pegasus"]
    assert rec["steps"]["launch"]["ok"] and rec["base_image"].startswith("python:") and "image" not in rec
    assert {i["image_source"] for i in rec["images"].values()} <= {"built", "reused"}
    assert state(peg_run)["pegasus"]["image"] == OLD_IMG  # the old run is never rewritten
