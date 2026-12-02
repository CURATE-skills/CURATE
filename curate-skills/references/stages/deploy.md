# Stage: deploy (FaaSr on GitHub Actions, four confirmed steps)

Paths below are relative to `<plugin>`; `spec.py …`, `deploy.py …` are the script shorthand.

Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable assignments, no `&&` chains, no subshells.

`<run>` is the run's `<workflow-id>/<run-id>`: for a session that reached this stage, `spec.py status
--session <session>` shows it as `reference`; a run started with `--start-at deploy` is its own. Every
command below takes it as `--run <run>` (spec.py too: it acts on the session the run belongs to).

Precondition: `spec.py begin --run <run> --stage deploy` returned `ok` (Gate 4 was approved with
**Approve & deploy to FaaSr (cloud)**, and the bundle was built then from the published version,
into `<project>/workflows/<workflow-id>/runs/<run-id>/bundle/` (under `.curate/workflows/` for a
version published there before the current layout) with its `manifest.json`;
every step checks that the bundle comes from the approved version and has not changed since. A run
approved before workflow versions is refused, with what to do: start a new run from it at emit).

**Pegasus runs:** if `spec.py status --run <run>` shows `deploy_choice` `pegasus`, this file does
not apply (and `deploy.py` refuses the run): follow `<plugin>/references/stages/deploy-pegasus.md`
instead.

Deploying writes to the user's GitHub repo and starts a workflow on their account. **Each of the
four steps is the user's decision, asked right before it runs.** A yes to one step is never a yes
to the next, and nothing said earlier ("deploy it all", "don't ask me") replaces asking.

## Credentials

`deploy.py` reads them itself, from the environment or else from `~/.config/curate/.env` (CURATE's
names: `GH_PAT` or `gh auth token`, `FAASR_GH_USERNAME`, `FAASR_ACTION_REPO`, `FAASR_ACTION_BRANCH`,
`FAASR_S3_*`, `S3_AccessKey` / `S3_SecretKey` or their upper-case spellings). Never read, print,
echo or ask for a credential, never open a `.env` file, and never put a value on a command line.
If the preflight says one is missing, tell the user which name is missing and that it goes in
`~/.config/curate/.env` (copied from the plugin's `.env.template`; `/curate-skills:curate-doctor
--deploy` checks it). deploy.py reads the file on every call, so no restart is needed; then stop
(step 4).

## Before the first step: permission for later turns

Only if `deploy.py status --run <run>` shows no step done yet: `allow_deploy.py --check`
(read-only; the same check as doctor). If `ok` is false, ask once with AskUserQuestion — question
`Deploy needs permission to run its GitHub scripts in later turns. Add it to your settings?`,
header `Permission`, options **Yes** / **No**:
- **Yes**: show this line exactly, for the **user** to type into Claude Code (the returned
  `command`, e.g. `! uv run --quiet <plugin>/scripts/allow_deploy.py`). **Never run it yourself**,
  by any means. Say it adds two rules to `~/.claude/settings.json`, backs the file up and shows
  the change, and the returned `takes_effect`. Wait for the user's next message, then go on.
- **No**: go on, and tell the user in one line each: in auto mode, deploy will stop after the
  first step (auto mode blocks its later commands); manual mode (Shift+Tab) asks before each
  command instead.

Never edit a settings file yourself.

## 0. One deployment per version

A version is deployed once, named after its workflow id (plus `CURATE_DEPLOY_NAME_SUFFIX` if set):
its function files and Actions files, with a marker `workflows/<name>/deployment.json` saying which
version it is. Each run adds only its own payload `workflows/<name>/<run-id>.json` and S3 folder
`<name>/<run-id>/`. When the repo already has this version's deployment, byte-identical, publish and
register reuse it and write nothing (the preflight says so; their plan says "nothing is written").
Each step is still asked, as below.

## 1. Preflight (read-only)

`deploy.py preflight --run <run>`. **Print its `summary` exactly as a message** (the user does not
see tool results; never re-format it). It says the deploy name, then every file it writes on
GitHub (the version's deployment, and this run's payload) and the S3 folders the run writes, one
line each with its state. The comparison of the
deploy copy with the approved bundle runs silently: only a field outside the allowed changes
(placeholders, the deploy name, per-deployment paths) shows, as a problem. The full comparison is
in the run's `deploy/preflight-diff.md`; show it only if the user asks.
If `ok` is false: say the deploy cannot start, list the `problems` exactly, and stop (step 4).
Two of them name their own way out:
- **the deployment was made from another version**: the problem lists the ways out (teardown from
  the project that made it, update-deployment if it really is this version, or a suffix). Tell the
  user; do nothing yourself.
- **the deployment is this version but its files differ** (edited or missing in the repo): offer to
  re-push them with section 6. Only after the user's yes there, run the preflight again.

## 2. The four steps

`deploy.py status --run <run>` → `next_step` (publish, upload, register, invoke; finished steps
are skipped). For that step:

1. `deploy.py <step> --run <run>` **without** `--confirmed`. It writes nothing and returns
   `needs_confirmation` with a `plan` (`what`, `repo`, `branch`, `paths`). If it returns
   `problems` instead, show them exactly and stop (step 4).
2. Tell the user, in your message, step N of 4: the plan's `what`, the repo and branch, and every
   path in `paths`.
3. Ask with AskUserQuestion — question `Deploy step N/4: <what>?`, header `Deploy N/4`, options
   **Yes, <step>** and **Stop here**. Without AskUserQuestion (a headless run), ask in chat and
   end your turn; only the user's next message can be the answer.
4. Only if the user chose **Yes** for this step in their answer just now:
   `deploy.py <step> --run <run> --confirmed`. Anything else is not a yes: **Stop here** → step 4
   below; a question → answer it, then ask again (3).
5. Show the result as the returned `progress` line, exactly (e.g. `published · uploaded`), then
   go back to `deploy.py status` for the next step. After invoke, also print the returned
   `message` (the deploy name and `invocation_id`); the run moves on to `monitor`, which checks
   the Actions runs, FaaSr logs and outputs read-only.

Never pass `--confirmed` without the user's yes to that step in their latest answer, and never
pass `--overwrite-own-deploy` unless the user chose it (below).

## 3. When a step fails

The run stays at `deploy`. Show the `error` exactly. What the step already wrote is in the run's
deploy log; running that step again is refused while those files exist, unless the user agrees to
overwrite this run's own files. Ask with AskUserQuestion — **Retry, overwriting this run's own
files** / **Stop here** — and only after the first, repeat the step (from 2.1) with
`--overwrite-own-deploy` added to both calls. It never allows anything else: other deployments,
CURATE's files and paths not in this run's deploy log stay refused.

## 4. Stopping

`spec.py set-stage --run <run> --stage stopped`; print its `stop_message` exactly (`/curate
--resume` first; the curate-deploy command after it continues with the next unfinished step, the
finished ones are recorded and skipped). Nothing is undone.

## 5. Done

Finish as `<plugin>/references/gates.md` "After the gate decision" says; `spec.py next` names
`curate-monitor`.

## 6. Re-pushing a version's deployment (only when the preflight said its files differ)

Ask with AskUserQuestion — question `The deployment of <workflow-id> in the repo differs from the
version. Re-push its files?`, header `Update`, options **Re-push the version's files** / **Stop here**.
Only after the first: `deploy.py update-deployment --workflow <workflow-id>` **without**
`--confirmed` (it checks every function's `main()` against the version, compares each file, writes
nothing); show its `plan` (`what`, `paths`) or its `problems` exactly. Then ask once more —
question `Re-push <n> file(s) to <repo>?`, header `Update`, options **Yes, re-push** / **Stop here** —
and only after **Yes, re-push**: the same command with `--confirmed`. Print its `message` and go back
to 1 (preflight). It never touches run payloads or S3, and refuses a deployment of another version.
