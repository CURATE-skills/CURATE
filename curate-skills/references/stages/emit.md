# Stage: emit (workflow draft, validation) → Gate 4

Paths below are relative to `<plugin>`; `spec.py …`, `emit.py …`, `catalog.py …` are the script
shorthand.

Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable assignments, no `&&` chains, no subshells.

Precondition: `spec.py begin --session <session> --stage emit` returned `ok` (it checked that every
function has code generated for the current spec). If the run is already at `gate4`, skip to
step 3.

1. `emit.py bundle --session <session>`. It writes the **workflow draft**, `<session>/draft/`
   (`workflow.yml` in CWL, `inputs.yml`, `functions/`), built from the approved spec by code; never
   write or edit CWL yourself. It validates the draft: the CWL validator, then each target's builder
   in memory (the FaaSr workflow, checked like a FaaSr bundle; the Pegasus workflow), recorded
   side by side, e.g. `cwl: passed, faasr: passed (structural), pegasus: refused (…)`. A target
   that refuses the draft does not fail validation (the other one, or no deploy, may still take
   it); Gate 4 shows both results. It records `draft_dir` and the validation with the spec's hash,
   and moves the run to `gate4`. It refuses to write anything if a secret
   value would leak.
   If `draft.problems` is not empty, the spec cannot be expressed as a workflow (each problem says
   why, e.g. a step that depends on two steps' results): show them at Gate 4 and ask for a change.
2. If `validation.ok` is false and `spec.py status` shows `auto_emit_retries` = 0:
   `spec.py directive --session <session> --gate emit --text "workflow validation failed: <error>"` (the
   run goes back to `reuse`), then finish as `gates.md` "After the gate decision" says. Otherwise
   show the error at Gate 4 and ask.
3. **Gate 4**: `spec.py show --session <session> --gate 4`, print its `markdown` verbatim as a message — never re-formatted (the user does not see tool results) — then its `review_line` (`Full review: <path>`) on its own line. **Print the content first, then ask; never ask before printing it**
   with AskUserQuestion — the returned `question`, `header` and `options`, no previews. Use the
   options exactly as returned: **Approve & deploy to FaaSr (cloud)** / **Approve & run on Pegasus
   (<where> · N images from <base>)** / **Approve, no deploy** / **Stop here**; when the workflow
   cannot run on Pegasus, the Pegasus option reads **Approve & run on Pegasus (not available:
   <short reason>)** —
   every time, also after a change request or a question from the user
   (`<plugin>/references/gates.md`, "Asking at a gate").
   - Approve & deploy to FaaSr (cloud) → `spec.py approve --session <session> --gate 4 --deploy yes` (the
     run goes to the deploy stage, which asks again before each of its four steps).
   - Approve & run on Pegasus (<where> · N images from <base>), or (not available: …) → `spec.py
     approve --session <session> --gate 4 --deploy pegasus` (the run goes to the deploy stage). If
     it is refused, show the `error` exactly (it names why the workflow cannot run on Pegasus, as
     the Gate 4 content did) and ask again. There is no image choice here: each step runs in an
     image built from the workflow's base image (chosen at Gate 2) and its own pip packages; a
     different base means going back to Gate 2, which makes a new version.
   - Approve, no deploy → `spec.py approve --session <session> --gate 4 --deploy no` (straight to
     finalize, as before).
   - **Approving publishes the draft** as the workflow's next version, `<name>-v<N>`, in
     `<project>/workflows/<name>-v<N>/` (read-only; never edited). The number is taken when it is
     approved, under the catalog's lock, after this project's versions and every version and
     reservation of the name in the catalog, and it is reserved there
     (`<catalog>/workflows/<name>/reserved/v<N>/`), so no other project or session can publish the
     same ID. The workflow ID Gate 4 shows is **provisional** (marked so). If the catalog cannot be
     used (busy, not writable, a newer format, no catalog folder) the approval is refused and nothing
     is published: tell the user the `error` and that they can approve again once it is fixed.
     Two answers can come back instead, with nothing published; ask, then repeat the same `approve`
     with the answer:
     - the `error` says the workflow is **identical to an existing version** → AskUserQuestion,
       header "Duplicate": **Keep both (a new version)** → add `--on-duplicate keep`; **Use
       `<that version>`** (drop the new one) → add `--on-duplicate drop`.
     - the `error` says the **workflow name is already used** and this run is not a new version of
       it → ask as in the skeleton stage's step 0 ("Name taken"), record it with `spec.py set-name`,
       then approve again.
   - After any approval: tell the user in one line `Published <workflow_id> (<version_dir>)` from
     the result (for FaaSr, the bundle is built next: `<version_dir>/runs/<run-id>/bundle/`), and
     that the number is reserved in the catalog (`reserved`). If the result has an `id_note` (the
     final ID differs from the provisional one Gate 4 showed), say it verbatim.
   - Changes → classify with `<plugin>/references/prompts/classify.md`, then
     `spec.py directive --session <session> --gate 4 --text "<verbatim>" --structural true|false`.
     On `cap_reached`, follow `gates.md` "Cap".
   - Stop (the **Stop here** option, or the user typed "stop") → `spec.py set-stage --session <session>
     --stage stopped`.
4. Finish as `gates.md` "After the gate decision" says.
