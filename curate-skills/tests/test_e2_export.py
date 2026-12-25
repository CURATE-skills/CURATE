"""The E2 MapReduce seed as an export of the new catalog (step 13, commit 10b)."""
import json
import os
from pathlib import Path

import catalog_cmd as K
import catalog_rebuild as B
import catalog_store as CS
import catalog_transfer as T
import ids
import e2seed
from test_catalog_transfer import sums

SEED = Path(__file__).parent / "fixtures" / "catalog-e2-mapreduce"


def run(argv, capsys, code=0):
    got = K.main(argv)
    out = json.loads(capsys.readouterr().out)
    assert got == code, out
    return out


def seed_code() -> dict[str, str]:
    """The older-layout seed's code: its function entries, which its workflow's steps also have."""
    fns = {d["function_spec"]["name"]: d["function_spec"]["code"]
           for d in (json.loads(p.read_text()) for p in (SEED / "functions").glob("*.json"))}
    (wf,) = [json.loads(p.read_text()) for p in (SEED / "workflows").glob("*.json")]
    assert {n["name"]: n["code"] for n in wf["workflow_spec"]["nodes"]} == fns
    return fns


def test_it_is_a_valid_export_with_the_seeds_code_unchanged():
    exp = T.read_export(e2seed.EXPORT)
    assert sorted(exp["functions"]) == ["generate_text", "map", "reduce", "shuffle", "split"]
    assert exp["manifest"]["workflows"] == [e2seed.WORKFLOW_ID]
    for name, code in seed_code().items():
        assert (e2seed.EXPORT / "functions" / name / "v1" / "main.py").read_text() == code
    assert {n.name: n.code for n in e2seed.nodes()} == seed_code()


def test_it_imports_into_an_empty_catalog_and_rebuilds_with_its_version_hash(capsys, tmp_path):
    store = CS.Store(tmp_path / "catalog")
    at = ["--catalog-dir", str(store.root)]
    p = run(["import", str(e2seed.EXPORT), *at], capsys)
    assert p["questions"] == []
    got = run(["import", str(e2seed.EXPORT), *at, "--confirm", p["plan"]], capsys)
    assert len(got["written"]) == 6  # 5 functions and the workflow
    before = sums(store.root)
    again = run(["import", str(e2seed.EXPORT), *at], capsys)
    assert not again["writes"] and "Nothing to import" in "\n".join(again["lines"])
    assert sums(store.root) == before
    name, v = ids.parse_workflow_id(e2seed.WORKFLOW_ID)
    import catalog_workflow as W
    dest = W.rebuild(store, name, v, tmp_path / "rebuilt" / e2seed.WORKFLOW_ID)
    approved = e2seed.approved()
    assert ids.draft_content_hash(dest) == approved["content_hash"]
    original = W.rebuild(CS.Store(e2seed.EXPORT), name, v, tmp_path / "from-export" / e2seed.WORKFLOW_ID)
    assert ids.version_hash(dest) == ids.version_hash(original)


def test_it_holds_no_home_path_machine_name_or_user_name():
    import getpass
    import socket
    text = "\n".join(p.read_text() for p in e2seed.EXPORT.rglob("*") if p.is_file())
    for bad in (str(Path.home()), "/Users/", "/home/", "/private/", "/var/folders", socket.gethostname(),
                getpass.getuser()):
        assert bad not in text, bad
    assert json.loads((e2seed.VERSION / "approved.json").read_text())["stored_from"]["project"] == "project"
