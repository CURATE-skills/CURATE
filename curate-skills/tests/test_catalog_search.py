"""scripts/catalog_search.py: finding functions of the new catalog by words (step 13)."""
import json
import math
import os
import subprocess
import sys
import warnings as pywarnings
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "scripts"))
import catalog_search as S  # noqa: E402
import catalog_store as CS  # noqa: E402
from curate_models import FunctionSpec, IOSpec  # noqa: E402
from test_catalog_store import holder, store, tree  # noqa: E402, F401  (two fixtures and a helper)

CODE = "def main(inputs, outputs, params):\n    pass\n"


def add(store, name, description="", keywords=(), inputs=(), outputs=(), code=CODE):  # noqa: F811
    return store.save_function(FunctionSpec(name=name, description=description, code=code,
                                            inputs=[IOSpec(name=n) for n in inputs],
                                            outputs=[IOSpec(name=n) for n in outputs]), keywords=list(keywords))


def names(store, query, **kw):  # noqa: F811
    return [h["name"] for h in S.search(store, query, **kw)]


def weather(store):  # noqa: F811
    add(store, "download_station", "Fetch the daily CSV of a weather station.", ["noaa", "fetch"], [], ["raw_daily.csv"])
    add(store, "plot_weather", "Draw a figure with three panels.", ["figure", "chart"], ["table_{rank}.csv"], ["panels.png"])
    add(store, "count_words", "Count how often each word occurs.", ["text", "histogram"], ["batch_{rank}.txt"], ["counts.json"])


# ── small and empty catalogs ─────────────────────────────────────────────────

@pytest.mark.parametrize("mode", S.MODES)
def test_a_catalog_of_one_and_of_two(store, mode):  # noqa: F811
    add(store, "split_text", "Split a text into batches.", ["split", "text"])
    assert names(store, "split the text", mode=mode) == ["split_text"]
    add(store, "plot_text", "Plot a text.", ["plot", "text"])
    assert names(store, "split", mode=mode) == ["split_text"]
    both = S.search(store, "plot text", mode=mode)  # "text" is in every function
    assert [h["name"] for h in both] == ["plot_text", "split_text"] and all(h["score"] > 0 for h in both)
    assert names(store, "zebra", mode=mode) == []


@pytest.mark.parametrize("mode", S.MODES)
def test_an_empty_catalog(store, mode):  # noqa: F811
    assert S.search(store, "anything", mode=mode) == [] and not store.root.exists()
    store.init()
    assert S.search(store, "anything", mode=mode) == []


@pytest.mark.parametrize("n", [1, 2])
def test_functions_without_any_words(store, n):  # noqa: F811
    """BM25Plus divides by the average length: nan, with a warning from numpy."""
    for name in ("the", "a_of")[:n]:  # stop words only
        add(store, name, "It is.")
    with pywarnings.catch_warnings():
        pywarnings.simplefilter("error")
        for mode in S.MODES:
            assert S.search(store, "the station", mode=mode) == []
        add(store, "station")  # one with words beside them
        got = S.search(store, "the station")
    assert [h["name"] for h in got] == ["station"] and math.isfinite(got[0]["score"]) and got[0]["score"] > 0


# ── what is searched ─────────────────────────────────────────────────────────

def test_a_result(store):  # noqa: F811
    weather(store)
    (hit,) = S.search(store, "figure")
    assert hit.pop("score") > 0 and type(S.search(store, "figure")[0]["score"]) is float
    assert hit == {"name": "plot_weather", "version": 1, "description": "Draw a figure with three panels.",
                   "inputs": ["table_{rank}.csv"], "outputs": ["panels.png"]}


@pytest.mark.parametrize("query, wide, keywords", [
    ("words", ["count_words"], []),                     # a part of the name
    ("count_words", ["count_words"], []),               # the name as a whole
    ("WEATHER,", ["plot_weather", "download_station"], []),  # name and description; case and comma
    ("noaa", ["download_station"], ["download_station"]),
    ("histogram!", ["count_words"], ["count_words"]),
    ("batch", ["count_words"], []),                     # an input
    ("panels", ["plot_weather"], []),                   # description and output
    ("table_{rank}.csv", ["plot_weather", "download_station"], []),  # "csv" is in a description
    ("rank png txt", [], []),                           # {rank} and the extensions are not searched
])
def test_both_modes(store, query, wide, keywords):  # noqa: F811
    weather(store)
    assert sorted(names(store, query)) == sorted(wide)
    assert names(store, query, mode="keywords") == keywords


def test_only_functions_with_a_word_of_the_query_are_hits(store):  # noqa: F811
    """BM25Plus scores the others above zero too."""
    weather(store)
    docs = [["noaa"], ["figure"], ["text"]]
    assert all(s > 0 for s in S.BM25Plus(docs).get_scores(["noaa"]))
    assert names(store, "noaa zebra") == ["download_station"]


def test_the_number_of_results(store):  # noqa: F811
    for i in range(7):
        add(store, f"plot_{i}", "Plot.")
    assert len(S.search(store, "plot")) == 5 and len(S.search(store, "plot", k=99)) == 7
    assert names(store, "plot", k=2) == ["plot_0", "plot_1"] and S.search(store, "plot", k=0) == []
    assert S.search(store, "plot", k=-1) == []


def test_the_latest_version_and_the_current_labels(store):  # noqa: F811
    add(store, "load", "Read apples.", ["fruit"])
    add(store, "load", "Read pears.", code=CODE + "# 2\n")
    assert names(store, "apples") == [] and S.search(store, "pears")[0]["version"] == 2
    path = store.root / "functions/load/function.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "description": "Read plums.", "keywords": ["orchard"]}))
    assert S.search(store, "plums")[0]["description"] == "Read plums." and names(store, "pears") == []
    assert names(store, "orchard", mode="keywords") == ["load"] and names(store, "fruit", mode="keywords") == []


def test_an_unknown_mode_and_a_newer_catalog_are_errors(store):  # noqa: F811
    with pytest.raises(ValueError, match="wide, keywords"):
        S.search(store, "x", mode="deep")
    store.init()
    (store.root / CS.MARKER).write_text('{"format": 3}')
    with pytest.raises(CS.StoreError, match="format 3"):
        S.search(store, "x")


# ── words ────────────────────────────────────────────────────────────────────

def test_words():
    assert S.words("Split_the TEXT, into 10-year (n=3) batches: daily_{rank}.csv") == \
        ["split", "text", "into", "10", "year", "n", "3", "batches", "daily", "csv"]


def test_stop_words_leave_out_what_can_change_the_meaning():
    assert 40 <= len(S.STOP_WORDS) <= 50 and all(w == w.lower() and w.isalpha() for w in S.STOP_WORDS)
    assert S.STOP_WORDS.isdisjoint(
        "not no nor none never without all any each every both only per from into out in_out off up down over under above "
        "below before after until between or if else than more less most least once first last same other may".split())


def test_stop_words_are_removed_from_the_functions_and_the_query(store, monkeypatch):  # noqa: F811
    add(store, "load", "The data of the station.", ["the", "station"])
    add(store, "plot", "A figure of the table.", ["of", "table"])
    for mode in S.MODES:
        assert names(store, "of the station", mode=mode) == ["load"]  # else "of" and "the" find both
        assert S.search(store, "of the", mode=mode) == []  # nothing is left
        clean = S.search(store, "station", mode=mode)
        assert S.search(store, "of the station", mode=mode) == clean  # the query: the same score too
    with_stop_words = S.search(store, "station")[0]["score"]
    (store.root / "functions/load/function.json").write_text(json.dumps(
        {"name": "load", "description": "data station", "keywords": ["station"], "latest": 1}))
    (store.root / "functions/plot/function.json").write_text(json.dumps(
        {"name": "plot", "description": "figure table", "keywords": ["table"], "latest": 1}))
    assert S.search(store, "station")[0]["score"] == with_stop_words  # the functions: as if they were not there


def test_words_of_other_languages(store):  # noqa: F811
    add(store, "temperature", "Température moyenne à Zürich, Straße 5", ["höhe", "気温"])
    add(store, "other", "Temp rature moyen")
    for q in ("TEMPÉRATURE", "Température", "zürich", "STRASSE", "気温", "Höhe"):  # é as one character, or two
        assert names(store, q) == ["temperature"], q
    assert names(store, "気温", mode="keywords") == ["temperature"] and names(store, "temperatur") == []


ODD = ['"', "'", '"count words', "count AND words", "count OR", "NOT", "AND", "*", "count*", "-count", "-", ":", "name:count",
       "(", ")", "(count", "count)", "^", "~", "\\", "%", "{rank}", "{}", "", " ", "\n\t", "_", "\x00", "count\x00words",
       "é", "́", "数える", "🌧", "\ud800", "count " * 50_000, "x" * 200_000, "[a-z]+", "; DROP TABLE functions; --"]


@pytest.mark.parametrize("mode", S.MODES)
@pytest.mark.parametrize("query", ODD, ids=[ascii(q)[:24] for q in ODD])
def test_no_query_raises(store, query, mode):  # noqa: F811
    weather(store)
    got = S.search(store, query, mode=mode)
    assert all(math.isfinite(h["score"]) for h in got)
    if not S.words(query):
        assert got == []
    elif "count" in S.words(query) and mode == "wide":
        assert got[0]["name"] == "count_words"


# ── damaged functions ────────────────────────────────────────────────────────

def test_a_damaged_version_is_skipped_with_a_warning(store):  # noqa: F811
    weather(store)
    add(store, "count_words", "Count words again.", code=CODE + "# 2\n")
    f = store.root / "functions/count_words/v2/main.py"
    f.chmod(0o644)
    f.write_text("edited")
    for mode, query in (("wide", "words figure"), ("keywords", "histogram figure")):
        found: list = []
        assert names(store, query, mode=mode, warnings=found) == ["plot_weather"]  # not count_words@v1 instead
        assert len(found) == 1 and "skipped: function count_words@v2 was changed after it was saved" in found[0]
    assert names(store, "words figure") == ["plot_weather"]  # without a list to add to


@pytest.mark.parametrize("content", ["{broken", "[]"])
def test_labels_that_cannot_be_read(store, content):  # noqa: F811
    weather(store)
    (store.root / "functions/count_words/function.json").write_text(content)
    found: list = []
    assert sorted(names(store, "occurs figure", warnings=found)) == ["count_words", "plot_weather"]
    assert len(found) == 1 and "count_words is searched without its keywords" in found[0]
    assert names(store, "histogram", mode="keywords") == []


@pytest.mark.parametrize("labels", [{}, {"description": None, "keywords": None}, {"description": 5, "keywords": "text"},
                                    {"keywords": [None, 3, {"a": 1}]}])
def test_labels_edited_into_other_kinds(store, labels):  # noqa: F811
    weather(store)
    (store.root / "functions/count_words/function.json").write_text(json.dumps(labels))
    for mode in S.MODES:
        assert "plot_weather" in names(store, "figure words", mode=mode)


# ── order, and nothing written ───────────────────────────────────────────────

def test_ties_are_ordered_by_name(store):  # noqa: F811
    for n in ("z_plot", "x_plot", "y_plot"):
        add(store, n, "Same words.", ["same"])
    for mode in S.MODES:
        got = S.search(store, "same", mode=mode)
        assert [h["name"] for h in got] == ["x_plot", "y_plot", "z_plot"] and len({h["score"] for h in got}) == 1


def test_the_same_results_under_other_hash_seeds(store):  # noqa: F811
    weather(store)
    for n in ("z_figure", "y_figure"):
        add(store, n, "Draw a figure.", ["figure"])
    code = ("import json, sys\nsys.path.insert(0, sys.argv[1])\nimport catalog_search as S, catalog_store as CS\n"
            "print(json.dumps([S.search(CS.Store(sys.argv[2]), 'draw the daily figure of weather words', mode=m) for m in S.MODES]))")
    out = {subprocess.run([sys.executable, "-c", code, str(PLUGIN / "scripts"), str(store.root)], check=True, text=True,
                          capture_output=True, env={**os.environ, "PYTHONHASHSEED": seed}).stdout
           for seed in ("0", "1", "2", "12345")}
    assert len(out) == 1 and len(json.loads(out.pop())[0]) == 5


def test_search_writes_nothing_and_works_while_the_lock_is_held(store, holder, monkeypatch):  # noqa: F811
    """`holder`: another process that holds the lock and has a write in progress."""
    def locked(*a):
        raise AssertionError("a search took the lock")
    monkeypatch.setattr(CS.Store, "lock", locked)
    monkeypatch.setattr(CS.fcntl, "flock", locked)

    def seen():
        return tree(store.root), {str(p): p.stat().st_mtime_ns for p in store.root.rglob("*")}
    before = seen()
    assert names(store, "compare") == ["compare"] and names(store, "compare", mode="keywords") == []
    assert seen() == before and holder.poll() is None
