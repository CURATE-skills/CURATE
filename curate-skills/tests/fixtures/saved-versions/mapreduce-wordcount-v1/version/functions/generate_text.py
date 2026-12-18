"""generate_text: create the W-word input text for the MapReduce word count.

Dataset generation (the only vocabulary-specific step): W words drawn evenly from the
vocabulary [cat, dog, bird, horse, pig], shuffled randomly, written as a single line of
UTF-8 text with words separated by single spaces.
"""

import random

DEFAULT_W = 5000
DEFAULT_VOCABULARY = ["cat", "dog", "bird", "horse", "pig"]


def main(inputs: dict, outputs: dict, params: dict) -> None:
    params = params or {}
    total_words = int(params.get("W", DEFAULT_W))
    vocabulary = list(params.get("vocabulary", DEFAULT_VOCABULARY))
    seed = params.get("seed")  # None by default: a different order every run

    if total_words <= 0:
        raise ValueError(f"W must be a positive integer, got {total_words}")
    if not vocabulary:
        raise ValueError("vocabulary must contain at least one word")
    if len(set(vocabulary)) != len(vocabulary):
        raise ValueError(f"vocabulary contains duplicate words: {vocabulary}")
    for word in vocabulary:
        if not word or any(ch.isspace() for ch in word):
            raise ValueError(f"vocabulary word must be non-empty without whitespace: {word!r}")

    base, remainder = divmod(total_words, len(vocabulary))
    words = []
    counts = {}
    for i, word in enumerate(vocabulary):
        n = base + (1 if i < remainder else 0)
        counts[word] = n
        words.extend([word] * n)

    rng = random.Random(seed)
    rng.shuffle(words)

    out_path = outputs["output1"]
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(" ".join(words))

    print(f"generate_text: wrote {len(words)} words ({len(vocabulary)} distinct) to {out_path}")
    print(f"generate_text: counts {counts}, seed={seed}")
