"""Make the E2 MapReduce seed as an export of the new catalog, from the older-layout seed. Not run by the suite.

  uv run --python 3.13 --with-requirements tests/requirements.txt python tests/tools/make_e2_export.py [--update]

Source: tests/fixtures/catalog-e2-mapreduce/ (the older layout: 5 function entries and the workflow spec,
with plain code). Target: tests/fixtures/catalog-e2-export/.

It drives the real pipeline with the scripts alone (no model), in a temporary folder:
  1. a session with the seed's workflow spec, its code unchanged, named mapreduce-word-count;
  2. a real strict stub test of every step, in workflow order (it stops if one fails): the only way
     Gate 5 saves a function;
  3. Gate 3, emit, and the Gate 4 publish (mapreduce-word-count-v1);
  4. the Gate 5 save into an empty catalog, with the seed's keywords where Gate 5 accepts them (4 to 10
     after its cleaning; else Gate 5's own fallback) and the seed's descriptions;
  5. catalog_cmd.py export of the whole catalog.

Without --update nothing is written: the differences from the fixture are listed (exit 1, or 0 when it
matches). These fields differ on every run and are not compared (IGNORED); nothing else is skipped:
  export.json                  exported_at
  functions/*/v*/meta.json     created
  workflows/*/v*/approved.json session, approved_at (the session Gate 4 approved it in, and when),
                               stored_from.session, stored_from.saved_at (the session Gate 5 saved it from)
  workflows/*/workflow.json    created
None of them is in a hash: a function's code and spec hashes cover main.py and spec.json only, and a
workflow's version hash covers workflow.yml, inputs.yml and functions/ (approved.json is outside it;
its content_hash and spec_sha256 are compared).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(PLUGIN / "scripts"), str(PLUGIN / "tests")]
SEED = PLUGIN / "tests" / "fixtures" / "catalog-e2-mapreduce"
OUT = PLUGIN / "tests" / "fixtures" / "catalog-e2-export"
NAME = "mapreduce-word-count"
IGNORED = {"export.json": ["exported_at"], "meta.json": ["created"], "workflow.json": ["created"],
           "approved.json": ["session", "approved_at", "stored_from.session", "stored_from.saved_at"]}


def run(script: str, *argv) -> dict:
    p = subprocess.run([sys.executable, str(PLUGIN / "scripts" / script), *map(str, argv)], capture_output=True,
                       text=True)
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise SystemExit(f"{script} {argv[0]}: {p.stdout}{p.stderr}")
    if p.returncode != 0:
        raise SystemExit(f"{script} {' '.join(map(str, argv))} failed: {json.dumps(out)[:2000]}")
    return out


def seed() -> tuple[dict, dict[str, list[str]]]:
    (wf,) = [json.loads(p.read_text()) for p in (SEED / "workflows").glob("*.json")]
    fns = {d["function_spec"]["name"]: d for d in (json.loads(p.read_text()) for p in (SEED / "functions").glob("*.json"))}
    spec = wf["workflow_spec"]
    for n in spec["nodes"]:
        if n.get("code") != fns[n["name"]]["function_spec"]["code"]:
            raise SystemExit(f"the seed's workflow and its function entry differ for {n['name']}")
    return spec, {k: v["keywords"] for k, v in fns.items()}


def make(tmp: Path) -> Path:
    import catalog_rebuild as B
    import stubtest
    spec, keywords = seed()
    project, catalog = tmp / "project", tmp / "catalog"
    project.mkdir()
    (project / "request.txt").write_text("count words in a text file (the E2 MapReduce benchmark)")
    session = Path(run("spec.py", "init", "--request-file", project / "request.txt", "--project-dir", project,
                       "--catalog-dir", catalog)["run"])
    run("spec.py", "set-name", "--session", session, NAME)
    # 2. real strict stub tests, in a folder outside the session, as a rebuild tests (catalog_rebuild._session)
    with B.claimed(tmp / "stub" / "1-e2") as folder:
        test_session = B._session(folder, {"spec": spec}, [n["name"] for n in spec["nodes"]], [])
        for step in B._order(spec):
            r = stubtest.run_stubtest(test_session, step, "strict", only_secrets=True)
            if not r["ok"]:
                raise SystemExit(f"the seed's {step} fails its strict stub test:\n{r['tail']}")
            print(f"stub test {step}: passed", file=sys.stderr)
    s = json.loads((session / "state.json").read_text())
    s.update(spec=spec, stage="gate3", mga={n["name"]: {"status": "passed", "attempts": 1} for n in spec["nodes"]})
    (session / "state.json").write_text(json.dumps(s, indent=2))
    # 3. Gate 3, emit, Gate 4
    run("spec.py", "approve", "--session", session, "--gate", "3")
    run("emit.py", "bundle", "--session", session)
    got = run("spec.py", "approve", "--session", session, "--gate", "4", "--on-duplicate", "keep")
    assert got.get("workflow_id") == f"{NAME}-v1", got
    # 4. Gate 5
    s = json.loads((session / "state.json").read_text())
    s.update(stage="finalize", validation={"ok": True})
    (session / "state.json").write_text(json.dumps(s, indent=2))
    # the seed's keywords, where Gate 5 accepts them (4 to 10 after its cleaning); else Gate 5's own fallback
    for step, words in sorted(keywords.items()):
        (tmp / "keywords.json").write_text(json.dumps({"keywords": {step: words}}))
        p = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "catalog_save.py"), "set", "--session",
                            str(session), "--json", str(tmp / "keywords.json")], capture_output=True, text=True)
        print(f"keywords {step}: " + ("the seed's" if p.returncode == 0 else
                                      f"Gate 5's fallback ({json.loads(p.stdout).get('error')})"), file=sys.stderr)
    plan = run("catalog_save.py", "plan", "--session", session)
    run("catalog_save.py", "save", "--session", session, "--plan", plan["plan"], "--workflow")
    # 5. export
    run("catalog_cmd.py", "export", tmp / "export", "--catalog-dir", catalog)
    return tmp / "export"


def comparable(path: Path):
    if path.suffix != ".json":
        return path.read_bytes()
    data = json.loads(path.read_text())
    for dotted in IGNORED.get(path.name, []):
        *parents, last = dotted.split(".")
        d = data
        for k in parents:
            d = d.get(k) if isinstance(d, dict) else None
        if isinstance(d, dict):
            d.pop(last, None)
    return data


def differences(new: Path, old: Path) -> list[str]:
    files = lambda root: {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} if root.exists() else set()
    a, b = files(new), files(old)
    out = [f"new file {x}" for x in sorted(a - b)] + [f"gone {x}" for x in sorted(b - a)]
    out += [f"changed {x}" for x in sorted(a & b) if comparable(new / x) != comparable(old / x)]
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--update", action="store_true", help="write the fixture")
    args = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="make-e2-export-") as t:
        new = make(Path(t))
        diff = differences(new, OUT)
        for line in diff:
            print(line)
        if args.update and diff:
            shutil.rmtree(OUT, ignore_errors=True)
            shutil.copytree(new, OUT)
            for f in OUT.rglob("*"):
                if f.is_file():
                    f.chmod(0o644)
            print(f"written: {OUT}")
            return 0
        return 1 if diff else 0


if __name__ == "__main__":
    sys.exit(main())
