# Resolve prompt (Gate 2)

Adapted from CURATE-prototype `prompts/wca_prompts.py` `WCA_RESOLVE_PROMPT` and
`agents/wca.py` `wca_fca_node` (MIT, Copyright (c) 2026 Nolan Cutler; see NOTICE).

## Inputs

After `apply-candidates`, run `spec.py prompt-context --session <session> --stage resolve`. It returns
`workflow_json` (the skeleton with candidates applied — catalog renames done, code omitted),
`fca_candidates`, `user_models_section`, `context_files_section`, `feedback_section` and `today`
(the date relative phrases are read against).

## Prompt

The workflow skeleton has been reviewed. Now resolve the concrete data dependencies.

Today is {today}.

Current skeleton:
{workflow_json}

Candidate functions proposed by the MCA:
{fca_candidates}
{user_models_section}
{context_files_section}
{feedback_section}

The skeleton is a high-level outline with no I/O yet. Make it concrete now: define each
function's inputs and outputs, aligned with the catalog candidates above.

Produce a complete WorkflowSpec JSON:
```json
{
  "name": "...",
  "description": "...",
  "entry": "name_of_first_function",
  "folder": "workflow_folder_name",
  "compute_target": "GH",
  "data_store": "S3",
  "nodes": [
    {"name": "fn_a", "description": "...", "rank": 1, "inputs": [{"name": "input.csv", "type": "csv", "description": ""}], "outputs": [{"name": "output.csv", "type": "csv", "description": ""}], "dependencies": ["pypi_package"]}
  ],
  "edges": [...],
  "data_flow": [
    {"from_node": "fn_a", "to_node": "fn_b", "file": "concrete_filename.csv", "format": "csv", "folder": "workflow_folder_name"}
  ],
  "resolved_on": "{today}",
  "base_image": "python:3.13-slim",
  "date_ranges": [
    {"name": "winter", "start": "2024-12-01", "end": "2025-02-28", "nodes": ["download_station", "summarize_winter"],
     "source": "GHCN-Daily station USC00351862", "phrase": "this winter"}
  ],
  "assumptions": {
    "affects_results": [
      "\"extend that window by 30 days\" -> 30 days added after the end date, baseline only",
      "precipitation units -> tenths of mm in the data, converted to mm"
    ],
    "presentation": [
      "panel layout -> three panels stacked vertically, shared x-axis"
    ]
  }
}
```

Date ranges (the user sees them first among the assumptions at Gate 2): for EVERY step that
downloads or filters dated data, give the range as explicit ISO dates (both ends inclusive), with
the steps that use it in `nodes`, the dataset in `source`, and the user's words in `phrase`.
`name` is a short identifier (`winter`, `baseline`). Read relative phrases ("this winter", "last
year", "recent") against today ({today}) and set `resolved_on` to it. Choose a range the source
can already cover: it must end on or before today, and sources often publish weeks or months
late, so for "this winter" or "this year" prefer the most recent COMPLETE period with data and say
so in the assumption line. `[]` if no step uses dated data. Write each range into the affected
nodes' descriptions too, and state there that the step raises if a range has no observed values,
naming the range and the first and last dates in the data (never an empty or all-missing result).

Base image (`base_image`; the user sees it first among the assumptions at Gate 2): the image every
function runs on, with only its own pip packages installed on top. If the request, a standing
change request or a context file names one (e.g. "use python:3.12-slim", "run on
rocker/r-ver"), write exactly that registry name, without `docker://`. Otherwise leave the field
out: the base this workflow already had (`base_image` in the current skeleton) is kept, or the
default (python:3.13-slim) is used if it had none. To go back to the default when the user asks for
it, write `python:3.13-slim`. If a base is refused, keep the previous one: leave the field out, and
never write the default or another image in its place. Only public registry images
with Python 3 and pip are supported; never write a file path, a `file://` address or a name with
spaces. It is not an assumption line: do not repeat it in `assumptions`.

Assumptions (informational; the user sees them at Gate 2 and changes one by an ordinary change
request): list EVERY interpretation the design relies on that the user's request did not state
explicitly, one line each, `<sketch phrase or topic> -> <reading used>`, quoting the user's words
when there are any, in two groups, most consequential first within each:
- `affects_results` — anything that changes the numbers: time windows and their ends, date
  ranges and year boundaries, missing or flagged data, leap days, units and conversions,
  aggregation (mean vs median), time zones, thresholds, defaults chosen for anything ambiguous.
- `presentation` — how results look or are stored: plot layout and style, file formats, dpi,
  file names, the data source URL.
Write the same reading into the affected node's description so code generation follows it. Do not
list what the request states plainly. `[]` only if the request leaves nothing to interpret; the
field itself is required.

Rules:
- Every node MUST have concrete inputs and outputs (file names + formats) — no empty I/O.
- REUSE/catalog candidates run verbatim catalog code: keep their input/output COUNT and
  FORMATS, and keep their existing file names UNLESS an edge to/from an ADAPT node forces a
  rename for consistency (see below).
- ADAPT candidates will be REGENERATED. UPDATE their input/output file names to reflect the
  change described in that function's description / adaptation notes (e.g. a new date, region,
  dataset, or filename). Do NOT leave a stale name that contradicts the description (e.g. keep
  a stale date or label in a filename when the description specifies a different one).
- CONSISTENCY OVERRIDES EVERYTHING: for every edge, the producer's output name, the consumer's
  input name, and the data_flow "file" MUST be identical. If an ADAPT rename changes a file that
  a downstream catalog function consumes, rename that consumer's input to match too — this is
  safe because file names are passed as runtime arguments, not hardcoded in the function.
- CATALOG (verbatim reuse) functions have FIXED filenames in their code. On any edge touching a
  catalog node, set the shared file to the CATALOG function's actual input/output name, and make
  the new/adapt neighbor on the other end use that exact name. Catalog I/O names are authoritative;
  the generation agent reconciles neighbors against the real catalog code.
- User-provided nodes (shown in the "User-provided functions" block) keep their EXACT name and
  stay in the workflow — the MGA turns the attached code into a plain function. Give them
  concrete inputs/outputs like any node so data flows correctly.
- A node's NAME must describe what it does NOW. Verbatim-reuse (catalog) nodes keep their exact
  name. *(curate-skills: `merge-resolved` requires the node names to match the candidates
  exactly, so do not rename nodes here; a rename is a structural change for Gate 2.)*
- FOLDER: if a change request names the S3 folder (e.g. "use X as the folder", "don't use the
  default folder, use X"), SET the top-level "folder" field to that name AND use it for every
  data_flow entry's "folder" — this is the actual S3 prefix for external inputs and all data. Do NOT
  merely mention the folder in descriptions while leaving "folder" unchanged.
- dependencies lists ONLY third-party PyPI packages each function needs. NEVER list a workflow
  system (`faasr`, `FaaSr_py`, Pegasus — functions never import one) or standard-library modules
  (re, json, os, sys, collections, …).
  Functions run in minimal headless Linux containers with no display server or GUI/system
  libraries — when a package offers a headless or slim variant, pick it over the full build.
- PARALLELISM (rank): keep parallel steps as ONE node with "rank": N — never duplicate nodes, and
  do NOT add a separate fan-in node (the successor runs once automatically after all N instances).
  For a ranked node, its per-instance input/output filenames MUST contain a "{rank}" placeholder
  (e.g. "ranked_func{rank}.json") — at run time each instance is given its own copy, and its
  rank as params["rank"]. The single producer feeding a ranked node writes the whole family
  (base_1 … base_N), and the single successor after it reads all N. Edges stay simple:
  producer → ranked → successor (one edge each), never producer → ranked_1, producer → ranked_2.
  "{rank}" is the ONLY placeholder ever allowed in a filename — NEVER invent any other
  placeholder. When each instance of a ranked node handles a distinct category (e.g. one
  category per instance), number the files by rank ("result_{rank}.json", rank 1 = first
  category, …) and map rank → category inside the function code.
- HOW AN INPUT IS READ (optional fields on an input; omit them for the usual case):
  - `"kind": "folder"` — the step reads WHATEVER files exist whose names start with this name's
    prefix (the text before "{rank}"), as one directory it lists, instead of a fixed set of
    files. Use it when the request says to combine "all the …", "whatever … exist", or the
    number of files is not fixed by the design. Keep the producer's family name, e.g.
    `{"name": "counts_{rank}.json", "type": "json", "kind": "folder"}`. Without it, a step that is
    not ranked and reads a "{rank}" file gets the fixed LIST of every copy, which is right when
    the count is known.
  - `"read": "all"` — only for a RANKED step that needs EVERY copy of a "{rank}" file (not just
    its own), e.g. each instance compares its share with all the others. Without it, a ranked
    step reads only its own copy.
  - A step that reads "whatever files exist" may find some copies missing, but NEVER design
    "no files at all" as a valid case with an empty or zero result: no files means the earlier
    steps failed, and the step must raise. Do not write such a reading as an assumption.
  - A folder input holds EVERY file whose name starts with its prefix, so no other file in the
    workflow may start with that prefix (e.g. no `counts_summary.json` next to a
    `counts_{rank}.json` folder input): name the step's own output differently
    (`total_counts.json`). The build refuses such a workflow.
- EXACTLY ONE entry node: `entry` names the single node with no incoming edge. Every OTHER node
  MUST be reachable from `entry` via `edges`. A source/entry node MAY have inputs that no upstream
  node produces — these are EXTERNAL inputs the user places in S3 before the run; they need no
  data_flow edge. Keep external inputs intentional and minimal.
- REACHABILITY via trigger edges: invocation `edges` are what make a node run; they are SEPARATE
  from `data_flow`. A node that only produces data consumed downstream (no upstream node triggers
  it) is still unreachable unless something invokes it — add an incoming `edge` from the entry, or
  from the node that produces its input, EVEN IF no file is passed on that edge. Two nodes with no
  incoming edge = two entries = invalid.
- folder is a short, descriptive S3 prefix (no spaces).
- every `data_flow` entry MUST have a matching `edge` (same from_node/to_node), but an `edge` MAY
  exist with NO `data_flow` — a trigger-only edge that exists purely to make a node reachable. A
  data-flow edge's "file" must match the producing node's output name and the consuming node's
  input name.
- file names should be descriptive (e.g. "raw_input.csv" not "file1.csv").

## Output

Write ONLY the JSON object to `<session>/work/resolved.json`, then run
`spec.py merge-resolved --session <session> --json <session>/work/resolved.json`. The script restores
catalog/cached code and I/O, adds missing trigger edges, drops redundant ones and reports
`problems`. If any problem has severity `error`, fix `resolved.json` once and re-run
`merge-resolved`; if errors remain, show them at Gate 2.
