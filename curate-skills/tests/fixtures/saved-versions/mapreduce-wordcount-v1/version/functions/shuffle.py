"""shuffle: flatten the map partials Y_1..Y_N into one partition per reducer.

Collects the distinct words across all map partials, sorts them, and assigns
word j (0-based, sorted order) to partition (j mod M) + 1, where M is the
number of output paths (the reduce step's rank count). Each partition is a
JSON object word -> list of per-chunk counts (one entry per partial in which
the word appears, in partial order). Partitions with no word are written as
empty objects. Works for any vocabulary size.
"""

import json


def main(inputs: dict, outputs: dict, params: dict) -> None:
    in_paths = inputs["input1"]
    if isinstance(in_paths, str):
        in_paths = [in_paths]
    out_paths = outputs["output1"]
    if isinstance(out_paths, str):
        out_paths = [out_paths]

    if not in_paths:
        raise ValueError("shuffle: input1 (map partials word_counts) holds no files")
    if not out_paths:
        raise ValueError("shuffle: output1 (word partitions) holds no paths")

    partials = []
    for path in in_paths:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"shuffle: map partial {path} is not a JSON object")
        for word, count in data.items():
            if isinstance(count, bool) or not isinstance(count, int):
                raise ValueError(
                    f"shuffle: map partial {path} has non-integer count {count!r} for {word!r}"
                )
        partials.append(data)
        print(f"shuffle: read partial {path} with {len(data)} distinct words")

    words = sorted({w for p in partials for w in p})
    if not words:
        raise ValueError(
            f"shuffle: none of the {len(in_paths)} map partials in input1 contains any word"
        )

    m = len(out_paths)
    partitions = [dict() for _ in range(m)]
    for j, word in enumerate(words):
        part = j % m
        partitions[part][word] = [p[word] for p in partials if word in p]
        print(f"shuffle: word {word!r} -> partition {part + 1}")

    for i, (path, part) in enumerate(zip(out_paths, partitions), start=1):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(part, f, indent=2, sort_keys=True)
            f.write("\n")
        print(f"shuffle: partition {i}/{m}: {part}")

    if len(words) < m:
        print(f"shuffle: {m - len(words)} partition(s) received no word (written empty)")
