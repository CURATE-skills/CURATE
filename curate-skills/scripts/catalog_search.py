"""Search the functions of the new catalog (catalog_store.py) by words (step 13).

  search(store, query, k=5, mode="wide", warnings=None)
      -> [{"name", "version", "score", "description", "inputs", "outputs"}], best first

Reads the folders on every call and scores in memory: no index file, so nothing can be out of date.
It writes nothing and takes no lock. Only the latest version of each function is searched, with its
current labels (function.json). A function whose latest version is damaged is left out, never replaced
by an older version; that, and labels that cannot be read, is added to the caller's `warnings` list.

  mode "wide"      the parts of the name, the description, the keywords, the input and output file names
  mode "keywords"  the keywords only

Words are runs of letters and digits in lower case, the same for the functions and the query, without
STOP_WORDS. There is no stemming: "count" does not find "counts". Of a file name, {rank} and the
extension are left out: daily_{rank}.csv is "daily".

A function is a hit only if it has at least one word of the query. The score does not say that:
BM25Plus gives every function a positive score for a word that any of them has (the same extra for
each, so the order is right). It is used because BM25Okapi (the older catalog code's) gives a word found in half
of the functions or more a weight of zero or less in a catalog of one or two, so nothing is found there.
Scores order the results of one query; they do not compare between queries or catalogs.

The reuse stage searches with it (catalog_reuse.py; the mode is the session's reuse_search setting).
"""
from __future__ import annotations

import re
import unicodedata

from rank_bm25 import BM25Plus

from catalog_store import Store, StoreError

MODES = ("wide", "keywords")

# Words that say nothing about what a function does. Changing this list changes which functions reuse
# finds and in what order. Words that can change the meaning are searched, so they are NOT here:
# not, no, all, each, only, from, into, out, off, up, down, or, if, than, before, after, without, may ...
STOP_WORDS = frozenset("""
    a an and are as at be been being by can do does for has have in is it its of on so such
    that the their them then there these they this those to was we were which while will with you your
""".split())

WORD = re.compile(r"[^\W_]+")  # letters and digits of any language
EXTENSION = re.compile(r"\.[^.]*$")


def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text.replace("{rank}", " ")).casefold()
    return [w for w in WORD.findall(unicodedata.normalize("NFKC", text)) if w not in STOP_WORDS]


def _entries(store: Store, warnings: list[str]) -> list[dict]:
    """The latest version of each function that can be used, with its current labels."""
    out = []
    for name in store.function_names():
        try:
            f = store.get_function(name)
        except StoreError as e:  # damaged, or deleted since the names were read
            warnings.append(f"skipped: {e}")
            continue
        try:
            labels = store.function_labels(name)
        except StoreError as e:
            warnings.append(f"{name} is searched without its keywords and with the description it was saved with: {e}")
            labels = {"description": f["spec"].get("description")}
        keywords = labels.get("keywords")
        out.append({"name": name, "version": f["version"], "description": str(labels.get("description") or ""),
                    "keywords": [str(w) for w in keywords] if isinstance(keywords, list) else [],
                    "inputs": [str(i["example_file"]) for i in f["spec"]["inputs"]],
                    "outputs": [str(o["example_file"]) for o in f["spec"]["outputs"]]})
    return out


def _text(entry: dict, mode: str) -> str:
    parts = list(entry["keywords"])
    if mode == "wide":
        parts += [entry["name"], entry["description"]]
        parts += [EXTENSION.sub("", f) for f in entry["inputs"] + entry["outputs"]]
    return "\n".join(parts)


def search(store: Store, query: str, k: int = 5, mode: str = "wide", warnings: list[str] | None = None) -> list[dict]:
    """The k functions that fit the query best; [] if none has a word of it. Any text is a valid query."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")
    asked = words(query)
    if not asked:
        return []
    entries = _entries(store, [] if warnings is None else warnings)
    docs = [words(_text(e, mode)) for e in entries]
    known = set().union(*docs)
    asked = [w for w in asked if w in known]
    if not asked:  # also an empty catalog, or only functions without any words: BM25Plus cannot score those
        return []
    scores = BM25Plus(docs).get_scores(asked)
    hits = [(float(s), e) for s, e, d in zip(scores, entries, docs, strict=True) if not set(asked).isdisjoint(d)]
    hits.sort(key=lambda h: (-h[0], h[1]["name"]))
    return [{"name": e["name"], "version": e["version"], "score": s, "description": e["description"],
             "inputs": e["inputs"], "outputs": e["outputs"]} for s, e in hits[:max(k, 0)]]
