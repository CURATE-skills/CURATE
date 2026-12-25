---
name: curate-catalog
description: Inspect the CURATE catalog — where it is, list, show and search its functions and workflows, change their descriptions and keywords, initialise an empty one, export and import, and rebuild a saved workflow into a project to deploy it — e.g. to start an experiment from an empty or seeded catalog.
argument-hint: "where | list [--functions | --workflows] | show <name> | search <query> | label <name> | init | export <dir> [names...] | import <dir> | rebuild <workflow-id>"
disable-model-invocation: true
allowed-tools: Read, Bash(uv run --quiet ${CLAUDE_PLUGIN_ROOT}/scripts/catalog_cmd.py *)
---

# curate-catalog

Run scripts in the plain form `uv run --quiet <plugin>/scripts/<script>.py …`: no variable assignments, no `&&` chains, no subshells.

Thin wrapper over `uv run --quiet ${CLAUDE_PLUGIN_ROOT}/scripts/catalog_cmd.py`. Every command has
this shape — **the subcommand first**, then its own arguments, then the settings flag (the script
rejects flags placed before the subcommand):

`uv run --quiet ${CLAUDE_PLUGIN_ROOT}/scripts/catalog_cmd.py <subcommand> [its arguments] --config-catalog-dir '${user_config.catalog_dir}'`

For example: `uv run --quiet ${CLAUDE_PLUGIN_ROOT}/scripts/catalog_cmd.py where --config-catalog-dir '${user_config.catalog_dir}'`.
Keep `--config-catalog-dir` in single quotes exactly as written, so the plugin setting is honoured —
if the setting was not filled in, the literal text must reach the script, which treats it as unset.

Arguments: `$ARGUMENTS`

| User asks | Run |
|---|---|
| `where` (or nothing) | `catalog_cmd.py where` — the folder, where the setting came from, what is in it |
| `list` | `catalog_cmd.py list [--functions \| --workflows]` — functions and workflows, the latest version, how many workflows use each function |
| `show <name>` | `catalog_cmd.py show <name>` — a function (latest), `name@v<N>`, or a workflow (`<name>` or `<name>-v<N>`). A name that is both a function and a workflow shows both; add `--function` or `--workflow` for one |
| `search <query>` | `catalog_cmd.py search --query "<query>" --k 5` — wide (the search reuse does); add `--keywords` to search the keywords only |
| `label <name>` | see below |
| `init` | `catalog_cmd.py init` |
| `export <dir> [names]` | `catalog_cmd.py export <dir>` — the whole catalog; or add `--functions <name or name@vN>...` and/or `--workflows <name or name-vN>...` (a workflow brings the function versions it uses). If it refuses because files hold the home folder's path, show the list and ask before repeating it with `--allow-home-path` |
| `import <dir>` | see below |
| `rebuild <workflow-id>` | see below |

Every command prints JSON with a `lines` list: show those lines to the user as they are. Add
`--catalog-dir <dir>` (also after the subcommand) when the user names a folder.

**Changing a description or keywords (`label`).** Write the user's words, unchanged, to a new file under
`/tmp/` (for example `/tmp/curate-label-<a few random letters>.txt`), never in the project or the current
folder, one per line: `description: <text>` and/or `keywords: a, b, c` (a workflow has a description only).
Then run `catalog_cmd.py label <name> --file <the label file>` (with `--function` or `--workflow` if the
script says the name is both), and delete the file afterwards. Never put the user's text on the command
line. It makes no new version, and later saves keep the user's text.

**Importing (`import <dir>`): nothing is written until the user confirms a plan.**

1. Run `catalog_cmd.py import <dir>` and show its lines. It writes nothing.
2. If it lists choices (a function of the export whose name is taken here by another function), ask the user
   with AskUserQuestion, one question per function: **another name** (recommended; ask for the name) or
   **next version**. Write the answers, one per line (`split: name split_words` or `split: next`), to a new
   file under `/tmp/` (for example `/tmp/curate-import-choices-<a few random letters>.txt`), never in the
   project. Run `catalog_cmd.py import <dir> --choices <that file>` and show the completed plan; it still
   writes nothing. With no choices, skip this step.
3. Ask the user to confirm that plan. Only if they do, run the same command with `--confirm <plan ID>` added
   (and the same `--choices` file). If it says the catalog changed meanwhile, show the new plan and ask again.

Imported functions were verified where they were saved, not here; a session that reuses one stub-tests it
here before it runs.

**Rebuilding a saved workflow into a project (`rebuild <workflow-id>`), to deploy it.** Code imported from
another catalog runs on this machine for its stub test, so nothing runs until the user says yes.

1. Run `catalog_cmd.py rebuild <workflow-id> --project-dir <project>` (the project: the current folder unless
   the user names one) and show its lines. It writes and runs nothing. If it refuses, show the `error` and stop.
2. If `to_test` is empty, nothing is tested: run it again with `--confirm <plan ID>` added. Otherwise ask with
   AskUserQuestion whether to run those stub tests (the lines list every step that runs, which are imported,
   their code and the secrets they declare): **Run the tests** or **Stop**. Only on yes, run it again with
   `--confirm <plan ID>`. On Stop, nothing is put into the project.
3. Show its lines. If `stopped` is `failed`, stop there. If it is `not tested here`, ask with AskUserQuestion,
   using its `options`: **Give test data** (ask for a folder of input files, then go back to step 1 with
   `--test-data <folder>` added: the plan is shown again), **Continue anyway** (run the step 2 command again
   with `--continue-untested` added; it is recorded, and "Start this run?" says so), or **Stop**.
4. When it is in the project, tell the user: `/curate-skills:curate --start-at deploy --workflow <workflow-id>`.

The test data folder is only read; its files are never copied into the catalog, the project or an export.

There is no delete command: tell the user to remove folders under `<catalog>/functions/` or `<catalog>/workflows/`
by hand if they want to; `/curate-skills:curate-doctor` then reports any workflow that used them.

**The older layout.** Entries of the older catalog layout (`functions/<id>.json`, `workflows/<id>.json`) are
not read: the commands say once that they are there, and never change or delete them.

## Which catalog is used

First match wins: `--catalog-dir` › the run's pinned folder › `CURATE_CATALOG_DIR` › the
plugin's `catalog_dir` setting › `~/.curate/catalog`. A /curate run pins its folder when it
starts, so changing these later does not affect a run in progress.

## Experiments

- Empty catalog: launch with `CURATE_CATALOG_DIR=$(mktemp -d)`, or `/curate --catalog <empty dir> …`.
- Seeded catalog: `import <an export>` into a fresh folder, then run /curate with `--catalog <that folder>`.
  The E2 MapReduce seed is in the plugin as an export: `${CLAUDE_PLUGIN_ROOT}/tests/fixtures/catalog-e2-export`
  (5 functions and the workflow `mapreduce-word-count-v1`).
