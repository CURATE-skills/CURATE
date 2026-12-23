# Stage: finalize (summary, save to the catalog) → Gate 5

The local stand-in for CURATE's post-run Workflow Deployment Agent (the original's Gate 5
`save [functions|workflow|both]`, `orchestrator.py` 173-226 `_do_save`). v1 and v2 do not deploy.
`spec.py …`, `catalog.py …`, `catalog_save.py …` are the script shorthand.

The catalog has two layouts for now. `catalog_save.py` writes the verified functions, and the workflow,
to the new one, which reuse reads; `catalog.py` still writes the older one beside it, for the older
catalog commands. A save does both.

In the new layout a workflow version holds no code: its `uses.json` names the function version each step
was saved as (with its code and interface hashes), and its `approved.json` is the project's without the
code. So a workflow is saved only with **all** its functions, saved first: if one step is not saved (not
verified, skipped, refused, or its save failed), nothing of the workflow is written, and the functions
that were saved stay. Its version is the one Gate 4 published and reserved in the catalog; saving it
replaces the reservation. If the catalog has that version already, with the same files and code, nothing
is written; with other content (another project published the same ID before Gate 4 reserved numbers) the
save is refused and says which project it came from, as it is when another project holds the number.

A step reused from the catalog and still unchanged (its code and interface have the hashes of the
version it came from) is **linked**: nothing is written, not even its description or keywords, unless
the user edits them at Gate 5. Any other step that is saved, or found again as an existing version, has
a description written to the catalog, chosen in this order:
1. the user's edit in this session (Gate 5, "Other");
2. a description edited by hand in the catalog earlier: kept;
3. for a step adapted or changed from an existing function (adapted from a catalog function, from an
   entry of the older layout, or from this session's earlier code; or reused and changed): what Claude
   wrote at step 1, else the catalog's current description, else its origin's; only if there is none,
   the session's, which the preview says may still contain the change it was asked for;
4. for any other step: its description in the session.

The session's description of an adapted step is never used while there is another: it may be the
adaptation note, and a note is not a catalog description. The note is kept with the new version instead
(`meta.json` `change_note`), and the preview shows it as "what changed".

Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable assignments, no `&&` chains, no subshells.

`<session>` is the /curate session; `<run>` its run's `<workflow-id>/<run-id>` (`spec.py status
--session <session>` shows it as `reference`), if it deployed.

Precondition: `spec.py begin --session <session> --stage finalize` returned `ok` (it checked that the
workflow draft was validated and built from the current spec, and Gate 4 published it).

**A run started with `--start-at deploy`** (no session; `spec.py show --run <run> --gate 5` returns
`execution_run: true`): print its `markdown` verbatim and its `review_line`, do step 2 if it
applies, then `spec.py set-stage --run <run> --stage done`. There is no question and nothing is
saved: the version was published (and saved) by the session that approved it. Steps 1, 3-6 do not apply.

**Pegasus runs: keep the images block.** Gate 5's `markdown` has an "Images:" line with one line per
image under it. Whenever you summarize the run, also in the last message after Gate 5, copy that line
and the indented per-image lines under it verbatim: never drop, shorten, merge or reword them, and never give only the
counts. (A run from before step images has a single "Image:" line: copy that one.)

1. **Keywords, then the Gate 5 content.** First `catalog_save.py plan --session <session>`. For each
   step in its `needs_keywords` (skip this if there are none), write 4 to 10 keywords from the step's
   name, description, files and code (`<session>/functions/<step>/`):
   - single words someone would search for this function by: what it does, how, and common other
     words for it;
   - a word's different forms where people use both (`count`, `counts`): the search does not know
     that they belong together;
   - not words that only describe its input data (for a step that adds up word counts: `sum`,
     `totals`, `combine`, but not `word`, `counts`);
   - no names, places, dates, station IDs or numbers of this one workflow.
   For each step in its `needs_description` (adapted or changed from an existing function), write what
   the function does **now**, in 1 to 3 sentences, from its code (`<session>/functions/<step>/`), the
   description of what it came from (`description`) and what it was asked to change (`note`; it is kept
   separately). Describe what the function does now, as if it had been written this way from the start.
   Never word it as a request or a change (no "put", "change", "now", "instead of"). Include a changed
   detail only if it helps someone decide whether to reuse the function.
   Write both to `<session>/work/catalog-save.json` as `{"keywords": {"<step>": ["…"]}, "descriptions":
   {"<step>": "…"}}` and run `catalog_save.py set --session <session> --json <that file>`. If it refuses
   them, correct them and run it again. Do not ask the user about them now: the preview shows them.

   Then `spec.py show --session <session> --gate 5`. Print its `markdown` verbatim as a
   message — the session summary (for a deployed session, its run's monitor result, and the note that output
   correctness is not judged) and **what would be saved**: the catalog folder, `Plan <id>`, how many
   functions are new, new versions, already there, linked, skipped; each function that writes something
   (with what changed, its keywords and description, and where that description comes from); the steps
   linked unchanged and the skipped ones on one line each; edits that no longer apply; the workflow; one
   line about the older layout. Descriptions are shortened there; the review file has them in full. Then
   print its `review_line` (`Full review: <path>`) on its own
   line. **Print the content first, then ask; never ask before printing it.** (If the preview says
   it could not run, use `catalog.py save-functions --session <session> --only-verified --dry-run` and
   `catalog.py save-workflow --session <session> --dry-run` and tell the user the same things.)
2. **Unconfirmed match.** If `monitor.py status --run <run>` shows `result` `success_unconfirmed`
   and `accepted` is empty, ask first, with AskUserQuestion — question "Some Actions runs were
   matched to this invocation by time only. Accept them as this run's?", header "Gate 5", options
   **Accept the unconfirmed match** / **Stop here**. Only after Accept: `monitor.py
   accept-unconfirmed --run <run> --confirmed`. Stop → `spec.py set-stage --session <session> --stage
   stopped` (a run started with `--start-at deploy`: `--run <run>`). Saving is refused until it is accepted.
3. **Names.** For each of the plan's `questions` (`catalog_save.py plan`), ask with AskUserQuestion: the
   returned `question`, header "Same name", and the options' labels (for "Save under another name"
   the user types the name in "Other"). Write each option's `answer` to the file's `answers`
   (`{"answers": {"<step>": "new_version"}}`, `"skip"`, or `{"name": "<name>"}`), run `catalog_save.py set`,
   and print step 1's content again. Never choose an answer yourself. If the user wants to save
   nothing, skip this step.
4. **Gate 5 — ask** with AskUserQuestion whenever it is available (also if the user first asked
   something else): the returned `question`, `header` and `options`, no previews. The options are
   what can be saved now: **Save functions only** (if at least one function can be saved), **Save
   functions and workflow** (if the workflow can be saved), **Don't save**, and **Stop here** only when
   nothing can be saved. Chat only without the tool. Never save without an explicit answer.
   **"Other" never saves anything by itself.** Write the user's text verbatim to
   `<session>/work/gate5-other.txt` and run `catalog_save.py edit --session <session> --file <that file>`
   (never pass the text as an argument). It makes the edits the text names, one per line:
   `description for <step>: <text>`, `keywords for <step>: word, word`, `description for the
   workflow: <text>`; the user's edit always wins and is kept on later saves. If it says `not_an_edit`,
   nothing was changed: answer what the user asked or wanted. If it refuses an edit, tell the user why.
   In every case print step 1's content again and ask again.
5. **Save** what was chosen. First `catalog_save.py save --session <session> --plan <id>`, with the plan
   ID that was printed: for **Save functions only** as it is, for **Save functions and workflow** with
   `--workflow` (it saves the functions first, then the workflow). If it says that something changed,
   print step 1's content again and ask again. For any other problem tell the user what its `saved`,
   `failed`, `not_tried` and `workflow` (`reason`) say; once the cause is gone the same steps can be run
   again (what was saved is kept).
   Then the older layout: `catalog.py save-functions --session <session> --only-verified`, and for
   **Save functions and workflow** also `catalog.py save-workflow --session <session>`. Only verified
   functions are saved: stub test `passed`, or `reused`. The workflow is saved as exactly the version
   Gate 4 published (`workflow_id`); a version already there is not stored twice (`already_in_catalog`).
   What the older layout refuses never undoes or stops the save above: report it in one line.
6. **Report** the ids stored and anything skipped, from both layouts (the new one's functions as
   `<name>@v<N>`, its workflow as the workflow ID, saved or already there), then
   `spec.py set-stage --session <session> --stage done`. For a Pegasus run, include the images block
   verbatim (above). Mention that later runs using the same catalog folder can reuse these functions.

Entry metadata (from the original `_do_save`): the function spec (run-only fields dropped);
keywords = the name split on `_` plus the first five words of the description; provenance
`workflow:<workflow name>`; usage count 0. A workflow entry is upserted by name. That is the older
layout; in the new one a function has the keywords of step 1 (its name and packages if none were
written) and records the workflow version it came from.
