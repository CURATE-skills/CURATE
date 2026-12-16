"""The two hashes that decide whether a catalog function changed: its code and its interface.

  code_hash(code)      "v1:sha256:<64 hex>" of the code's exact UTF-8 bytes
  spec_hash(function)  "v1:sha256:<64 hex>" of interface(function): what the code sees, no more

A function keeps its version while both stay the same; any change to either makes a new one.

The rules are permanent: a changed rule would make new versions of unchanged functions, so it needs
a new format instead. Code and interface have their own (CODE_FORMAT, SPEC_FORMAT), so a new one for
package pins leaves every code hash as it is. The format is in the text and in the hashed bytes, so
hashes of two formats never match. (step_images.normalize and plain_contract.io_layout are part of
spec format 1: tests/test_function_hash.py holds fixed values that fail if either changes what is hashed.)

The code is hashed as it is, with no line-ending or whitespace rule: a workflow version is rebuilt
from the code stored here, and its content hash (spec_cwl.content_hash) covers the exact code.

The interface has these fields, and nothing else of a FunctionSpec:
  inputs, outputs  in order (the code knows them as input1, input2, ...), each with
                     gets  "one" path, a "list" of paths or a "folder" (plain_contract.io_layout: from
                           kind, read, the step being ranked and {rank} in the file name)
                     type  trimmed, lower case ("any" when empty)
  ranked           whether params holds a rank; the number of ranks belongs to the workflow
  packages         normalized, de-duplicated, sorted; plain names only (spec format 1 has no pins)
  secrets          trimmed, de-duplicated, sorted
File names are examples (the code gets local paths), and descriptions are labels: neither is hashed.

Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace

import plain_contract as PC
import step_images

CODE_FORMAT = 1
SPEC_FORMAT = 1


def _digest(version: int, data: bytes) -> str:
    return f"v{version}:sha256:{hashlib.sha256(data).hexdigest()}"


def format_of(text) -> int | None:
    """The format a stored hash was made with, or None if it is not a hash of this module."""
    m = re.fullmatch(r"v([1-9][0-9]*):sha256:[0-9a-f]{64}", text) if isinstance(text, str) else None
    return int(m.group(1)) if m else None


def code_hash(code: str | bytes, version: int | None = None) -> str:
    """The hash of a function's code, byte for byte. Read the file as bytes, or without newline
    translation: Path.read_text() turns "\\r\\n" into "\\n", which is other code here.
    `version`: the format to use, to check a stored hash (default: the current one)."""
    version = version or CODE_FORMAT
    data = code.encode("utf-8") if isinstance(code, str) else code
    return _digest(version, f"curate-function-code/{version}\n".encode() + data)


def _get(obj, key: str, default):
    value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return default if value is None else value


def _names(function, key: str) -> list[str]:
    values = _get(function, key, [])
    if isinstance(values, str):
        raise ValueError(f"{key} must be a list of names, not the text {values!r}")
    return [str(v).strip() for v in values if str(v).strip()]


def interface(function) -> dict:
    """What spec_hash covers, from a FunctionSpec or its dict. Raises ValueError for a package that
    is not a plain name."""
    def files(key):
        return [SimpleNamespace(name=str(_get(f, "name", "")).rsplit("/", 1)[-1].strip(),  # as IOSpec stores it
                                kind=_get(f, "kind", "file"), read=_get(f, "read", None),
                                type=str(_get(f, "type", "")).strip().lower() or "any")
                for f in _get(function, key, [])]

    packages = _names(function, "dependencies")
    if bad := step_images.bad_names(packages):
        raise ValueError(step_images.refusal(str(_get(function, "name", "?")), [repr(b) for b in bad]))
    step = SimpleNamespace(name="step", rank=_get(function, "rank", 1), inputs=files("inputs"), outputs=files("outputs"))
    layout = PC.io_layout(SimpleNamespace(nodes=[step], edges=[]))[0]["step"]

    def slots(key):
        return [{"gets": slot["kind"], "type": f.type} for slot, f in zip(layout[key], getattr(step, key), strict=True)]
    return {"inputs": slots("inputs"), "outputs": slots("outputs"), "ranked": layout["rank"] > 1,
            "packages": step_images.normalize(packages), "secrets": sorted(set(_names(function, "secrets")))}


def spec_hash(function, version: int | None = None) -> str:
    """The hash of a function's interface (a FunctionSpec or its dict); `version` as in code_hash."""
    version = version or SPEC_FORMAT
    data = {"format": f"curate-function-spec/{version}", **interface(function)}
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _digest(version, blob.encode("ascii"))
