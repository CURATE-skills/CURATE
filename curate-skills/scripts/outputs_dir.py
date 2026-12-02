"""A run's outputs/: its one results folder (FaaSr download-outputs, Pegasus monitor collect).

A later copy into it fills it in: a file already there with the same bytes is kept, a missing one
is added, and a file whose bytes differ (edited by hand) is never overwritten: it is reported as
skipped. manifest.json records each file and every copy made, in one schema for every target:

  run, target ("faasr" / "pegasus"), result (the monitor's when this was written, null if none),
  written_at
  files: [{path (relative to outputs/), deliver_as (null unless kind is "deliverable"),
           kind ("deliverable", "all": a copy under _all/, or "file": under its S3 name),
           size, sha256, status ("added" / "kept"), target_details}]
  skipped: [{path, reason}] (FaaSr: and key) of what was not saved; copies: when each copy was made
  target_details: FaaSr: invocation_id, bucket, contents or by (teardown), and per file key,
                  action, last_modified, saved_as; Pegasus: pegasus_run_dir (per file: {})
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

MANIFEST = "manifest.json"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def place(dest: Path, rel: str, data: bytes) -> str:
    """Put `data` at dest/rel unless something is there: "added", "kept" (same bytes) or
    "differs" (left alone)."""
    target = dest / rel
    if target.is_file():
        return "kept" if sha256(target.read_bytes()) == sha256(data) else "differs"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return "added"


def read_manifest(dest: Path) -> dict:
    p = dest / MANIFEST
    return json.loads(p.read_text()) if p.is_file() else {}


def invocation_id(manifest: dict) -> str | None:
    """The FaaSr invocation a manifest is of (manifests written before the one schema have it at
    the top level)."""
    return (manifest.get("target_details") or {}).get("invocation_id") or manifest.get("invocation_id")


def file_entry(rel: str, kind: str, data: bytes, status: str, details: dict | None = None) -> dict:
    """One file of the manifest; a deliverable's path is its deliver_as."""
    return {"path": rel, "deliver_as": rel if kind == "deliverable" else None, "kind": kind,
            "size": len(data), "sha256": sha256(data), "status": status, "target_details": details or {}}


def write_manifest(dest: Path, *, run: str | None, target: str, result: str | None, files: list, skipped: list,
                   earlier: dict, written_at: str, details: dict) -> dict:
    """Write dest/manifest.json (the schema above) and return it; `earlier`: the one it replaces."""
    m = {"run": run, "target": target, "result": result, "written_at": written_at, "files": files,
         "skipped": skipped, "copies": [*(earlier.get("copies") or []), written_at], "target_details": details}
    dest.mkdir(parents=True, exist_ok=True)
    (dest / MANIFEST).write_text(json.dumps(m, indent=2) + "\n")
    return m
