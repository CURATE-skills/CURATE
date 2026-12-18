"""reduce: sum the per-chunk counts of each word in this reducer's partition.

Input is a JSON object word -> list of per-chunk integer counts (written by
shuffle). Output Z_i is a JSON object word -> total count. An empty partition
(a valid shuffle result when there are fewer words than reducers) yields an
empty object. Works for any vocabulary size and frequency.
"""

import json


def main(inputs: dict, outputs: dict, params: dict) -> None:
    rank = params.get("rank")
    max_rank = params.get("max_rank")
    in_path = inputs["input1"]
    out_path = outputs["output1"]

    with open(in_path, "r", encoding="utf-8") as f:
        partition = json.load(f)
    if not isinstance(partition, dict):
        raise ValueError(f"reduce (rank {rank}/{max_rank}): partition {in_path} is not a JSON object")

    totals = {}
    for word, counts in partition.items():
        if not isinstance(counts, list):
            raise ValueError(
                f"reduce (rank {rank}/{max_rank}): counts for {word!r} is not a list: {counts!r}"
            )
        for c in counts:
            if isinstance(c, bool) or not isinstance(c, int):
                raise ValueError(
                    f"reduce (rank {rank}/{max_rank}): non-integer count {c!r} for {word!r}"
                )
        totals[word] = sum(counts)
        print(f"reduce (rank {rank}/{max_rank}): {word!r} = {' + '.join(map(str, counts)) or '0'} = {totals[word]}")

    if not totals:
        print(f"reduce (rank {rank}/{max_rank}): partition is empty; writing empty result")

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(totals, f, indent=2, sort_keys=True)
        f.write("\n")
    print(f"reduce (rank {rank}/{max_rank}): wrote {len(totals)} word total(s)")
