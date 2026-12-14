# Copyright (c) 2026 Nolan Cutler. MIT License; see NOTICE.
# Derived from CURATE-prototype src/faasr_agents/models.py
# (commit 3fd5c16092ddf97a28bc3b83088e23e7f1b0f140). See scripts/VENDORED.md.
"""Shared pydantic models for curate-skills scripts.

Imported by the other scripts (no CLI). Each importing script declares
`pydantic` in its own PEP 723 header.
"""
from __future__ import annotations

import sys
import uuid
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_serializer


def clean_dependencies(deps) -> list[str]:
    """Keep only real third-party PyPI packages.

    Drops the FaaSr runtime (faasr / FaaSr_py — injected, never pip-installed) and
    any standard-library module (re, json, os, collections, …) which isn't on PyPI.
    Dedupes, preserving order.
    """
    _runtime = {"faasr", "faasr_py", "faasrpy"}
    _stdlib = set(sys.stdlib_module_names)
    out: list[str] = []
    for raw in deps or []:
        name = str(raw).strip()
        if not name:
            continue
        base = name.lower().replace("-", "_")
        if base in _runtime or base in _stdlib:
            continue
        if name not in out:
            out.append(name)
    return out


class IOSpec(BaseModel):
    name: str
    type: str = "any"
    description: str = ""
    # Plain function contract (scripts/plain_contract.py). An input of kind "folder" reaches the
    # function as ONE local directory holding every workflow file whose name starts with this
    # name's prefix (the text before its first {rank}, or the whole name).
    kind: Literal["file", "folder"] = "file"
    # How a RANKED step reads a {rank} input: "own" (its own copy, the default) or "all" (every
    # copy, as a list). Ignored elsewhere: an unranked step always gets every copy.
    read: Optional[Literal["own", "all"]] = None

    @field_validator("name")
    @classmethod
    def _flatten_name(cls, v: str) -> str:
        """File names are flat: the workflow's folder (an S3 prefix on FaaSr) is set once for
        the whole workflow, never in a file name."""
        return v.rsplit("/", 1)[-1].strip()


class FunctionSpec(BaseModel):
    name: str
    description: str = ""
    inputs: list[IOSpec] = Field(default_factory=list)
    outputs: list[IOSpec] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)  # PyPI package names
    secrets: list[str] = Field(default_factory=list)  # uppercase env-var names, read via os.environ
    rank: int = 1  # >1 → ranked/parallel: N instances, each gets params["rank"] (plain_contract.py)
    # "user_provided": seeded from a user-attached script/function; the MCA decides
    # user_model_mode (verbatim wrap vs adapt), the MGA executes it and verifies parity.
    source: Literal["catalog", "adapt", "new", "cached", "user_provided"] = "new"
    # Only for source == "user_provided". "verbatim": the model's code must not change —
    # it is copied unchanged, with a plain main(inputs, outputs, params) that CALLS the
    # model. "adapt": the model's own computation must change per the user's request.
    user_model_mode: Optional[Literal["verbatim", "adapt"]] = None
    catalog_id: Optional[str] = None
    code: Optional[str] = None  # Python function source
    tests: Optional[str] = None  # Python test source
    # Provenance for reused/adapted/cached nodes: where the code came from.
    # "catalog" → seeded/reused from a catalog function; "cache" → this workflow's
    # own genuinely-implemented prior code. origin_name is the source function name.
    origin_kind: Optional[Literal["catalog", "cache", "import"]] = None  # "import": curate-skills v2
    origin_name: Optional[str] = None


class UserModel(BaseModel):
    """A user-attached Python script or function, brought in as a workflow node."""
    name: str  # snake_case node name (derived from the filename stem)
    path: str  # absolute source path
    description: str = ""


class ContextFile(BaseModel):
    """A user-attached non-code reference file (paper, I/O example, dataset, doc)."""
    name: str  # basename, e.g. "adm1_paper.pdf"
    path: str  # absolute source path
    description: str = ""


class DataFlowEdge(BaseModel):
    from_node: str
    to_node: str
    file: str  # concrete filename on the data store
    format: str = ""  # e.g. "csv", "json", "png"
    folder: str = "data"


class WorkflowEdge(BaseModel):
    from_node: str
    to_node: str
    condition: Optional[Literal["True", "False"]] = None  # for conditional branching


class DateRange(BaseModel):
    """A date range a step downloads or filters dated data to: an explicit reading of the
    sketch's words (e.g. "this winter"), shown at Gate 2 as an assumption. Shaped so it can later
    become workflow inputs (`<name>_start`, `<name>_end` in inputs.yml); not wired up yet."""
    name: str  # a Python identifier naming the range, e.g. "winter"
    start: str  # ISO date YYYY-MM-DD, inclusive
    end: str  # ISO date YYYY-MM-DD, inclusive
    nodes: list[str] = Field(default_factory=list)  # the steps that use it
    source: str = ""  # the dataset it is taken from, e.g. "GHCN-Daily station USC00351862"
    phrase: str = ""  # the user's words it reads, e.g. "this winter"


class WorkflowSpec(BaseModel):
    name: str
    description: str = ""
    nodes: list[FunctionSpec] = Field(default_factory=list)
    edges: list[WorkflowEdge] = Field(default_factory=list)
    data_flow: list[DataFlowEdge] = Field(default_factory=list)
    entry: str = ""  # name of the entry-point function
    compute_target: str = "GH"  # key into ComputeServers
    data_store: str = "S3"  # key into DataStores
    folder: str = "workflow_data"  # S3 folder prefix
    # Interpretations the design relies on that the sketch didn't state, one line each:
    # "<sketch phrase or topic> -> <reading used>" (resolve writes them; shown at Gate 2), most
    # consequential first: those that change the numbers, then presentation and format.
    assumptions: list[str] = Field(default_factory=list)  # affect the results
    presentation_assumptions: list[str] = Field(default_factory=list)  # layout, formats, dpi, source URL
    # The dated data each step uses, as explicit ranges, and the date resolve took as "today" when it
    # read relative phrases ("this winter"). Left out of the dump when unset, so the hash of a spec
    # without them is what it was before they existed.
    date_ranges: list[DateRange] = Field(default_factory=list)
    resolved_on: Optional[str] = None  # ISO date
    # The image every step's own image is built FROM (curate_ir/cwl/base.py), chosen at Gate 2:
    # merge-resolved always sets it. None only in specs saved before it existed; those are emitted
    # with base.PRE_FIELD_SPEC_BASE, as they were then. Left out of the dump when None, so their
    # hashes do not change.
    base_image: Optional[str] = None

    @model_serializer(mode="wrap")
    def _omit_unset_dates(self, handler):
        d = handler(self)
        if isinstance(d, dict):
            if not d.get("date_ranges"):
                d.pop("date_ranges", None)
            for k in ("resolved_on", "base_image"):
                if d.get(k) is None:
                    d.pop(k, None)
        return d


# Run-state / provenance fields that describe how a particular run sourced a
# function. Always re-derived on reuse, so they are excluded from catalog and
# workflow entries on disk.
CATALOG_EXCLUDED_SPEC_FIELDS = {"tests", "origin_kind", "origin_name", "catalog_id"}


class CatalogEntry(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    function_spec: FunctionSpec
    keywords: list[str] = Field(default_factory=list)
    provenance: str = ""  # e.g. "workflow:<name>"
    usage_count: int = 0


class WorkflowEntry(BaseModel):
    """A stored, reusable complete workflow (analogous to CatalogEntry)."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))  # kept as an alias of workflow_id
    workflow_spec: WorkflowSpec
    workflow_id: Optional[str] = None  # <name>-v<N>; entries saved before IDs have none
    version: Optional[int] = None
    content_hash: Optional[str] = None  # spec_cwl.content_hash: only detects duplicates
    keywords: list[str] = Field(default_factory=list)
    provenance: str = ""  # e.g. "user request"
    usage_count: int = 0
