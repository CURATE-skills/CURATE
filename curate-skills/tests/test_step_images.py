"""Step 10, stage 2: one image per package set; Dockerfiles and fingerprints written at prepare."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import cwl_pegasus as CP
import step_images as SI
from test_spec_mapping import NOTHING, node, spec_of, workflow

PLUGIN = Path(__file__).resolve().parents[1]


def three(base="python:3.13-slim", deps=(("pandas", "requests"), ("Requests", "PANDAS"), ())):
    nodes = [node(f"s{i}", NOTHING, outputs=[f"o{i}.txt"], dependencies=list(d)) for i, d in enumerate(deps)]
    return spec_of(nodes, base_image=base)


def built_of(tmp_path, spec):
    return CP.build(workflow(tmp_path, spec), "t")


# ── normalization and the template ──

def test_names_are_normalized_sorted_and_deduplicated():
    assert SI.normalize(["Pandas", "pandas", "python_dateutil", "Python.Dateutil", " requests "]) == \
        ["pandas", "python-dateutil", "requests"]
    assert SI.plan("b:1", {"a": ["Pandas"]})["steps"]["a"] == SI.plan("b:1", {"a": ["pandas"]})["steps"]["a"]


def test_the_dockerfile_template_and_its_fingerprint():
    text = SI.dockerfile("python:3.13-slim", ["pandas", "requests"])
    assert text == "FROM python:3.13-slim\nRUN pip install --no-cache-dir pandas requests\n"
    assert SI.dockerfile("python:3.13-slim", []) == "FROM python:3.13-slim\n"  # no RUN line
    want = hashlib.sha256((text + "\0template " + SI.TEMPLATE_VERSION).encode()).hexdigest()[:12]
    assert SI.fingerprint(text) == want and len(want) == 12


def test_steps_with_the_same_set_share_an_image_and_a_no_package_step_gets_the_base_only_image(tmp_path):
    b = built_of(tmp_path, three())
    steps, images = b["images"]["steps"], b["images"]["images"]
    assert steps["s0"] == steps["s1"] != steps["s2"]
    assert len(images) == 2
    assert images[steps["s0"]] == {"packages": ["pandas", "requests"],
                                   "dockerfile": "FROM python:3.13-slim\nRUN pip install --no-cache-dir pandas requests\n"}
    assert images[steps["s2"]] == {"packages": [], "dockerfile": "FROM python:3.13-slim\n"}
    assert SI.summary(b["images"]) == "2 images from python:3.13-slim"


def test_exact_match_only_never_a_subset():
    p = SI.plan("b:1", {"a": ["pandas"], "b": ["pandas", "numpy"]})
    assert p["steps"]["a"] != p["steps"]["b"] and len(p["images"]) == 2


def test_a_different_base_is_a_different_image(tmp_path):
    a = built_of(tmp_path / "a", three("python:3.13-slim"))["images"]
    b = built_of(tmp_path / "b", three("python:3.12-slim"))["images"]
    assert set(a["images"]).isdisjoint(b["images"])
    assert b["images"][b["steps"]["s2"]]["dockerfile"] == "FROM python:3.12-slim\n"


# ── the folder prepare writes ──

def test_the_folder_has_one_dockerfile_per_image_and_the_map_in_its_metadata(tmp_path):
    b = built_of(tmp_path, three())
    out = CP.write_folder(tmp_path / "bundle", b)
    hashes = sorted(p.name for p in (out / "images").iterdir())
    assert hashes == sorted(b["images"]["images"]) and len(hashes) == 2
    for h in hashes:
        assert sorted(p.name for p in (out / "images" / h).iterdir()) == ["Dockerfile"]
        assert (out / "images" / h / "Dockerfile").read_text() == b["images"]["images"][h]["dockerfile"]
    md = CP.metadata(yaml.safe_load((out / "workflow.yml").read_text()))
    assert md["images"] == {"template": "1", "base": "python:3.13-slim", "steps": b["images"]["steps"],
                            "images": {h: {"packages": i["packages"]} for h, i in b["images"]["images"].items()}}
    assert CP.validate_folder(out)["errors"] == []


def test_validate_folder_finds_a_missing_dockerfile(tmp_path):
    b = built_of(tmp_path, three())
    out = CP.write_folder(tmp_path / "bundle", b)
    h = b["images"]["steps"]["s2"]
    (out / "images" / h / "Dockerfile").unlink()
    assert f"step s2: images/{h}/Dockerfile is not in the folder" in CP.validate_folder(out)["errors"]


# ── refused at prepare ──

def test_a_step_level_docker_requirement_is_refused(tmp_path):
    from cwl.load import load
    spec = three()
    wf = workflow(tmp_path, spec)
    doc = yaml.safe_load(wf.path.read_text())
    doc["steps"]["s1"]["hints"]["DockerRequirement"] = {"dockerPull": "other:1"}
    wf.path.write_text(yaml.safe_dump(doc, sort_keys=False))
    with pytest.raises(CP.BuildError) as e:
        CP.build(load(wf.path, wf.inputs_file), "t")
    assert e.value.problems == ["step s1 has its own DockerRequirement (other:1): per-step images are not supported; "
                                "every step runs on the workflow's base image"]


@pytest.mark.parametrize("bad", ["numpy==1.26", "pkg[extra]", "git+https://x/y.git"])
def test_a_package_that_is_not_a_plain_name_is_refused(tmp_path, bad):
    with pytest.raises(CP.BuildError) as e:
        built_of(tmp_path, three(deps=(("pandas", bad),)))
    assert f"step s0 declares {bad!r}: only plain pip package names are supported" in e.value.problems[0]


# ── determinism ──

def test_identical_output_under_three_hash_seeds(tmp_path):
    code = ("import json, sys; sys.path[:0] = [sys.argv[1] + '/scripts', sys.argv[1] + '/curate_ir', "
            "sys.argv[1] + '/tests']\nfrom pathlib import Path\nimport cwl_pegasus as CP\n"
            "from test_step_images import three, built_of\n"
            "b = built_of(Path(sys.argv[2]), three())\nout = CP.write_folder(Path(sys.argv[2]) / 'bundle', b)\n"
            "files = {str(p.relative_to(out)): p.read_text() for p in sorted((out / 'images').rglob('Dockerfile'))}\n"
            "print(json.dumps({'images': b['images'], 'files': files, 'workflow': (out / 'workflow.yml').read_text()}))\n")
    got = []
    for seed in ("0", "1", "123"):
        p = subprocess.run([sys.executable, "-c", code, str(PLUGIN), str(tmp_path / seed)], capture_output=True,
                           text=True, env={**os.environ, "PYTHONHASHSEED": seed})
        assert p.returncode == 0, p.stderr[-3000:]
        got.append(json.loads(p.stdout))
    assert got[0] == got[1] == got[2]
    assert len(got[0]["files"]) == 2


def test_a_software_requirement_with_a_version_field_is_refused_not_dropped(tmp_path):
    from cwl.load import load
    wf = workflow(tmp_path, three())
    doc = yaml.safe_load(wf.path.read_text())
    doc["steps"]["s0"]["hints"]["SoftwareRequirement"]["packages"][0]["version"] = ["2.2.3"]
    wf.path.write_text(yaml.safe_dump(doc, sort_keys=False))
    with pytest.raises(CP.BuildError) as e:
        CP.build(load(wf.path, wf.inputs_file), "t")
    assert e.value.problems == ["step s0 declares 'pandas' (version 2.2.3): only plain pip package names are "
                                "supported (no versions, extras or URLs)"]


# ── the same rule earlier: at harvest (generate) and at Gate 3 ──

def test_harvest_reports_a_package_that_is_not_a_plain_name(make_run, tmp_path, capsys):
    import scratch
    from conftest import call
    from test_base_image import gate3_with_deps
    run = gate3_with_deps(make_run, tmp_path, capsys, "numpy==1.26\npandas\n")
    d = run / "functions" / "work"
    code, out = call(scratch, ["harvest", "--session", str(run), "--node", "work"], capsys)
    assert code == 0 and out["dependencies"] == ["numpy==1.26", "pandas"]
    assert out["dependency_problems"] == ["step work declares 'numpy==1.26': only plain pip package names are "
                                          "supported (no versions, extras or URLs)"]
    (d / "work.deps.txt").write_text("numpy\npandas\n")
    code, out = call(scratch, ["harvest", "--session", str(run), "--node", "work"], capsys)
    assert code == 0 and "dependency_problems" not in out


def test_gate3_shows_a_package_that_is_not_a_plain_name(make_run, tmp_path, capsys):
    import scratch
    import spec as S
    from conftest import call, ok
    from test_base_image import gate3_with_deps
    run = gate3_with_deps(make_run, tmp_path, capsys, "pkg[extra]\n")
    call(scratch, ["harvest", "--session", str(run), "--node", "work"], capsys)
    md = ok(S, ["show", "--session", str(run), "--gate", "3"], capsys)["markdown"]
    assert ("  ! step work declares 'pkg[extra]': only plain pip package names are supported (no versions, extras "
            "or URLs); ask for a change") in md
