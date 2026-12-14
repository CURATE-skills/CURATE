"""Step 10, stage 1: the base image is a workflow property, chosen at Gate 2 and written by emit."""
import json

import pytest

import scratch
import spec as S
import spec_cwl
from conftest import call, ok
from cwl import base as B
from curate_models import WorkflowSpec
from test_scratch import spec_with_sources
from test_spec import seeded_catalog  # noqa: F401  (fixture)
from test_spec_mapping import NOTHING, node, spec_of


def resolved(make_run, capsys, seeded_catalog, monkeypatch, **extra):
    import test_spec as T
    monkeypatch.setattr(T, "RESOLVED", {**T.RESOLVED, **extra})
    return T.resolved_run(make_run, capsys, seeded_catalog)


def gate2(run, capsys) -> str:
    return ok(S, ["show", "--session", str(run), "--gate", "2"], capsys)["markdown"]


def small(**kw) -> WorkflowSpec:
    return spec_of([node("a", NOTHING, outputs=["o.txt"], dependencies=["pandas"])], **kw)


# ── Gate 2 ──

def test_the_default_is_written_out_and_shown_as_the_default(make_run, capsys, seeded_catalog, monkeypatch):
    run, (code, out) = resolved(make_run, capsys, seeded_catalog, monkeypatch)
    assert code == 0, out
    sp = json.loads((run / "state.json").read_text())["spec"]
    assert sp["base_image"] == B.DEFAULT_BASE == "python:3.13-slim"
    md = gate2(run, capsys)
    section = md.split("### Assumptions")[1]
    assert section.strip().splitlines()[2].startswith("**Base image:** python:3.13-slim (default): every function")
    built = spec_cwl.build(small(base_image=sp["base_image"]))  # the resolved steps have no code yet
    assert built["workflow"]["hints"]["DockerRequirement"] == {"dockerPull": "python:3.13-slim"}


@pytest.mark.parametrize("named,stored", [("python:3.12-slim", "python:3.12-slim"),
                                          ("docker://python:3.12-slim", "python:3.12-slim"),
                                          ("docker:///ghcr.io/me/base:1.0", "ghcr.io/me/base:1.0")])
def test_a_named_base_is_carried_to_workflow_yml(make_run, capsys, seeded_catalog, monkeypatch, named, stored):
    run, (code, out) = resolved(make_run, capsys, seeded_catalog, monkeypatch, base_image=named)
    assert code == 0, out
    sp = json.loads((run / "state.json").read_text())["spec"]
    assert sp["base_image"] == stored
    assert f"**Base image:** {stored}: every function" in gate2(run, capsys)  # no "(default)"
    built = spec_cwl.build(small(base_image=sp["base_image"]))  # the resolved steps have no code yet
    assert built["workflow"]["hints"]["DockerRequirement"] == {"dockerPull": stored}


@pytest.mark.parametrize("bad,why", [("python 3.12", "contains spaces"),
                                     ("file:///home/me/img.tar", "not a registry image"),
                                     ("library://me/img:1", "not a registry image"),
                                     ("/home/me/img.tar", "is a path"),
                                     ("./img", "is a path"),
                                     ("~/images/base", "is a path"),
                                     ("img.tar", "is a path"),
                                     ("Python:3.12", "not a valid image name")])
def test_obviously_invalid_names_are_refused_at_merge(make_run, capsys, seeded_catalog, monkeypatch, bad, why):
    run, (code, out) = resolved(make_run, capsys, seeded_catalog, monkeypatch, base_image=bad)
    assert code == 2 and why in out["error"] and "Leave base_image out to use the default" in out["error"]
    assert B.check_base(bad)[0] is None


# ── a change request at Gate 2 ──

def change_base(run, capsys, base=None, structural="false", text="use Not A Name! as the base image"):
    """A Gate 2 change request, up to and including merge-resolved with `base` (None: field left out)."""
    import test_spec as T
    ok(S, ["directive", "--session", str(run), "--gate", "2", "--text", text, "--structural", structural], capsys)
    if structural == "true":
        sk = {k: v for k, v in T.RESOLVED.items() if k in ("name", "description", "entry", "edges")}
        sk["nodes"] = [{"name": n["name"], "description": n["name"], "rank": n.get("rank", 1)} for n in T.RESOLVED["nodes"]]
        ok(S, ["skeleton", "--session", str(run), "--json", T.write(run, "skeleton.json", sk)], capsys)
        ok(S, ["approve", "--session", str(run), "--gate", "1"], capsys)
    cands = [{"node": n["name"], "decision": "new"} for n in T.RESOLVED["nodes"]]
    ok(S, ["apply-candidates", "--session", str(run), "--json", T.write(run, "candidates.json", cands)], capsys)
    return merge(run, capsys, base)


def merge(run, capsys, base=None):
    import test_spec as T
    doc = {k: v for k, v in T.RESOLVED.items() if k != "base_image"}
    if base:
        doc["base_image"] = base
    return call(S, ["merge-resolved", "--session", str(run), "--json", T.write(run, "resolved.json", doc)], capsys)


def base_line(run, capsys) -> str:
    (line,) = [l for l in gate2(run, capsys).splitlines() if l.startswith("**Base image:**")]
    return line


@pytest.mark.parametrize("structural", ["false", "true"])
@pytest.mark.parametrize("had", ["python:3.99-nonexistent", None])
def test_a_refused_base_keeps_the_one_the_spec_had(make_run, capsys, seeded_catalog, monkeypatch, had, structural):
    run, (code, out) = resolved(make_run, capsys, seeded_catalog, monkeypatch, **({"base_image": had} if had else {}))
    assert code == 0, out
    kept, before = had or B.DEFAULT_BASE, base_line(run, capsys)
    code, out = change_base(run, capsys, "Not A Name!", structural)
    assert code == 2 and out["error"] == (f"base image 'Not A Name!' contains spaces; give a registry image name such as "
                                          f"python:3.13-slim. Leave base_image out to keep the previous one ({kept}).")
    code, out = merge(run, capsys)  # the field removed, as the stage says
    assert code == 0, out
    assert json.loads((run / "state.json").read_text())["spec"]["base_image"] == kept
    assert base_line(run, capsys) == before and ("(default)" in before) == (had is None)


def test_a_base_can_be_changed_again_and_put_back_to_the_default(make_run, capsys, seeded_catalog, monkeypatch):
    run, _ = resolved(make_run, capsys, seeded_catalog, monkeypatch, base_image="python:3.99-nonexistent")
    for name in ("python:3.12-slim", B.DEFAULT_BASE):
        code, out = change_base(run, capsys, name, text=f"use {name}")
        assert code == 0, out
        assert json.loads((run / "state.json").read_text())["spec"]["base_image"] == name


def test_check_base_accepts_registry_names():
    for name in ("python:3.13-slim", "rocker/r-ver:4.4", "ghcr.io/org/img:2024.1", "localhost:5000/x/y:1",
                 "python@sha256:" + "a" * 64):
        assert B.check_base(name) == (name, None)


# ── generate: one line of context ──

def test_generate_is_told_the_base(make_run, tmp_path, capsys):
    spec = spec_with_sources(tmp_path).model_copy(update={"base_image": "python:3.12-slim"})
    run = make_run(spec=spec)
    code, out = call(scratch, ["build", "--session", str(run)], capsys)
    assert code == 0, out
    md = (run / "functions" / "work" / "spec.md").read_text()
    assert ("Functions run on python:3.12-slim; declare only pip packages, as plain names (no versions, extras "
            "or URLs).") in md


def gate3_with_deps(make_run, tmp_path, capsys, deps_txt):
    """A built run whose `work` step has code and the given deps.txt (not harvested yet)."""
    run = make_run(spec=spec_with_sources(tmp_path))
    code, out = call(scratch, ["build", "--session", str(run)], capsys)
    assert code == 0, out
    d = run / "functions" / "work"
    (d / "work.py").write_text("def main(inputs, outputs, params):\n    pass\n")
    (d / "work.deps.txt").write_text(deps_txt)
    return run


# ── emit and versions ──

def test_a_spec_from_before_the_field_still_builds_what_it_approved():
    """Specs in approved.json have no base_image; they were emitted with python:3.12-slim, and must still
    build exactly that version (execution.approved_from_version)."""
    old = small()
    assert old.base_image is None and "base_image" not in old.model_dump()
    built = spec_cwl.build(old)
    assert built["workflow"]["hints"]["DockerRequirement"] == {"dockerPull": B.PRE_FIELD_SPEC_BASE}
    assert B.PRE_FIELD_SPEC_BASE == "python:3.12-slim"


def test_a_different_base_is_a_different_version(tmp_path):
    import ids

    def hashes(base, where):
        built = spec_cwl.build(small(base_image=base))
        draft = spec_cwl.write(built, tmp_path / where)
        return spec_cwl.content_hash(built["workflow"], built["functions"]), ids.tree_hash(draft)

    a, b, a2 = hashes("python:3.13-slim", "a"), hashes("python:3.12-slim", "b"), hashes("python:3.13-slim", "a2")
    assert a == a2
    assert a[0] != b[0] and a[1] != b[1]
