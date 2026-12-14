# curate-skills

A Claude Code plugin that turns a plain-language description of a scientific workflow into a
workflow that runs on [FaaSr](https://faasr.io) or [Pegasus](https://pegasus.isi.edu), written as a
CWL `workflow.yml`.

**What it is.** A pipeline of stages — skeleton → reuse → resolve → generate → emit → (deploy →
monitor) → finalize — that stops at **human approval gates** after each stage. Functions are
generated one at a time by a subagent and stub-tested locally (called on local copies of their
input files, in an isolated environment) before you see them. Verified functions go into a
catalog that later runs reuse.

### Skills

| Skill | What it does |
|---|---|
| `/curate-skills:curate` | Runs the full pipeline, stopping at each gate |
| `/curate-skills:curate-skeleton` | Turns the sketch into an outline: steps, order, ranked steps (Gate 1) |
| `/curate-skills:curate-reuse` | Searches the catalog; decides reuse, adapt or new for each step |
| `/curate-skills:curate-resolve` | Adds the details: input/output files, data flow, packages, and the date ranges dated data uses, read against the day it ran (Gate 2) |
| `/curate-skills:curate-generate` | Writes and tests each function (Gate 3) |
| `/curate-skills:curate-emit` | Writes and validates the CWL workflow draft (`workflow.yml`); the target's bundle is built at deploy (Gate 4) |
| `/curate-skills:curate-deploy` | Deploys the workflow to FaaSr (your repo and bucket) or runs it on Pegasus, asking before each step; the target's bundle is built at deploy (optional) |
| `/curate-skills:curate-monitor` | Watches a deployed or Pegasus run until it succeeds, fails or times out |
| `/curate-skills:wda-finalize` | Summarizes the run and saves verified functions to the catalog (Gate 5) |
| `/curate-skills:curate-catalog` | Inspects and manages the catalog: where, list, search, import, export |
| `/curate-skills:curate-doctor` | Checks your setup (deploy settings with `--deploy`, the Pegasus target with `--pegasus`) |

Internal, not run directly: the `curate-mga` subagent writes each function, with the
`function-reference` skill preloaded. Every function is a plain `main(inputs, outputs, params)`
on local paths, so the same code runs on FaaSr and on Pegasus.

## Requirements

- macOS or Linux (tested on macOS).
- [Claude Code](https://code.claude.com) (tested on 2.1.318).
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) (tested 0.13.1). 
- `python3` 3.9 or newer
- `git`, to clone this repository.
- Only for FaaSr: a GitHub account and an S3 bucket (see [Deploy to FaaSr](#deploy-to-faasr-optional)).
- Only for Pegasus: Pegasus and HTCondor (see [Run on Pegasus](#run-on-pegasus-optional)).

## Install

```bash
git clone https://github.com/CURATE-skills/CURATE.git
```

The plugin is the `curate-skills/` folder inside the clone. Add an alias to `~/.zshrc` (or
`~/.bashrc`), with the **absolute** path to that folder (twice), then open a new terminal:

```bash
alias curate='CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 claude --add-dir /absolute/path/to/CURATE/curate-skills --plugin-dir /absolute/path/to/CURATE/curate-skills'
```

`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` is required: generation spawns one subagent per function
and must wait for each; with background tasks on, the session stalls after every function. The
variable also turns off background Bash commands and Ctrl+B for that session.

`--add-dir` gives Claude access to the plugin folder, so it can read the stage guides there without
asking each time. Keep it before `--plugin-dir`: it takes a list of folders, so text typed right
after it would be read as one.

Start Claude Code with `curate` in the folder where you want the run's files, then check the
setup:

```
/curate-skills:curate-doctor
```

Every line should say `ok` (a `warn` about `.curate/` in `.gitignore` is advice). Each `FAIL`
line says what to fix. On the first run `uv` downloads Python 3.13 and the packages.

## Quick start

A **sketch** is a plain-language description of the workflow you want. Start `curate` in an empty
folder, then:

### Run your own workflow

This command runs the entire pipeline (sketch → outline → reuse → design → code + tests → workflow draft →
[deploy → monitor, if you choose it at Gate 4] → catalog), stopping at each gate for your review
(see [Gates](#gates)).

```text
/curate-skills:curate <your sketch>
```

Each workflow is published in `workflows/<name>-v<N>/` in the folder you started in, and each run
of it (an execution) gets `runs/<run-id>/` there, with its results in `outputs/`. The /curate
session itself lives in `.curate/sessions/` (see [Where files live](#where-files-live)).

### Not sure what to try? Use the weather example

A weather visualization workflow on real NOAA data (Corvallis, Oregon: this winter against
the past 10 years):

```text
/curate-skills:curate Download daily NOAA GHCN weather data for the Corvallis, Oregon station. For each of three variables (precipitation PRCP, minimum temperature TMIN, maximum temperature TMAX), compare winter 2024-25 (Dec 2024 - Feb 2025) daily values with the 10-year average for the same days. Process the three variables in parallel, one per variable. Finally, make one figure with three panels (one per variable) showing winter 2024-25 vs the 10-year average. Put the legend outside the plotting area so it never covers data, and label temperature axes in °C (precipitation in mm). State the exact date range used for winter 2024-25 and for the 10-year average, and confirm the station's data covers both.
```

### Reproduce E2 from the CURATE paper

The word-count sketch is in [`experiments/prompts/e2-mapreduce.md`](../experiments/prompts/e2-mapreduce.md);
run it the same way. The sketch is reconstructed, not the paper's verbatim prompt.

## Gates

Each gate shows a table and waits. Type **approve**, **stop**, or the change you want in your own
words.

Before Gate 1 you are asked for the **workflow's name** (lower-case words joined by dashes). It
becomes the workflow's ID, `<name>-v<N>`: if the name is already in your catalog, you choose whether
this is a new version of that workflow or pick another name. The version number is assigned when
you approve Gate 4.

| Gate | After | You review |
|---|---|---|
| 1 | skeleton | the steps and their order |
| 2 | reuse + resolve | per function: new, from the catalog, adapted, or cached; files and data flow; packages; the **base image** every function runs on (default `python:3.13-slim`) |
| 3 | generate | the code and each function's stub-test result (ask to see any function) |
| 4 | emit | the validated workflow draft and a short summary per target (no file lists; those are in the run's `review/gate4.md`); **approve & deploy to FaaSr (cloud)**, **approve & run on Pegasus (this machine or your host · N images from the base)**, **approve, no deploy**, or **stop here**. Approving publishes the draft as the next version; if it is identical to an existing version, you choose to keep both or use that one |
| 5 | finalize | the summary; which verified functions to save to the catalog |

A change at Gates 2–4 sends the run back to the right stage (structural changes to the skeleton,
functional ones to reuse; working functions come back as `[cached]`). Each change request is one
revision round; after 5, only approve or stop.

**After Gate 4**, `/curate-skills:curate` carries on in the same session:
- **approve & deploy to FaaSr (cloud)** → deploy → after invoke, monitor watches the run → on
  success, finalize (Gate 5). It stops early only if you choose **Stop here** at a deploy step, or
  monitor ends with `failure` or `timeout`; each time it prints the command to continue.
- **approve & run on Pegasus** → the Pegasus steps (prepare, [copy,] launch, each asked) → monitor
  → finalize, with the same stops ([Run on Pegasus](#run-on-pegasus-optional)).
- **approve, no deploy** → straight to finalize (Gate 5).

A stage skill started on its own (`/curate-skills:curate-deploy`, `curate-monitor`, …) stops
after its stage and prints the next command instead.

## Start at a stage, resume, rewind

| To… | Command |
|---|---|
| Resume a stopped session | `/curate-skills:curate --resume <session_id>` |
| Redo a session from a stage, without changing the original | `/curate-skills:curate --start-at <stage> --from-run <session_id>` |
| Change one function of a finished session | `/curate-skills:curate --start-at generate --from-run <session_id> --existing-code keep`, then ask for the change at Gate 3. Only that function is rewritten. |
| Rewrite all functions of a finished session | `/curate-skills:curate --start-at generate --from-run <session_id> --existing-code ignore` |
| Run an approved version again | `/curate-skills:curate --start-at deploy --workflow <workflow-id>` (a new run of it; ends at Gate 5 with nothing to save) |
| Start from other sources | `--from-bundle <folder>` (generate, emit) · `--from-file <file>` · `--sketch "<text>"` / `--sketch-file <file>` (skeleton) |
| Rewind the same session, or run one stage only | `/curate-skills:curate-<stage> --session <session_id>` |
| Deploy or monitor one run | `/curate-skills:curate-deploy --run <workflow-id>/<run-id>` (or `curate-monitor`) |

Stages: `skeleton`, `reuse`, `resolve`, `generate`, `emit`, `deploy`, `monitor`; finalize is
`wda-finalize`. Input formats: `references/stage-io.md`.

- A **session** is one `/curate` session, from sketch to Gate 5. Its commands take `--session`.
- A **run** is one execution of a published version, named `<workflow-id>/<run-id>`. Deploy and
  monitor take `--run`.
- **New sessions and runs** copy only gate-approved results and never change the source. They ask
  before starting.
- **Rewinding** asks first. It costs one revision round and redoes that stage and every later one.
- **One stage on its own** stops after its gate and prints the next command.

### Or just ask

In a `curate` session, in the project's folder, you can ask in plain words. Claude finds the
command, and asks before it starts a new session or run. Say "CURATE session": "my last session"
alone can be taken for a Claude Code session.

- "Resume my last CURATE session."
- "Run the CURATE workflow corvallis-winter-weather-v2 again on Pegasus."
- "Go back to Gate 2 in CURATE session `<session_id>`; I want to change the date range."
- "Rewrite only the plot function of my last CURATE weather session."
- "Redo CURATE session `<session_id>` with all functions written from scratch."

A change you describe when starting ("rerun weather but change the plot") isn't carried into the
session yet. Type it again at Gate 3 (functions), or at Gate 2 (files, packages, dates).

## Catalog

The catalog holds the verified functions and workflows you saved at Gate 5.

| To… | Command |
|---|---|
| See where it is and how much is in it | `/curate-skills:curate-catalog where` |
| List the functions (or the workflows) | `/curate-skills:curate-catalog list` (`list --workflows`) |
| Search the functions | `/curate-skills:curate-catalog search <query>` |
| Create an empty one | `/curate-skills:curate-catalog init` |
| Add entries from a folder or file | `/curate-skills:curate-catalog import <path>` |
| Copy it to a folder | `/curate-skills:curate-catalog export <dir>` |

### Or just ask your catalog

Start with the command, then use plain words. Claude doesn't open the catalog without it.

- `/curate-skills:curate-catalog what's in my catalog?`
- `/curate-skills:curate-catalog which workflows have I saved?`
- `/curate-skills:curate-catalog find functions that download NOAA data`
- `/curate-skills:curate-catalog export my catalog to ~/backup`

## Deploy to FaaSr (optional)

Deploys the workflow to FaaSr on GitHub Actions, using **your own** GitHub repo and S3 bucket, then
runs it. The FaaSr bundle is built from the approved version at deploy.

### 1. Prerequisites
- **Action repo** with a first commit (https://github.com/new, tick "Add a README").
- **Classic GitHub token** with `repo` + `workflow`: Settings → Developer settings →
  Personal access tokens → Tokens (classic). Fine-grained tokens aren't recommended.
- **S3 bucket** (AWS or S3-compatible) and a key pair that can read and write it.
- **Actions secrets** on the repo: `GH_PAT`, `S3_AccessKey`, `S3_SecretKey`
  (repo → Settings → Secrets and variables → Actions).

### 2. Settings file
From the clone's `curate-skills/` folder:
```bash
mkdir -p ~/.config/curate && cp .env.template ~/.config/curate/.env && chmod 600 ~/.config/curate/.env
```
Fill it in with an editor. The comments in the file say where to find each value.

> **Never paste a secret into Claude Code.** If you did, revoke it and make a new one.

| Name | What it is | Example | Secret? |
|---|---|---|---|
| **GitHub** | | | |
| `FAASR_GH_USERNAME` | Your GitHub user or organisation name | `alice-smith` | no |
| `FAASR_ACTION_REPO` | Your action repo: the name only, not `owner/repo` | `faasr-actions` | no |
| `FAASR_ACTION_BRANCH` | The repo's default branch; empty means `main` | `main` | no |
| `GH_PAT` | Your classic GitHub token (`repo` + `workflow`) | `ghp_…` | **yes** |
| **S3** | | | |
| `FAASR_S3_ENDPOINT` | The S3 service's URL | `https://s3.us-east-1.amazonaws.com` | no |
| `FAASR_S3_BUCKET` | The bucket name only: no `s3://`, no folder | `my-faasr-data` | no |
| `FAASR_S3_REGION` | The bucket's region | `us-east-1` | no |
| `S3_AccessKey` | The key pair's access key ID | `AKIA…` | **yes** |
| `S3_SecretKey` | The key pair's secret access key | 40 characters | **yes** |
| **Optional** | | | |
| `CURATE_DEPLOY_NAME_SUFFIX` | Text added to the deployment's name; empty means none | `-alice` | no |
| `CURATE_MONITOR_MINUTES` | How long the monitor watches a run; empty means 10 | `20` | no |

- Write each value right after the `=`, without spaces.
- The three secrets must also be Actions secrets on the repo, under the same names (see
  [Prerequisites](#1-prerequisites)).
- The `CURATE_PEGASUS_…` lines are only for [Pegasus](#run-on-pegasus-optional).
- Deploy, monitor and doctor read this file themselves; environment variables override it.

### 3. Check

```
/curate-skills:curate-doctor --deploy --online
```

This only reads. It checks the file, token, repo, branch and bucket, and warns about secrets that
look cut short or run together. Values are never shown.

**Auto mode** blocks deploy after the first step. Choose one:

- Use manual mode (Shift+Tab) for deploy. It asks before each command.
- Or allow deploy's two scripts. Type this in Claude Code (`--project` for this project only):
  `! uv run --quiet /absolute/path/to/CURATE/curate-skills/scripts/allow_deploy.py`

The second adds these rules to `~/.claude/settings.json`, after backing it up:

```
Bash(uv run --quiet /absolute/path/to/CURATE/curate-skills/scripts/deploy.py *)
Bash(uv run --quiet /absolute/path/to/CURATE/curate-skills/scripts/monitor.py *)
```

### 4. Deploy
At Gate 4, choose **approve & deploy to FaaSr (cloud)** (or run `/curate-skills:curate-deploy --run <workflow-id>/<run-id>`).
After a read-only preflight, deploy asks before each of four steps:
1. **Publish:** function files to the repo
2. **Upload:** `workflow.json` to the repo
3. **Register:** GitHub Actions files
4. **Invoke:** start the workflow

This is what deploy creates:

```text
your action repo
├── functions/<workflow-id>/                        the function files
├── .github/workflows/<workflow-id>-<action>.yml    one per action
└── workflows/<workflow-id>/
    ├── deployment.json                             one per version
    └── <run-id>.json                               one per run
your bucket
├── <workflow-id>/<run-id>/                         one folder per run: its outputs
└── FaaSrLog/<workflow-id>/                         FaaSr's logs
```

- **Once per version.** A workflow version is deployed once, named after its workflow id
  (`<workflow-id>`). Each later run adds only its own `<run-id>.json` and S3 folder.
- **See what is deployed.** `/curate-skills:curate-deploy --list` shows each workflow version with
  runs in this project, and each run's status: active, finished, not invoked, not launched
  (Pegasus) or torn down.
- **Remove one run:** `/curate-skills:curate-deploy --teardown --run <workflow-id>/<run-id>` deletes
  that run's payload, outputs and logs.
- **Remove a version:** `/curate-skills:curate-deploy --teardown --workflow <workflow-id> --all`
  deletes its deployment and every run's files.
- **Both teardowns** first ask whether to keep the outputs (the default), delete them or download
  them. Local run folders are never deleted.
- **Files in the repo were changed?** Deploy refuses and names the fix:
  `deploy.py update-deployment --workflow <workflow-id>`, which pushes the version's files again.
  Claude asks before running it.
- **Name already taken by another version?** Set `CURATE_DEPLOY_NAME_SUFFIX` (it is added to
  `<workflow-id>` in all the paths above), or tear the other one down.

### 5. Monitor
Under `/curate`, monitoring starts after invoke and watches the run for up to 10 minutes,
with one line per function as it changes (`… running`, `✓ succeeded`, `✗ failed: <reason>`).
On success, finalize follows. On failure or timeout, the run stops; to re-check the same
invocation (nothing is redeployed; the new result replaces the old one):
```
/curate-skills:curate-monitor --run <workflow-id>/<run-id> --minutes 20
```

## Run on Pegasus (optional)

Runs the approved workflow with [Pegasus](https://pegasus.isi.edu) on an HTCondor pool, on this
machine or on a host you reach with ssh, instead of FaaSr on GitHub Actions. Nothing goes to
GitHub or S3. The functions run unchanged, each in a container, through CURATE's workflow format
(a CWL `workflow.yml`, described in the repository's `docs/CWL_IR.md`). CURATE builds Pegasus's
own `workflow.yml` from it on this machine; the Pegasus machine only plans and runs it.

### 1. Prerequisites
On the Pegasus machine: Pegasus 5.1+ (the generated `workflow.yml` needs `pegasus-plan` 5.0.4 or
later; check with `pegasus-version`), HTCondor, Docker (usable by your user: `docker info`
works without sudo), a writable home folder (step images go in `~/curate-images/`), and a
`python3` that can import `Pegasus.api` and `yaml` with `PYTHONPATH=$(pegasus-config --python)`.
For another host: ssh login that doesn't ask for anything while CURATE runs (`ssh <host> true`
just works; if yours asks for a password or Duo, see step 1 below). Only the Docker runtime
is supported; Apptainer/Singularity is not.

**Running from a laptop.** The laptop needs no Docker and no Pegasus: it builds the workflow folder
and one Dockerfile per image at prepare, copies the run over ssh, and the host builds the images at
launch, as your user there, into your own `~/curate-images/`. Images are not shared between users:
another user's first run builds its own. Set it up in this order:

1. **ssh config**, for a host that asks for a password or Duo (skip to step 3 if an ssh key logs you in
   without asking anything). Let ssh keep one connection open and share it, in the laptop's
   `~/.ssh/config`. This example is for Oregon State users (replace `<user>`); for another site, use
   your own host names. Off campus, `maxwell` is reached through the jump host `osu-access`; leave
   out `ProxyJump` if your host needs none.

   ```
   Host osu-access
       HostName access.engr.oregonstate.edu
       User <user>
   Host maxwell
       HostName maxwell.eecs.oregonstate.edu
       User <user>
       ProxyJump osu-access
       ControlMaster auto
       ControlPath ~/.ssh/cm-%r@%h:%p
       ControlPersist 3h
   ```

2. **Log in once per session**, in a terminal, before starting CURATE (password + Duo):

   ```bash
   ssh maxwell true
   ```

   The connection stays open until it has been unused for 3 hours, and CURATE's ssh and scp commands
   reuse it. They never ask for a password (`BatchMode`): without an open connection they fail
   (through a jump host, after a timeout of about 10 seconds) and say
   `log in once with: ssh maxwell true`. Do that, then repeat the step.
3. **The host and the alias.** Put `CURATE_PEGASUS_HOST=maxwell` in `~/.config/curate/.env` (next
   section), and start Claude Code with the alias from [Install](#install), which has `--add-dir`:

   ```bash
   alias curate='CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 claude --add-dir /absolute/path/to/CURATE/curate-skills --plugin-dir /absolute/path/to/CURATE/curate-skills'
   ```

4. **Check**, in a `curate` session in the project's folder: `/curate-skills:curate-doctor --pegasus`.
   Its `ssh` line says whether the login uses the shared connection or a key.
5. **First run:** `/curate-skills:curate <your sketch>`, and at Gate 4 choose
   **approve & run on Pegasus** ([Run](#4-run)). To run a version made on another
   machine, see "Copying a version" in [Where files live](#where-files-live).

### 2. Settings
In `~/.config/curate/.env` (if you have none yet, create it with the command in
[Settings file](#2-settings-file); none of these are secrets):

| Variable | Default | Meaning |
|---|---|---|
| `CURATE_PEGASUS_HOST` | this machine | an ssh host to run on instead |
| `CURATE_PEGASUS_RUNTIME` | `docker` | only `docker` is supported |

There is no image setting: images come from the workflow (below).

```
/curate-skills:curate-doctor --pegasus
```
checks them: the ssh login, Pegasus, its Python API, HTCondor, that your user can run Docker, and that
`~/curate-images/` is writable, here or over ssh.

**Auto mode** blocks the Pegasus run after its first step, as for deploy; the run offers to add
two rules (`pegasus_deploy.py`, `monitor.py`), or in Claude Code:
`! uv run --quiet /absolute/path/to/CURATE/curate-skills/scripts/allow_deploy.py --pegasus`.

### 3. How the images work
- **The base image is part of the workflow.** Gate 2 shows it with the other assumptions
  (default `python:3.13-slim`; a base named in your sketch is used instead). Ask for another one
  there (if the name is refused, the base stays as it was); changing it later means a new version.
  It is written into the version's `workflow.yml` (`DockerRequirement`); versions made before this
  keep what they recorded (usually `python:3.12-slim`, the old default).
- **Only public registry images** with a fixed tag (e.g. `python:3.12-slim`,
  `ghcr.io/org/img:1.0`): no private registries, no tar files or local paths. The base's pip must be
  allowed to install packages (not an "externally managed" system Python). If the host can't
  download it, launch stops: "maxwell couldn't download base image X. Only public registry images
  are supported." It never falls back to the default.
- **Packages:** each function declares only pip packages, as plain names (no versions, extras or
  URLs); Gate 3 flags anything else. Steps with the same set of packages share one image, built
  `FROM` the base with one `pip install` line; a step with no packages gets the base on its own.
  The workflow folder has one `images/<hash>/Dockerfile` per image.
- **At launch** (on the Pegasus host), before anything is submitted: each image is reused from
  `~/curate-images/<hash>.tar` if it exists, otherwise built (`docker build`, up to 30 minutes for
  all of them) and checked: Python, pip, and that each declared package imports. Then each step's
  function module is imported in its image, every launch: a module that imports an undeclared
  package stops the run with "step S imports M, which isn't in its image; declare it and make a new
  version". The first run of a version builds; later runs reuse. Launch and Gate 5 say how many were
  built and reused, and list each image: its steps and its tar. If launch times out, the build may
  still be running on the host; it's safe to run launch again.
- **Files in `~/curate-images/`**, per image: `<hash>.tar` (the image Pegasus loads),
  `<hash>.Dockerfile`, `<hash>.freeze` (`pip freeze` inside the image) and `<hash>.log` (the build
  log; when an image can't be made, it starts with the time, the base and what failed, and includes
  Docker's output, also when the base couldn't be downloaded). Nothing deletes them: to free space,
  delete files there yourself (and the `curate-env:<hash>` tags with `docker image rm`); a later
  launch rebuilds what it needs. Two launches at once build each image once (a lock per image).
- **Known gap:** stub tests at Gate 3 run on your machine through uv and are not fully isolated
  (your Python's user site-packages, `PYTHONPATH`, and parity mode can make a package available that
  the function didn't declare). The import check at launch catches that before the run starts.

### 4. Run
At Gate 4, choose **approve & run on Pegasus** (the label names the machine and how many images,
from which base). Gate 4 shows a short summary (run name, jobs, images, deliverables), or why the
workflow can't run on Pegasus (e.g. a conditional edge or a step with its own image).
After a read-only preflight, it asks before each step:
1. **Prepare:** builds the workflow folder from the approved version into
   `workflows/<workflow-id>/runs/<run-id>/bundle/` (validated, with `manifest.json`); input
   files, if the workflow needs any, are copied from a folder you name
2. **Copy** (ssh host only): to `<host>:~/curate-runs/<workflow-id>/<run-id>/`
3. **Launch:** builds or reuses the step images (above), then plans and submits to HTCondor and
   returns; HTCondor runs the workflow, each step in its own image

The monitor then follows it (as for FaaSr; it reads the Pegasus run folder recorded at launch, so
it also works after a logout or reboot). When the workflow has finished, the results are in the
run's `outputs/` (`results/`, `run-report.json`, and `FAILED.txt` if it failed: then the outputs are
partial), then Gate 5. A re-check fills `outputs/` in and never overwrites a file; the Pegasus
workflow is named after the version, and each run has its own folders. A run started with
`--start-at deploy --from-run <session_id>` (or `--workflow <workflow-id>`) asks whether to deploy
to FaaSr or run on Pegasus.

## Settings

| Setting | Flag | Environment variable | Default |
|---|---|---|---|
| Catalog folder | `--catalog DIR` | `CURATE_CATALOG_DIR` | `~/.curate/catalog` |
| Extra subagent attempts after a failed stub test | `--mga-retries N` | `CURATE_MGA_RETRIES` | `3` (`0` = original CURATE) |
| Monitor time | `--minutes N` (curate-monitor) | `CURATE_MONITOR_MINUTES` | `10` |
| Deploy name suffix | `--name-suffix` (deploy.py) | `CURATE_DEPLOY_NAME_SUFFIX` | none: the deployment is named `<workflow-id>` |

A flag beats the environment variable, which beats the default. `CURATE_DEPLOY_NAME_SUFFIX` and
`CURATE_MONITOR_MINUTES` can also go in `~/.config/curate/.env` (the environment overrides it). A run pins the first two when
it starts and the monitor time when monitoring starts. Stub tests run every rank of a ranked
step, install the function's packages in a separate uv environment (not fully isolated; see "Known
gap" under Run on Pegasus) and require every declared output.

The plugin also declares Claude Code plugin settings (`catalog_dir`, `mga_retries`,
`monitor_minutes`), but **they don't apply when the plugin is loaded with
`--plugin-dir`**, as above. Use the flags or environment variables.

## Where files live

In the folder you started in (the project):

- `workflows/`: CURATE's published workflows, marked by `workflows/.curate-workflows` (CURATE
  refuses to publish into an existing `workflows/` folder without that marker).
  - `workflows/<name>-v<N>/`: a version, published when Gate 4 is approved and never edited
    afterwards (`workflow.yml` in CWL with `s:identifier`, `s:version` and `curate:content_hash`;
    `inputs.yml`; `functions/`), and `approved.json` (the spec Gate 4 approved, checked against the
    version whenever it is read, so `--start-at deploy --workflow` can run it again).
    `inputs.yml` is part of the version: if it was edited, the deploy is refused; make a new
    version instead (versions published before its hash was recorded are not checked). Giving one run its own
    input values is a later feature.
  - `workflows/<name>-v<N>/runs/<run-id>/`: one run of it, `<name>-v<N>/<run-id>`: its own
    `state.json`, the target's `bundle/` (built from the version once the target is chosen),
    `manifest.json` (the version's hash, the CURATE version, the target, the bundle's hash),
    `deploy/` (FaaSr's deploy copy), `deploy-log.jsonl` (every path a deploy step wrote, here, on
    GitHub, in S3 or on a Pegasus host), `logs/`, `monitor-report.md`, Pegasus's `work/`
    (with an ssh host it is on that host), and **`outputs/`, the run's results folder**: Pegasus copies the delivered files
    there when the workflow finishes; for FaaSr, `monitor.py download-outputs --run <run>` copies
    the same files from S3 to the same paths (a later download fills in what was missing and never
    overwrites). Either way `outputs/manifest.json` records the run, target and result, and each
    file's path, size and sha256, in the same form; what only one target has is under
    `target_details`. `--all` also copies every intermediate file into
    `outputs/_all/`, which `workflows/.gitignore` ignores.
  - `workflows/.gitignore`, written the first time CURATE publishes: it keeps every version and,
    of each run, `outputs/` (but not `outputs/_all/`) and `monitor-report.md`, and ignores the rest of each run (bundle,
    work folders, logs, deploy copies, state files), so you can commit `workflows/` and move it
    between machines. CURATE never rewrites it once it exists; edit it freely.
  - **Copying a version to another project or machine:** copy its folder into that project's
    `workflows/`, **without `runs/`**, then deploy it there with `--start-at deploy --workflow`:
    ```bash
    mkdir -p workflows
    rsync -a --exclude runs maxwell:<project>/workflows/<name>-v<N> workflows/
    ```
    Nothing in the version names a folder of the old machine, and `approved.json` has the spec. Its
    runs do (their `state.json` has full paths), so a copied run can't be monitored or resumed; its
    `outputs/` are ordinary files you can copy anywhere. If `workflows/` has no `.curate-workflows` yet, the
    first deploy adds it, as long as the folder holds only versions. Don't copy over a version with
    the same name: versions are numbered per project and catalog. The session stays in the old
    project, so changing the workflow (a new version with `--from-run`) is done there. A version without an
    `approved.json` (published before it existed) can only be deployed from the project that made it.
- `.curate/sessions/<session_id>/`: a /curate session's state (`state.json`), one folder per
  function (spec, code, test data, stub-test log), gate history, and `draft/` (the workflow draft
  emit writes and Gate 4 approves: `workflow.yml`, `inputs.yml`, `functions/`). Add `.curate/` to
  `.gitignore`. Session and run IDs look like `20261118-012903-a3f9`.
- `.curate/project-id`: a random id; a FaaSr deployment's marker records which projects use it
  by this id (never by a folder path). `.curate/mga_guard.log`: writes the guard denied.
- Projects made before this layout keep their versions and runs in `.curate/workflows/` and their
  sessions in `.curate/runs/`. CURATE keeps using what is there: a version there stays there, and
  its new runs (with their `outputs/`) go in its own `runs/`; a session there keeps its old run
  files (`deploy/`, `pegasus/`). New versions, even of the same workflow, are published in
  `workflows/`, so such a project can have both. There is no command to move the old ones yet;
  don't move them by hand, since saved states record their full paths. If git ignores `.curate/`,
  as above, it ignores those versions and their outputs too.
- The FaaSr bundle (`workflow.json`, `functions/`, `external_inputs.json`, `outputs.json`) is the
  run's `bundle/`; only secret **names** are written. The Pegasus bundle there is the workflow
  folder: Pegasus's `workflow.yml` (no host paths), `functions/`, `inputs/`; the host's catalogs
  and `pegasus.properties` go in `work/`. Sessions approved before workflow versions (whose bundle
  was in `faasr_output/` or `.curate/runs/<id>/pegasus/ir/`) can no longer be deployed, run or
  monitored: start again from their spec (`--start-at emit --from-run <session_id>`). Versions
  published before generated file names kept the spec's names and extensions (`curate:name`) are
  refused at deploy: publish a new version with `--start-at emit --from-run <session_id>`.

Elsewhere:

- Your action repo (FaaSr): `functions/<workflow-id>/`, `.github/workflows/<workflow-id>-<action>.yml`
  and `workflows/<workflow-id>/deployment.json` (one deployment per version), and
  `workflows/<workflow-id>/<run-id>.json` per run. Your bucket: `<workflow-id>/<run-id>/` per run,
  and FaaSr's logs under `FaaSrLog/<workflow-id>/`.
- A Pegasus host over ssh: `~/curate-runs/<workflow-id>/<run-id>/`.
- The catalog folder (`~/.curate/catalog` by default): `functions/<uuid>.json`; workflows as
  `workflows/<name>-v<N>.json` (each save is a new version; older entries keep `<uuid>.json`) and
  their version folders in `versions/<name>-v<N>/`; `reservations.json` records the version number
  each older uuid entry holds (so new versions never take it).
- `~/.config/curate/.env`: your deploy and Pegasus settings (mode 600), read by deploy, monitor
  and doctor; an environment variable of the same name overrides it.

## License

MIT (`LICENSE`). Parts are derived from the CURATE prototype, MIT, Copyright (c) 2026 Nolan
Cutler — see `NOTICE`.
