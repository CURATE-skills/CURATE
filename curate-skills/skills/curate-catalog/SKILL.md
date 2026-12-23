---
name: curate-catalog
description: Inspect the CURATE catalog — where it is, list, show and search its functions and workflows, change their descriptions and keywords, initialise an empty one — e.g. to start an experiment from an empty catalog.
argument-hint: "where | list [--functions | --workflows] | show <name> | search <query> | label <name> | init"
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

Every command prints JSON with a `lines` list: show those lines to the user as they are. Add
`--catalog-dir <dir>` (also after the subcommand) when the user names a folder.

**Changing a description or keywords (`label`).** Write the user's words, unchanged, to
`.curate/catalog-label.txt` in the project, one per line: `description: <text>` and/or
`keywords: a, b, c` (a workflow has a description only). Then run
`catalog_cmd.py label <name> --file .curate/catalog-label.txt` (with `--function` or `--workflow` if the
script says the name is both). Never put the user's text on the command line. It makes no new version, and
later saves keep the user's text.

Not here yet: `export` and `import` (a later release), and rebuilding a saved workflow into a project. There
is no delete command: tell the user to remove folders under `<catalog>/functions/` or `<catalog>/workflows/`
by hand if they want to; `/curate-skills:curate-doctor` then reports any workflow that used them.

**The older layout.** Entries of the older catalog layout (`functions/<id>.json`, `workflows/<id>.json`) are
not read: the commands say once that they are there, and never change or delete them.

## Which catalog is used

First match wins: `--catalog-dir` › the run's pinned folder › `CURATE_CATALOG_DIR` › the
plugin's `catalog_dir` setting › `~/.curate/catalog`. A /curate run pins its folder when it
starts, so changing these later does not affect a run in progress.

## Experiments

- Empty catalog: launch with `CURATE_CATALOG_DIR=$(mktemp -d)`, or `/curate --catalog <empty dir> …`.
- Seeded catalog: not possible in this release. The E2 MapReduce seed in the plugin
  (`tests/fixtures/catalog-e2-mapreduce/`) is in the older layout, which is not read; it becomes an export
  that `import` can read once import is here.
