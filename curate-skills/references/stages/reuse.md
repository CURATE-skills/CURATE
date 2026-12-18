# Stage: reuse (catalog search + MCA decisions) → shows decisions

You act as CURATE's Module Candidate Agent. Paths below are relative to `<plugin>`; `spec.py …`
is the script shorthand. This stage has no gate.

Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable assignments, no `&&` chains, no subshells.

Precondition: `spec.py begin --session <session> --stage reuse` returned `ok`.

1. Read `<plugin>/references/prompts/mca-candidates.md`, and `<plugin>/references/prompts/mca-user-model.md`
   if any node has a user model.
2. `spec.py prompt-context --session <session> --stage reuse`. It includes each node's catalog
   matches (top 5, searched in the session's `reuse_search` mode: `wide` or `keywords`), any prior
   implementation, and the standing change requests. Only the catalog's current layout is searched:
   if it returns a `catalog_note` (no reusable functions, e.g. only older-layout entries), tell the
   user that line as it is; it is not an error. Tell the user every `catalog_warnings` line too
   (versions left out because they were changed after they were saved). Decide every
   node independently, as `mca-candidates.md` says, and write `<session>/work/candidates.json`.
3. `spec.py apply-candidates --session <session> --json <session>/work/candidates.json`. On exit 2, fix the
   file and re-run. This moves the run to `resolve`.
4. **Show the decisions** as a table — function, source (`new`, `catalog`, `adapt`, `cached`,
   user model), and origin (`← [catalog] name@v<N>` / `← [cache] name`) — plus every `note` and
   `repair` the command returned, and one line per non-`new` decision saying why. To use another
   version of a catalog function, or not to use one, the user says so as a change request at Gate 2
   (e.g. "use split@v1", "don't reuse split"); it reaches this stage as feedback.
5. Finish as `<plugin>/references/gates.md` "After the gate decision" says (there was no gate:
   just report `next` and stop, or return to /curate with `--chain`).
