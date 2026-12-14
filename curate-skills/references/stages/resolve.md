# Stage: resolve (WCA pass 2: files, data flow, packages) → Gate 2

You act as CURATE's Workflow Composition Agent again. Paths below are relative to `<plugin>`;
`spec.py …` is the script shorthand.

Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable assignments, no `&&` chains, no subshells.

Precondition: `spec.py begin --session <session> --stage resolve` returned `ok`. If the run is already
at `gate2`, skip to step 4.

1. Read `<plugin>/references/prompts/wca-system.md` and `<plugin>/references/prompts/wca-resolve.md`.
2. `spec.py prompt-context --session <session> --stage resolve`; write the complete WorkflowSpec to
   `<session>/work/resolved.json` as `wca-resolve.md` says.
3. `spec.py merge-resolved --session <session> --json <session>/work/resolved.json`. If any problem has
   severity `error`, fix `resolved.json` once and re-run; if errors remain, show them at Gate 2.
   If it refuses the `base_image`, keep the previous one; never put another image (or the default)
   in its place: remove the field (the base the workflow had is kept; the default only if it had
   none), re-run, and before the Gate 2 content tell the user in one line that the base they named
   was refused and why (the returned error, verbatim).
4. **Gate 2**: `spec.py show --session <session> --gate 2`, print its `markdown` verbatim as a message — never re-formatted (the user does not see tool results) — then its `review_line` (`Full review: <path>`) on its own line. **Print the content first, then ask; never ask before printing it**
   with AskUserQuestion — the returned `question`, `header` and `options`, no previews — every time, also after a change request or a
   question from the user (`<plugin>/references/gates.md`, "Asking at a gate").
   - Approve → `spec.py approve --session <session> --gate 2`.
   - Changes → classify with `<plugin>/references/prompts/classify.md`, then
     `spec.py directive --session <session> --gate 2 --text "<verbatim>" --structural true|false`.
     If it returns `cap_reached`, follow `gates.md` "Cap".
   - Stop → `spec.py set-stage --session <session> --stage stopped`.
5. Finish as `gates.md` "After the gate decision" says. After a change request the next skill
   is curate-skeleton (structural) or curate-reuse (functional).
