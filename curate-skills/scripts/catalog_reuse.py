"""What the reuse stage reads from the catalog: the new layout (catalog_store.py) only (step 13).

A catalog function is named as name@v<N> (`catalog_id` in a step and in candidates.json); a bare name
means its latest version. Entries of the older layout (functions/<uuid>.json) are not read: a folder
that has only those has no reusable functions, which is not an error.

  search_lines(store, query, k, mode, warnings)  the candidate lines for one step, best first
  catalog_note(store)                            a line for the user when nothing can be reused
  load(store, catalog_id)                        (the function as a FunctionSpec, its record), or CannotReuse
  parse(catalog_id)                              (name, version or None), or None for anything else

A record is what the session keeps of each step that came from the catalog (state "catalog_sources"):
{"name", "version", "code_hash", "spec_hash"}, the hashes as the version's meta.json has them.
Gate 5 links a step whose code and interface still have those hashes, and writes nothing for it.

Reading takes no lock and writes nothing. Usage is not counted here: it comes from the workflows that
use a version (step 13, commit 6).
"""
from __future__ import annotations

import re

import catalog_search
from catalog_store import DamagedVersion, Store, StoreError, old_layout_note, stored_function
from curate_models import FunctionSpec

ID = re.compile(r"([a-z0-9_]+)(?:@v([1-9][0-9]*))?")


class CannotReuse(Exception):
    pass


def node_query(node) -> str:
    """Query for one workflow node, as built in agents/fca.py."""
    name_tokens = node.name.replace("_", " ")
    return (f"{name_tokens} {node.description} {' '.join(i.name for i in node.inputs)} "
            f"{' '.join(o.name for o in node.outputs)}")


def parse(catalog_id) -> tuple[str, int | None] | None:
    m = ID.fullmatch(str(catalog_id or "").strip())
    return (m.group(1), int(m.group(2)) if m.group(2) else None) if m else None


def label(name: str, version: int) -> str:
    return f"{name}@v{version}"


def search_lines(store: Store, query: str, k: int, mode: str, warnings: list[str]) -> list[str]:
    """`[name@vN] name: description | inputs=[..] | outputs=[..] | versions: 1, 2` (the latest version's
    example file names), as mca-candidates.md expects them."""
    import catalog_transfer
    out, imported = [], None
    for h in catalog_search.search(store, query, k=k, mode=mode, warnings=warnings):
        imported = catalog_transfer.imported_versions(store) if imported is None else imported
        versions = ", ".join(map(str, store.function_versions(h["name"])))
        out.append(f"[{label(h['name'], h['version'])}] {h['name']}: {h['description']} | inputs={h['inputs']} "
                   f"| outputs={h['outputs']} | versions: {versions}"
                   + (" | imported: verified on the machine that saved it, stub-tested here before it runs"
                      if label(h["name"], h["version"]) in imported else ""))
    return out


def catalog_note(store: Store) -> str | None:
    """Why nothing can be reused, when the catalog has no function in the new layout; else None."""
    if store.function_names():
        return None
    return old_layout_note(store.root, False) or f"No reusable functions in {store.root}."


def record(got: dict) -> dict:
    return {"name": got["name"], "version": got["version"], "code_hash": got["meta"]["code_hash"],
            "spec_hash": got["meta"]["spec_hash"]}


def load(store: Store, catalog_id) -> tuple[FunctionSpec, dict]:
    """The version a decision names, checked against its hashes, with the catalog's current description.
    CannotReuse says why not: not a name@version, not in the catalog, or damaged."""
    parsed = parse(catalog_id)
    if parsed is None:
        old = " (an entry of the older catalog layout, which reuse no longer reads)" if catalog_id else ""
        raise CannotReuse(f"{catalog_id!r} is not a catalog function name@version{old}")
    name, version = parsed
    try:
        got = store.get_function(name, version)
    except DamagedVersion as e:
        raise CannotReuse(str(e)) from e
    except StoreError as e:
        raise CannotReuse(f"{catalog_id!r} is not in the catalog ({e})") from e
    f = FunctionSpec(**stored_function(name, got["spec"], got["meta"]), code=got["code"])
    try:
        description = store.function_labels(name).get("description")
    except StoreError:
        description = None
    if isinstance(description, str) and description.strip():
        f = f.model_copy(update={"description": description})
    return f, record(got)
