"""split: partition the input text into N contiguous, near-equal word batches.

N is the number of output paths (one per map instance). Batch sizes differ by at
most one; earlier batches take the extra words. Words are never split.
"""


def main(inputs: dict, outputs: dict, params: dict) -> None:
    in_path = inputs["input1"]
    out_paths = outputs["output1"]
    if isinstance(out_paths, str):
        out_paths = [out_paths]
    n = len(out_paths)
    if n < 1:
        raise ValueError("output1 holds no chunk paths; cannot split into 0 batches")

    with open(in_path, "r", encoding="utf-8") as f:
        words = f.read().split()

    if not words:
        raise ValueError(f"input text {in_path} contains no words")

    total = len(words)
    base, extra = divmod(total, n)
    print(f"split: {total} words into {n} batches (base {base}, {extra} with one extra)")

    start = 0
    for i, path in enumerate(out_paths):
        size = base + (1 if i < extra else 0)
        chunk = words[start:start + size]
        start += size
        with open(path, "w", encoding="utf-8") as f:
            f.write(" ".join(chunk))
            if chunk:
                f.write("\n")
        print(f"split: chunk {i + 1} -> {len(chunk)} words")

    if start != total:
        raise RuntimeError(f"split wrote {start} words but input has {total}")
