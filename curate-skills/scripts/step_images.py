"""One container image per package set (step 10): the Dockerfiles prepare writes, and their fingerprints.

  plan(base, {step: [packages]}) -> {"template", "base", "steps": {step: hash},
                                     "images": {hash: {"packages": [...], "dockerfile": text}}}

Per step, its declared pip packages (SoftwareRequirement) are normalized (lower case, "_" and "."
become "-"), de-duplicated and sorted. The Dockerfile comes from one fixed template:

  FROM <base>
  RUN pip install --no-cache-dir <packages>      (no RUN line when there are none)

and its fingerprint is the first 12 hex characters of sha256(Dockerfile text + template version).
Steps with the same set share one image (exact match only, never a subset); a step without packages
gets the base-only image, so every step has one. The image is built on the Pegasus host at launch
(pegasus_backend.py image) as curate-env:<hash>, saved to ~/curate-images/<hash>.tar.

Only plain package names are accepted (no versions, extras or URLs): they go into a shell line, and
pins are not supported yet. Standard library only; the output never depends on the hash seed.
"""
from __future__ import annotations

import hashlib
import re

TEMPLATE_VERSION = "1"
FINGERPRINT_LEN = 12
NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")


PLAIN_RULE = "only plain pip package names are supported (no versions, extras or URLs)"


def refusal(step: str, entries) -> str:
    """The one message for declared packages that are not plain names (prepare, harvest, Gate 3)."""
    return f"step {step} declares {', '.join(entries)}: {PLAIN_RULE}"


def requirement_entries(hint: dict | None) -> list[str]:
    """A SoftwareRequirement's entries that are refused: a version field (never dropped silently), or
    a package that is not a plain name; each as it reads, e.g. "'numpy' (version 1.26)"."""
    out = []
    for p in (hint or {}).get("packages") or []:
        name = p.get("package") if isinstance(p, dict) else p
        version = p.get("version") if isinstance(p, dict) else None
        if version not in (None, "", []):
            shown = ", ".join(map(str, version)) if isinstance(version, list) else str(version)
            out.append(f"{str(name)!r} (version {shown})")
        elif bad_names([name]):
            out.append(repr(str(name)))
    return out


def normalize(packages) -> list[str]:
    """Lower case, "_" and "." -> "-", de-duplicated, sorted."""
    return sorted({str(p).strip().lower().replace("_", "-").replace(".", "-")
                   for p in packages or [] if str(p).strip()})


def bad_names(packages) -> list[str]:
    """The declared entries that are not plain package names (e.g. "numpy==1.26", "pkg[extra]")."""
    return [str(p) for p in packages or [] if str(p).strip() and not NAME.match(str(p).strip())]


def dockerfile(base: str, packages: list[str]) -> str:
    text = f"FROM {base}\n"
    if packages:
        text += f"RUN pip install --no-cache-dir {' '.join(packages)}\n"
    return text


def fingerprint(text: str) -> str:
    return hashlib.sha256(f"{text}\0template {TEMPLATE_VERSION}".encode()).hexdigest()[:FINGERPRINT_LEN]


def plan(base: str, step_packages: dict) -> dict:
    steps, images = {}, {}
    for step in sorted(step_packages):
        pkgs = normalize(step_packages[step])
        text = dockerfile(base, pkgs)
        h = fingerprint(text)
        steps[step] = h
        images.setdefault(h, {"packages": pkgs, "dockerfile": text})
    return {"template": TEMPLATE_VERSION, "base": base, "steps": steps,
            "images": {h: images[h] for h in sorted(images)}}


def metadata(p: dict) -> dict:
    """What goes into the Pegasus workflow's curate.images metadata (the Dockerfiles are files)."""
    return {"template": p["template"], "base": p["base"], "steps": p["steps"],
            "images": {h: {"packages": i["packages"]} for h, i in p["images"].items()}}


def summary(p: dict) -> str:
    """"3 images from python:3.13-slim" (for one step: "1 image ...")."""
    n = len(p["images"])
    return f"{n} image{'s' if n != 1 else ''} from {p['base']}"
