"""Tests and tools only: rebuilding a version published before curate:name (8e8c9f9).

Deploy refuses such a version (execution.load_workflow with deploy=True): its generated file names
would lose the spec's file names and extensions. The reference fixture tests/fixtures/real/weather/
(corvallis-winter-weather-v1, which ran in phase 7) is one, and its records were built with names
recovered from the approved spec. These helpers rebuild it the same way, so the byte-for-byte and
bundle checks (and tests/tools/genfix.py) still cover it. Nothing here is used by a deploy.
"""
from __future__ import annotations

import copy
import tempfile
from pathlib import Path


def without_names(doc: dict) -> dict:
    """The CWL as it was written before curate:name: no curate:name on Operation outputs, and an
    output left with only its type written as that type."""
    doc = copy.deepcopy(doc)
    for step in (doc.get("steps") or {}).values():
        outs = ((step.get("run") or {}).get("outputs")) or {}
        for k, port in outs.items():
            if isinstance(port, dict) and "curate:name" in port:
                port.pop("curate:name")
                if set(port) == {"type"}:
                    outs[k] = port["type"]
    return doc


def load_with_names(folder: Path, spec: dict):
    """The version's workflow, with each output's curate:name taken from rebuilding `spec`. The
    spec must build exactly this version (the same content hash once curate:name is taken out)."""
    import execution as X
    import ids
    import spec_cwl
    from curate_models import WorkflowSpec
    from cwl.validate import validate
    wf = X.load_workflow(folder)
    missing = [(sid, out) for sid, st in wf.steps.items() for out, port in st.op_outputs.items() if not port.name]
    if not missing:
        return wf
    built = spec_cwl.build(WorkflowSpec.model_validate(spec))
    assert spec_cwl.content_hash(without_names(built["workflow"]), built["functions"]) == \
        ids.draft_content_hash(folder), f"the spec does not build {folder}"
    with tempfile.TemporaryDirectory() as tmp:
        new, errors, _ = validate(spec_cwl.write(built, Path(tmp) / "w") / "workflow.yml")
    assert not errors, errors
    for sid, out in missing:
        wf.steps[sid].op_outputs[out].name = new.steps[sid].op_outputs[out].name
    return wf


def faasr_built(folder: Path, spec: dict) -> dict:
    """What execution.faasr_built built for the version before deploy refused it."""
    import cwl_faasr
    from curate_models import WorkflowSpec
    s = WorkflowSpec.model_validate(spec)
    return cwl_faasr.build(load_with_names(folder, spec), s.name, s.folder, s.compute_target, s.data_store)


def pegasus_built(folder: Path, spec: dict, name: str, image: str | None) -> dict:
    """What execution.pegasus_built built for the version before deploy refused it."""
    import cwl_pegasus
    return cwl_pegasus.build(load_with_names(folder, spec), name, image)
