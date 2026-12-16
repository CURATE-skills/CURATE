"""scripts/function_hash.py: the code hash and the interface hash of a catalog function (step 13)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "scripts"))
import catalog  # noqa: E402
import function_hash as H  # noqa: E402
import plain_contract as PC  # noqa: E402
from curate_models import FunctionSpec, IOSpec, WorkflowSpec  # noqa: E402

FIX = PLUGIN / "tests" / "fixtures"

# A ranked step with one input of each kind, so that every hashed field has an effect.
BASE = FunctionSpec(
    name="compare", description="Compare one variable.", rank=3, code="def main(inputs, outputs, params):\n    pass\n",
    inputs=[IOSpec(name="daily_{rank}.csv", type="csv"), IOSpec(name="stations.json", type="json")],
    outputs=[IOSpec(name="summary_{rank}.csv", type="csv")],
    dependencies=["numpy", "pandas"], secrets=["NOAA_TOKEN", "API_KEY"])

# Every field of the two models is in exactly one table, with values that must (or must not) change
# the spec hash. A field added to a model fails test_every_field_is_classified until it is put here.
FUNCTION_HASHED = {
    "inputs": [BASE.inputs[::-1], BASE.inputs[:1], []],
    "outputs": [BASE.outputs * 2, []],
    "dependencies": [["numpy"], ["numpy", "pandas", "scipy"], []],
    "secrets": [["API_KEY"], ["api_key", "NOAA_TOKEN"], []],
    "rank": [1],  # only whether the step is ranked: see test_the_number_of_ranks_is_not_hashed
}
FUNCTION_NOT_HASHED = {
    "name": ["other"],  # the function's ID
    "description": ["", "Something else."],
    "code": ["def main(inputs, outputs, params):\n    return True\n", None],  # code_hash covers it
    "tests": ["def test(): pass"],
    "source": ["catalog", "adapt", "cached", "user_provided"],
    "user_model_mode": ["verbatim", "adapt"],
    "catalog_id": ["some-id"],
    "origin_kind": ["catalog", "cache", "import"],
    "origin_name": ["other"],
}
IO_HASHED = {
    "type": ["json", "any"],
    "kind": ["folder"],
    "read": ["all"],
}
IO_NOT_HASHED = {
    "name": ["weather_{rank}.csv", "other_{rank}.txt"],  # {rank} itself: see test_rank_in_a_file_name_is_hashed
    "description": ["The daily values."],
}


def changed(**update) -> FunctionSpec:
    return BASE.model_copy(update=update)


def first_input(**update) -> FunctionSpec:
    return changed(inputs=[BASE.inputs[0].model_copy(update=update), *BASE.inputs[1:]])


def cases(table):
    return [pytest.param(k, v, id=f"{k}-{i}") for k, vs in table.items() for i, v in enumerate(vs)]


# ── which fields count ───────────────────────────────────────────────────────

@pytest.mark.parametrize("model, hashed, not_hashed", [(FunctionSpec, FUNCTION_HASHED, FUNCTION_NOT_HASHED),
                                                       (IOSpec, IO_HASHED, IO_NOT_HASHED)],
                         ids=["FunctionSpec", "IOSpec"])
def test_every_field_is_classified(model, hashed, not_hashed):
    assert not set(hashed) & set(not_hashed)
    assert set(hashed) | set(not_hashed) == set(model.model_fields), \
        "a field was added or removed: decide whether function_hash covers it (that needs a new SPEC_FORMAT) and list it here"


@pytest.mark.parametrize("field, value", cases(FUNCTION_HASHED))
def test_a_change_to_the_interface_changes_the_spec_hash(field, value):
    assert H.spec_hash(changed(**{field: value})) != H.spec_hash(BASE)


@pytest.mark.parametrize("field, value", cases(FUNCTION_NOT_HASHED))
def test_other_function_fields_do_not(field, value):
    assert H.spec_hash(changed(**{field: value})) == H.spec_hash(BASE)


@pytest.mark.parametrize("field, value", cases(IO_HASHED))
def test_a_change_to_an_input_changes_the_spec_hash(field, value):
    assert H.spec_hash(first_input(**{field: value})) != H.spec_hash(BASE)


@pytest.mark.parametrize("field, value", cases(IO_NOT_HASHED))
def test_other_input_fields_do_not(field, value):
    assert H.spec_hash(first_input(**{field: value})) == H.spec_hash(BASE)


def test_an_output_type_is_hashed():
    assert H.spec_hash(changed(outputs=[IOSpec(name="summary_{rank}.csv", type="json")])) != H.spec_hash(BASE)


def test_the_number_of_ranks_is_not_hashed():
    assert H.spec_hash(changed(rank=12)) == H.spec_hash(BASE) != H.spec_hash(changed(rank=1))


def test_rank_in_a_file_name_is_hashed():
    """An unranked step gets a list for a {rank} file, and one path without it: not the same code."""
    def split(name):
        return H.spec_hash(FunctionSpec(name="split", outputs=[IOSpec(name=name, type="txt")]))
    assert split("batch_{rank}.txt") != split("batch.txt")
    assert split("batch_{rank}.txt") == split("part_{rank}.txt")


@pytest.mark.parametrize("rank", [1, 3])
@pytest.mark.parametrize("name", ["a_{rank}.csv", "a.csv"])
@pytest.mark.parametrize("read", [None, "own", "all"])
@pytest.mark.parametrize("kind", ["file", "folder"])
def test_gets_is_what_the_targets_give_the_code(rank, name, read, kind):
    n = FunctionSpec(name="s", rank=rank, inputs=[IOSpec(name=name, kind=kind, read=read)], outputs=[IOSpec(name=name)])
    lay = PC.io_layout(WorkflowSpec(name="w", nodes=[n]))[0]["s"]
    got = H.interface(n)
    assert [s["gets"] for s in got["inputs"]] == [s["kind"] for s in lay["inputs"]]
    assert [s["gets"] for s in got["outputs"]] == [s["kind"] for s in lay["outputs"]]
    assert got["ranked"] is (rank > 1)


# ── what does not matter inside a hashed field ───────────────────────────────

def test_package_order_spelling_and_repeats_do_not_matter():
    want = H.spec_hash(changed(dependencies=["numpy", "pandas"]))
    for same in (["pandas", "numpy"], ["NumPy", "pandas"], [" numpy ", "pandas", "Pandas", ""]):
        assert H.spec_hash(changed(dependencies=same)) == want
    assert H.interface(changed(dependencies=["ruamel_yaml", "Ruamel.YAML"]))["packages"] == ["ruamel-yaml"]


def test_secret_order_and_repeats_do_not_matter():
    assert H.spec_hash(changed(secrets=["API_KEY", "NOAA_TOKEN", "API_KEY"])) == H.spec_hash(BASE)


def test_type_case_and_spaces_do_not_matter():
    assert H.spec_hash(first_input(type=" CSV ")) == H.spec_hash(BASE)
    assert H.spec_hash(first_input(type="")) == H.spec_hash(first_input(type="any"))


@pytest.mark.parametrize("bad", ["numpy==1.26", "pkg[extra]", "git+https://example.org/x"])
def test_a_package_that_is_not_a_plain_name_is_refused(bad):
    with pytest.raises(ValueError, match="step compare declares .*only plain pip package names"):
        H.spec_hash(changed(dependencies=["pandas", bad]))


def test_a_text_instead_of_a_list_is_refused():
    with pytest.raises(ValueError, match="dependencies must be a list"):
        H.spec_hash({"name": "x", "dependencies": "numpy"})


def test_a_dict_hashes_as_the_model():
    assert H.spec_hash(BASE.model_dump()) == H.spec_hash(json.loads(BASE.model_dump_json())) == H.spec_hash(BASE)
    assert H.spec_hash({}) == H.spec_hash(FunctionSpec(name="x"))
    raw = {"outputs": [{"name": "out_{rank}/a.csv"}]}  # the model drops the folder, and its {rank} with it
    assert H.spec_hash(raw) == H.spec_hash(FunctionSpec(name="x", **raw))


# ── the code ─────────────────────────────────────────────────────────────────

def test_the_code_is_hashed_byte_for_byte():
    code = "def main(inputs, outputs, params):\n    print('é')\n"
    variants = [code, code.replace("\n", "\r\n"), code.replace(":\n", ":  \n"), code + "\n", code.rstrip("\n"),
                code.replace("é", "e"), "# a comment\n" + code]
    assert len({H.code_hash(v) for v in variants}) == len(variants)
    for v in variants:
        assert H.code_hash(v) == H.code_hash(v.encode("utf-8"))


def test_the_format_is_in_the_text_and_in_the_hashed_bytes():
    import hashlib
    assert H.code_hash("x = 1\n") == "v1:sha256:" + hashlib.sha256(b"curate-function-code/1\nx = 1\n").hexdigest()
    blob = (b'{"format":"curate-function-spec/1","inputs":[{"gets":"one","type":"csv"}],"outputs":[{"gets":"list",'
            b'"type":"any"}],"packages":["numpy"],"ranked":false,"secrets":["KEY"]}')
    f = FunctionSpec(name="x", inputs=[IOSpec(name="a.csv", type="csv")], outputs=[IOSpec(name="b_{rank}")],
                     dependencies=["NumPy"], secrets=["KEY"])
    assert H.spec_hash(f) == "v1:sha256:" + hashlib.sha256(blob).hexdigest()


def test_a_new_spec_format_leaves_every_code_hash_as_it_is(monkeypatch):
    code, spec = H.code_hash(BASE.code), H.spec_hash(BASE)
    monkeypatch.setattr(H, "SPEC_FORMAT", 2)
    assert H.code_hash(BASE.code) == code and code.startswith("v1:")
    new = H.spec_hash(BASE)
    assert new.startswith("v2:") and new.split(":")[2] != spec.split(":")[2]  # the text and the bytes
    monkeypatch.setattr(H, "CODE_FORMAT", 2)  # and the other way round
    assert H.code_hash(BASE.code).startswith("v2:") and H.spec_hash(BASE) == new


# ── fixed values: the rules never change ─────────────────────────────────────

GOLDEN = {  # function: (code hash, spec hash), without "v1:sha256:"
    "download_ghcn_station": ("7ed9bfd9fb0e0e5d32873bc0b756966bc0300ad22143a3138650d77191b6945c",
                              "389e808acc6b5f96b156e217f3f73d22b72b1446cd39042519b917a3f5d4556a"),
    "generate_text": ("73c76c0390841ef70ff304cb4650a8d243519d83f53180fb28beb38cfb405f86",
                      "6cc411f69c42df12056229d993e9110972cc8310e8845750e9b539fae5d7b987"),
    "map": ("4966819ad60f331a711ce5c91d4b3e661dc2e3855f64693bf048df0db667f68b",
            "1bb7317528192f61d062382a396c3e3018c8a5b18e79db5b29d35dde377f7327"),
    "plot_weather_comparison": ("032c03e7cb5951b5d4d34af5e4bd7469f3c6da4c74ddfd8bed84695e5e7d2472",
                                "b7791fdf3145ccef10b811716dd875f72a5eebcae4ac5d3275f80552d7809e05"),
    "process_weather_variable": ("d98b5a9ccca0d1f56bdedfb44a07761d1073c9d4dda9100270a71dd3e6f7fc23",
                                 "4d2eeed3371bddf171e0b4715e3a251629dd4653a2be4c535301bd8ca87cff65"),
    "reduce": ("ea535cdb517c15c4405cd6936cae3428c20986be3487b106fe25b9583ac8d07e",
               "9a67a7ef292842587652dc182c9fd1ebd46505c6f7ce91403d220c6de4ca2dbc"),
    "shuffle": ("54d0d82528910ca3515632060a75f8b2449fcb5ce9741afef8121416415d381c",
                "55cfe1c0dcfede032e340d64747ef94accfa8bd23fc33e63c6095a8c9829601e"),
    "split": ("00bffadf5ff4347ed40309a84f8dac6cf3b0e61bf20c1bc018ad24853f9faa48",
              "23ca5fb39162398b373711818b8d29b6e2447645b8dbefe9a9b0f1497817f712"),
}


def real_functions() -> dict[str, FunctionSpec]:
    e2 = catalog.Catalog(FIX / "catalog-e2-mapreduce")
    weather = WorkflowSpec.model_validate_json((FIX / "cwl-ref" / "weather" / "spec.json").read_text())
    return {f.name: f for f in [*(e.function_spec for e in e2.functions.values()), *weather.nodes]}


def test_golden_hashes():
    """If this fails, a rule changed (here, in step_images.normalize or in plain_contract.io_layout):
    never update the values; the change needs a new CODE_FORMAT or SPEC_FORMAT."""
    got = {n: (H.code_hash(f.code), H.spec_hash(f)) for n, f in real_functions().items()}
    assert got == {n: tuple("v1:sha256:" + h for h in hs) for n, hs in GOLDEN.items()}


def test_the_same_hashes_whatever_the_hash_seed():
    code = ("import json, sys\nsys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
            "import function_hash as H\nfrom test_function_hash import real_functions\n"
            "order = list({'numpy', 'pandas', 'scipy', 'requests', 'matplotlib'})\n"  # differs with the seed
            "f = {'dependencies': set(order), 'secrets': {'A', 'B', 'C', 'D'}}\n"
            "print(json.dumps({'order': order, 'set': H.spec_hash(f),\n"
            "                  'real': {n: [H.code_hash(x.code), H.spec_hash(x)] for n, x in real_functions().items()}}))\n")
    got = []
    for seed in ("0", "1", "123"):
        p = subprocess.run([sys.executable, "-c", code, str(PLUGIN / "scripts"), str(PLUGIN / "tests")],
                           capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": seed})
        assert p.returncode == 0, p.stderr[-3000:]
        got.append(json.loads(p.stdout))
    assert len({tuple(g.pop("order")) for g in got}) > 1  # the seeds did change the set order
    assert got[0] == got[1] == got[2]
