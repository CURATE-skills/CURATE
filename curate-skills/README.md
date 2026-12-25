# curate-skills

A Claude Code plugin that turns a plain-language description of a scientific workflow into a
workflow that runs on [FaaSr](https://faasr.io) or [Pegasus](https://pegasus.isi.edu), written as a
CWL `workflow.yml`.

**What it is.** A pipeline of stages that stops at **human approval gates**:
skeleton → reuse → resolve → generate → emit → (deploy → monitor) → finalize.

- A subagent writes the functions one at a time. Each is stub-tested on your machine, on local copies
  of its input files, before you see it.
- Verified functions go into a catalog that later runs reuse.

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
| `/curate-skills:curate-catalog` | Inspects and manages the catalog: where, list, show, search, label, export, import, rebuild |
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
`~/.bashrc`), with the **absolute** path to that folder, then open a new terminal:

```bash
alias curate='CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 claude --plugin-dir /absolute/path/to/CURATE/curate-skills'
```

`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` is required: generation spawns one subagent per function
and must wait for each; with background tasks on, the session stalls after every function. The
variable also turns off background Bash commands and Ctrl+B for that session.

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

Before Gate 1 you are asked for the **workflow's name** (lower-case words joined by dashes).

- It becomes the workflow's ID, `<name>-v<N>`. The version number is assigned when you approve Gate 4.
- If the name is already in your catalog, you choose: a new version of that workflow, or another name.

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

The catalog keeps the functions and workflows you saved at Gate 5, so later runs can reuse them.
It is a folder: `~/.curate/catalog` unless you set another (see [Settings](#settings)). Each
function and each workflow has numbered versions (`split@v2`, `mapreduce-wordcount-v2`); a version
is never changed.

| To… | Command |
|---|---|
| See where it is and what is in it | `/curate-skills:curate-catalog where` |
| List functions and workflows | `/curate-skills:curate-catalog list` |
| Look at one: description, inputs and outputs, packages, where it came from, which workflows use it | `/curate-skills:curate-catalog show <name>` (or `show <name>@v2`) |
| Find functions | `/curate-skills:curate-catalog search <words>` |
| Change a description or keywords | `/curate-skills:curate-catalog label <name>` |
| Share: copy some or all of it to a folder | `/curate-skills:curate-catalog export <folder>` |
| Add what someone shared | `/curate-skills:curate-catalog import <folder>` |
| Put a saved workflow into this project, to deploy it | `/curate-skills:curate-catalog rebuild <workflow-id>` |
| Check it for problems | `/curate-skills:curate-doctor` |

`show` doesn't print the code; a function's code is
`<catalog>/functions/<name>/v<N>/main.py`.

**Saving.** Gate 5 shows what would be saved, with each function's keywords and description, and
saves only functions whose stub test passed. Saving the workflow saves its functions first.

**Sharing.** `export <folder>` copies the whole catalog. To share one workflow, name it:
`/curate-skills:curate-catalog export ~/share/wordcount --workflows mapreduce-wordcount-v2`. The
export includes the exact function versions that workflow uses.

**Importing.** Import shows a plan and writes nothing until you confirm it. If a name is taken here
by a different function, you choose another name or the next version. No version, description or
keywords you already have are changed. If you choose the next version, their code becomes that
function's latest, which reuse offers first.

**Code from someone else runs on your machine.** This code runs as you: it can read your files,
including saved keys, and use the network. Claude also reads the descriptions in imported functions
and workflows, so import only from people you trust.
- A session marks imported functions at Gate 2 and stub-tests them after you approve it, before
  you see them at Gate 3.
- Rebuild lists the imported functions, where their code is, and every step it would test, and
  asks before it runs anything.
- If an imported function can't be tested here (it needs input files you didn't give), rebuild
  lets you stop, give the files, or continue anyway. If you continue, "Start this run?" shows
  which functions weren't tested here.

**Rebuild and deploy.** `rebuild <workflow-id>` puts the saved version into this project's
`workflows/` exactly as it was published. Then deploy it with
`/curate-skills:curate --start-at deploy --workflow <workflow-id>`. If a step needs input files from outside the
workflow, give a folder of them with `--test-data <folder>`; they are only read, never copied into
the catalog, the project or an export.

**An older catalog.** Catalogs made before this release (`functions/<id>.json` files) are not read:
the commands say so, and never change or delete those files. Their functions are not reused. To
carry a function over, save it again from the session that made it, if that session is still in
its project: `/curate-skills:wda-finalize --session <session_id>` goes back to Gate 5 (it uses one
revision round), and saving there writes it to the new catalog. A function without its session
has to be generated again.

### Or just ask your catalog

Start with the command, then use plain words. Claude doesn't open the catalog without it.

- `/curate-skills:curate-catalog what's in my catalog?`
- `/curate-skills:curate-catalog which workflows have I saved?`
- `/curate-skills:curate-catalog find functions that download NOAA data`
- `/curate-skills:curate-catalog export my catalog to ~/backup`
- `/curate-skills:curate-catalog share my word count workflow with a colleague`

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
| `FAASR_COMPUTE_TARGET` | FaaSr's name for your GitHub account; the run reads the secret `<name>_PAT`. Empty means `GH` | `GH` | no |
| `FAASR_DATA_STORE` | FaaSr's name for your bucket; the run reads `<name>_AccessKey` and `<name>_SecretKey`. Empty means `S3` | `S3` | no |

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
Under `/curate`, monitoring starts after invoke and watches the run for up to 10 minutes. It prints one
line per function as it changes (`… running`, `✓ succeeded`, `✗ failed: <reason>`).

- **Success:** finalize follows.
- **Failure or timeout:** the run stops. To check the same run again (nothing is redeployed):

  ```
  /curate-skills:curate-monitor --run <workflow-id>/<run-id> --minutes 20
  ```

- **Results** stay in your bucket. To copy them into the run's `outputs/`, type this in Claude Code, in
  the project's folder (`--all` adds the intermediate files):

  ```
  ! uv run --quiet /absolute/path/to/CURATE/curate-skills/scripts/monitor.py download-outputs --run <workflow-id>/<run-id>
  ```

## Run on Pegasus (optional)

Runs the approved workflow with [Pegasus](https://pegasus.isi.edu) on an HTCondor pool, instead of
FaaSr on GitHub Actions. Nothing goes to GitHub or S3.

- The Pegasus machine is this machine, or a host you reach with ssh.
- The functions run unchanged, each in a container.
- CURATE builds Pegasus's own `workflow.yml` on this machine, from its CWL one (`docs/CWL_IR.md` in
  the repository). The Pegasus machine plans and runs it.

### 1. Prerequisites
On the Pegasus machine:

- Pegasus 5.1+ (`pegasus-version`)
- HTCondor, running (`condor_q`)
- Docker, usable without sudo (`docker info`). Apptainer/Singularity is not supported.
- A `python3` that imports `Pegasus.api` and `yaml`
  (`PYTHONPATH=$(pegasus-config --python) python3 -c "import Pegasus.api, yaml"`)
- A home folder you can write to (images go in `~/curate-images/`)
- For a remote host: ssh access, set up as in **Running from a laptop** below.

**Running from a laptop.** The laptop needs no Docker and no Pegasus. CURATE copies the run to the
host over ssh, and the host builds the images, as your user there. Set it up in this order:

1. **ssh config.** Skip to step 3 if an ssh key logs you in without asking anything. If your host asks
   for a password or Duo, let ssh keep one connection open and share it, in the laptop's
   `~/.ssh/config`:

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

   This example is for Oregon State users.
   - Replace `<user>`. At another site, use your own host names.
   - `ProxyJump` goes through the jump host `osu-access`, needed off campus. Leave it out if your host
     needs none.

2. **Log in once per session**, in a terminal, before starting CURATE (password + Duo):

   ```bash
   ssh maxwell true
   ```

   - The connection closes after 3 hours without use. CURATE's ssh commands share it.
   - CURATE never asks for a password. Without an open connection, the step fails and says
     `log in once with: ssh maxwell true`. Do that, then repeat the step.

3. **The host and the alias.** Put `CURATE_PEGASUS_HOST=maxwell` in `~/.config/curate/.env` (see
   [Settings](#2-settings)). Start Claude Code with the alias from [Install](#install):

   ```bash
   alias curate='CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 claude --plugin-dir /absolute/path/to/CURATE/curate-skills'
   ```

4. **Check**, in a `curate` session in the project's folder: `/curate-skills:curate-doctor --pegasus`.
   Its `ssh` line says whether the login uses the shared connection or a key.
5. **First run:** `/curate-skills:curate <your sketch>`. At Gate 4, choose
   **approve & run on Pegasus** ([Run](#4-run)).

To run a version made on another machine, see "Copying a version" in
[Where files live](#where-files-live).

### 2. Settings
Set these in `~/.config/curate/.env`. A file made from the template already has both lines, empty:
fill them in rather than adding new ones (if a name appears twice, the last one wins).

```bash
CURATE_PEGASUS_HOST=maxwell     # leave out to run on this machine
CURATE_PEGASUS_RUNTIME=docker   # optional; docker is the only option
```

- No such file yet? Create it with the command in [Settings file](#2-settings-file).
- There is no image setting: the base image is chosen at Gate 2 (see below).

Then check the whole setup, here or over ssh:

```
/curate-skills:curate-doctor --pegasus
```

**Auto mode** blocks the Pegasus run after its first step, as for [deploy](#3-check). Use manual mode
(Shift+Tab), or allow its two scripts (`pegasus_deploy.py`, `monitor.py`). Type this in Claude Code:
`! uv run --quiet /absolute/path/to/CURATE/curate-skills/scripts/allow_deploy.py --pegasus`

### 3. How the images work

- **Base image:** chosen at Gate 2, or named in your sketch (default `python:3.13-slim`). Changing it
  later makes a new version. Versions made before this keep the base they recorded (usually
  `python:3.12-slim`).
- **Public registry images only**, with a fixed tag and a working `pip`. CURATE never falls back to another.
- **One image per set of packages.** Steps and workflows with the same base and packages share it.
- **Packages are plain pip names:** no versions, extras or URLs.
- **Built or reused at launch**, on the Pegasus host, before anything is submitted.
- **Import check:** at every launch, each function is imported in its image. A missing package stops the run.
- **Pegasus only:** FaaSr keeps its own container and installs packages at run time, so library versions can differ.
- **Known gap:** stub tests (Gate 3) aren't fully isolated and can miss an undeclared package. The import check catches it, unless the import is inside a function.

Images live in your own `~/curate-images/` on the Pegasus host, created automatically:

```text
~/curate-images/
├── <hash>.tar           the image
├── <hash>.Dockerfile    how it was built
├── <hash>.freeze        the installed package versions
└── <hash>.log           the build log: look here if a build fails
```

CURATE never deletes these. To free space, delete files there, and Docker's copies with
`docker image rm curate-env:<hash>`. A later launch rebuilds what it needs.

### 4. Run
At Gate 4, choose **approve & run on Pegasus**. Gate 4 shows the jobs, images and results to expect,
or why the workflow can't run on Pegasus. After a read-only preflight, it asks before each step:

1. **Prepare:** builds the workflow folder on this machine. If the workflow needs input files, you
   name the folder that has them.
2. **Copy** (ssh host only): copies it to `<host>:~/curate-runs/<workflow-id>/<run-id>/`.
3. **Launch:** builds or reuses the images, then submits the workflow to HTCondor.

The monitor then follows the run, as for FaaSr, and Gate 5 comes after success.

- **Results** are in `workflows/<workflow-id>/runs/<run-id>/outputs/` when the workflow has finished.
  If it failed, they are partial and `FAILED.txt` is there too.
- **Launch timed out?** The first build can take long (the limit is 30 minutes). Run launch again; it's
  safe.
- **Logged out, or the monitor's time ran out?** The workflow keeps running. Use the monitor command
  below to follow it again.
- **Results can't be fetched** (e.g. the ssh connection closed)? The run stays at monitor. Don't launch
  again. Log in with `ssh <host> true`, then:

  ```
  /curate-skills:curate-monitor --run <workflow-id>/<run-id>
  ```

- **Run a version again:** `/curate-skills:curate --start-at deploy --workflow <workflow-id>` asks
  whether to use FaaSr or Pegasus.

## Settings

| Setting | Flag | Environment variable | Default |
|---|---|---|---|
| Catalog folder | `--catalog DIR` | `CURATE_CATALOG_DIR` | `~/.curate/catalog` |
| Extra subagent attempts after a failed stub test | `--mga-retries N` | `CURATE_MGA_RETRIES` | `3` (`0` = original CURATE) |
| How reuse searches the catalog: `wide` (names, descriptions, keywords, file names) or `keywords` | `--reuse-search MODE` | `CURATE_REUSE_SEARCH` | `wide` |
| Monitor time | `--minutes N` (curate-monitor) | `CURATE_MONITOR_MINUTES` | `10` |
| Deploy name suffix | `--name-suffix` (deploy.py) | `CURATE_DEPLOY_NAME_SUFFIX` | none: the deployment is named `<workflow-id>` |

- A flag beats the environment variable, which beats the default.
- `CURATE_DEPLOY_NAME_SUFFIX` and `CURATE_MONITOR_MINUTES` can also go in `~/.config/curate/.env`. The
  environment overrides it.
- A session keeps the catalog folder, the attempts and the search mode it started with. The monitor time is fixed when
  monitoring starts.

Stub tests run every rank of a ranked step and require every declared output. They install the
function's packages in a separate uv environment (see "Known gap" in
[How the images work](#3-how-the-images-work)).

The plugin also declares Claude Code plugin settings (`catalog_dir`, `mga_retries`,
`reuse_search`, `monitor_minutes`), but **they don't apply when the plugin is loaded with
`--plugin-dir`**, as above. Use the flags or environment variables.

## Where files live

In the folder you started in (the project):

```text
<project>/
├── workflows/
│   └── <name>-v<N>/              one version, published when you approve Gate 4
│       ├── workflow.yml          the workflow, in CWL
│       ├── inputs.yml            its input values
│       ├── functions/            the code
│       ├── approved.json         what you approved, so it can be run again
│       └── runs/<run-id>/        one run of it
│           ├── bundle/           what was built for FaaSr or Pegasus
│           ├── outputs/          the results
│           ├── monitor-report.md the monitor's details
│           └── state.json        how far the run is
└── .curate/                      add this to .gitignore
    ├── sessions/<session_id>/    one /curate session: its functions, tests and gates
    ├── sketches/                 your sketches
    └── project-id                a random id that marks this project's deployments
```

Elsewhere:

```text
your machine
├── ~/.config/curate/.env       your deploy and Pegasus settings
└── ~/.curate/catalog/          the catalog
the Pegasus host
├── ~/curate-runs/<workflow-id>/<run-id>/   one run (only with an ssh host)
└── ~/curate-images/                        the images
```

For your action repo and bucket, see [Deploy](#4-deploy).

- **Versions are never edited,** including `inputs.yml`: deploy refuses an edited one. To change
  anything, make a new version.
- **`workflows/` is CURATE's folder.** If you already have one that CURATE didn't make, it refuses to
  publish there. Start in another folder.
- **You can commit `workflows/`.** Its `.gitignore` keeps every version and each run's `outputs/` and
  `monitor-report.md`, and ignores the rest. You can edit it.
- **Copying a version** to another project or machine: copy its folder without `runs/`, then deploy it
  there with `--start-at deploy --workflow <workflow-id>`. Don't copy over a version of the same name.

  ```bash
  mkdir -p workflows
  rsync -a --exclude runs maxwell:<project>/workflows/<name>-v<N> workflows/
  ```

- **Old projects** keep their versions in `.curate/workflows/` and their sessions in `.curate/runs/`.
  Both still work; don't move them by hand. New versions go in `workflows/`.
- **Some old sessions and versions can't be deployed any more.** Deploy says so. Make a new version with
  `/curate-skills:curate --start-at emit --from-run <session_id>`.

## License

MIT (`LICENSE`). Parts are derived from the CURATE prototype, MIT, Copyright (c) 2026 Nolan
Cutler — see `NOTICE`.
