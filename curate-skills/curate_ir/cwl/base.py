"""The workflow's base image: the image every Pegasus job's own image is built FROM (step 10).

It is a workflow property, chosen at Gate 2 (resolve writes `base_image` into the spec; a base the
sketch names is used, else DEFAULT_BASE) and written by emit into workflow.yml as
`hints: DockerRequirement: {dockerPull: <base>}`, always, so changing it makes a new version.

Three fixed names, deliberately separate constants:
- DEFAULT_BASE: what Gate 2 proposes when the sketch names none. It may change in a later release.
- MISSING_FIELD_BASE: a workflow.yml with no DockerRequirement at all is read as this. A constant,
  never "the current default", so such a version always means the same thing.
- PRE_FIELD_SPEC_BASE: a spec saved before `base_image` existed was emitted with this (emit's old
  built-in image), so it still builds byte for byte the version it approved (the approved.json check
  in execution.approved_from_version).

Supported bases: a public registry image with Python 3 and a pip that may install. check_base only
refuses what is obviously not an image name (spaces, file://, paths); whether the host can download
it is found out at launch. Standard library only.
"""
from __future__ import annotations

import re

DEFAULT_BASE = "python:3.13-slim"
MISSING_FIELD_BASE = "python:3.13-slim"
PRE_FIELD_SPEC_BASE = "python:3.12-slim"

# registry[:port]/path/name[:tag][@sha256:digest] (lower-case path, as Docker requires)
DOCKER_REF = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
                        r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?$")


def check_base(name) -> tuple[str | None, str | None]:
    """(the base as workflow.yml stores it, None) or (None, why it is refused). `docker://` and
    `docker:///` prefixes are dropped (dockerPull holds a plain registry reference)."""
    raw = "" if name is None else str(name)
    s = raw.strip()
    if not s:
        return None, "the base image is empty"
    if any(c.isspace() for c in s):
        return None, f"base image {raw!r} contains spaces; give a registry image name such as {DEFAULT_BASE}"
    low = s.lower()
    if low.startswith("docker:///"):
        s = s[len("docker:///"):]
    elif low.startswith("docker://"):
        s = s[len("docker://"):]
    if "://" in s:
        return None, (f"base image {raw!r} is not a registry image (only public registry images are "
                      f"supported, e.g. {DEFAULT_BASE}; no file://, library:// or other sources)")
    if s.startswith(("/", ".", "~")) or s.endswith((".tar", ".tar.gz", ".tgz", ".sif")):
        return None, (f"base image {raw!r} is a path, not a registry image (only public registry images "
                      f"are supported, e.g. {DEFAULT_BASE})")
    if not DOCKER_REF.match(s):
        return None, (f"base image {raw!r} is not a valid image name (lower-case "
                      f"[registry/]name[:tag], e.g. {DEFAULT_BASE})")
    return s, None


def workflow_base(wf) -> str:
    """The base image a loaded CWL workflow (cwl.load) declares; MISSING_FIELD_BASE when it has no
    workflow-level DockerRequirement."""
    return wf.image or MISSING_FIELD_BASE
