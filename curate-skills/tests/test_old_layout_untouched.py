"""Step 13, commit 11b: with the older catalog code gone, files of the older layout in the catalog folder are
never changed or deleted, by any catalog command, a Gate 5 save, an import or a rebuild plan, and every command
still says they are there and not read."""
import hashlib
import json
import shutil
from pathlib import Path

import catalog_cmd as K
import catalog_store as CS
from test_catalog_save import fn, save, session  # noqa: F401 (fixture)

PLUGIN = Path(__file__).resolve().parents[1]
OLD = PLUGIN / "tests" / "fixtures" / "catalog-e2-mapreduce"
EXPORT = PLUGIN / "tests" / "fixtures" / "catalog-e2-export"


def sums(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def with_old_files(root: Path) -> dict:
    shutil.copytree(OLD, root)
    (root / "versions" / "old-v1").mkdir(parents=True)
    (root / "versions" / "old-v1" / "workflow.yml").write_text("x")
    (root / "reservations.json").write_text('{"old": {"abc": 1}}')
    (root / ".backup-20261123T004029Z" / "functions").mkdir(parents=True)
    (root / ".backup-20261123T004029Z" / "functions" / "a.json").write_text("{}")
    return sums(root)


def cmd(argv, capsys) -> dict:
    code = K.main([str(a) for a in argv])
    out = json.loads(capsys.readouterr().out)
    assert code in (0, 1), out
    return out


def test_no_command_changes_or_deletes_an_old_file(session, capsys, tmp_path):  # noqa: F811
    run = session(fn())
    root = Path(json.loads((run / "state.json").read_text())["catalog_dir"])
    old = with_old_files(root)
    at = ["--catalog-dir", root]
    for argv in (["where"], ["list"], ["list", "--workflows"], ["show", "split"], ["search", "--query", "count words"],
                 ["doctor"]):
        out = cmd([*argv, *at], capsys)
        assert any("older" in x for x in out["lines"]), (argv, out["lines"])
    save(run, capsys)  # Gate 5 into the same folder
    p = cmd(["import", EXPORT, *at], capsys)
    if p.get("questions"):
        (tmp_path / "choices.txt").write_text("".join(f"{q['function']}: name {q['function']}_e2\n" for q in p["questions"]))
        p = cmd(["import", EXPORT, "--choices", tmp_path / "choices.txt", *at], capsys)
        cmd(["import", EXPORT, "--choices", tmp_path / "choices.txt", "--confirm", p["plan"], *at], capsys)
    else:
        cmd(["import", EXPORT, "--confirm", p["plan"], *at], capsys)
    cmd(["rebuild", "mapreduce-word-count-v1", "--project-dir", tmp_path / "project", *at], capsys)
    cmd(["export", tmp_path / "exported", *at], capsys)
    now = sums(root)
    assert {k: now.get(k) for k in old} == old
    assert CS.old_entries(root)["total"] == 8
    assert not any(k.startswith(("functions/", "workflows/")) and k.endswith(".json") and "/" not in k.split("/", 1)[1]
                   for k in set(now) - set(old))  # nothing new in the older layout's places
    assert not any((tmp_path / "exported").rglob("reservations.json"))
