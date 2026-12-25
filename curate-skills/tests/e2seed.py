"""The E2 MapReduce seed as an export of the new catalog (tests/fixtures/catalog-e2-export/, made from the
older-layout seed by tests/tools/make_e2_export.py)."""
import json
from pathlib import Path

from curate_models import FunctionSpec

EXPORT = Path(__file__).parent / "fixtures" / "catalog-e2-export"
WORKFLOW_ID = "mapreduce-word-count-v1"
VERSION = EXPORT / "workflows" / "mapreduce-word-count" / "v1"


def approved() -> dict:
    return json.loads((VERSION / "approved.json").read_text())


def nodes() -> list[FunctionSpec]:
    """The workflow's steps, as the version was approved (approved.json without code), with each step's
    code from the function version uses.json links: what a rebuild puts back together."""
    uses = {u["step"]: u for u in json.loads((VERSION / "uses.json").read_text())["steps"]}
    out = []
    for n in approved()["spec"]["nodes"]:
        u = uses[n["name"]]
        code = (EXPORT / "functions" / u["name"] / f"v{u['version']}" / "main.py").read_text()
        out.append(FunctionSpec(**{**n, "code": code}))
    return out
