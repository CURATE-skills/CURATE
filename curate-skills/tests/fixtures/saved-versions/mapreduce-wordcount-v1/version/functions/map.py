"""map: count how often each word occurs in this rank's text chunk (Y_i).

Splits the chunk on whitespace, counts every distinct exact (case-sensitive)
token, and writes a JSON object word -> count with sorted keys. Works for any
vocabulary; an empty chunk yields an empty object.
"""

import json
from collections import Counter


def main(inputs: dict, outputs: dict, params: dict) -> None:
    rank = params.get("rank")
    max_rank = params.get("max_rank")
    in_path = inputs["input1"]
    out_path = outputs["output1"]

    with open(in_path, "r", encoding="utf-8") as f:
        words = f.read().split()

    counts = Counter(words)
    result = {word: counts[word] for word in sorted(counts)}

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, sort_keys=True)
        f.write("\n")

    print(
        f"map rank {rank}/{max_rank}: {len(words)} words, "
        f"{len(result)} distinct -> {result}"
    )
