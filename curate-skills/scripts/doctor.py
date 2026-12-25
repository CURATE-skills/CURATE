#!/usr/bin/env python3
"""curate-doctor: is this machine ready to run curate-skills? Read-only.

  python3 doctor.py [--deploy [--online]] [--pegasus] [--plugin-root DIR] [--catalog-dir DIR]
                    [--config-catalog-dir VALUE] [--json]

Core checks (always): uv; the python3 the write-guard hook runs (>= 3.9); uv can provide
Python 3.13 with the stage packages and FaaSr_py; CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1;
the plugin is not loaded twice; the catalog folder is writable; leftovers of catalog rebuilds (information);
`.curate/` is git-ignored (warn).
--deploy adds: the deploy variables are set (names only) and a GitHub token is available
(GH_PAT, else `gh auth token`). --online adds: the action repo and branch are readable with that
token, and the S3 bucket answers head_bucket (read-only; run through uv with deploy.py's client).
--pegasus adds the Pegasus target: CURATE_PEGASUS_* settings are valid (runtime docker), the
plugin's curate_ir/ tools are present, and pegasus-version, python3 with Pegasus.api + yaml,
HTCondor (condor_q), docker (usable by this user) and a writable ~/curate-images/ work, here or,
when CURATE_PEGASUS_HOST names one, on that ssh host (BatchMode, so it never prompts; it only runs
those read-only commands there). An old CURATE_PEGASUS_IMAGE gives one warning (no longer used).

Prints one line per check: ok / warn / FAIL. Exit 1 if any check that ran FAILed (core, or
deploy when asked for), else 0. Never prints a credential value: every line goes through
leakcheck.redact, with the token doctor fetched itself added.

Runs on the system python3 (3.9+), standard library only, so it works before uv is installed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import envfile  # noqa: E402  (standard library only)
import hostcmd  # noqa: E402  (standard library only)
import leakcheck  # noqa: E402  (standard library only)

PLUGIN_NAME = "curate-skills"
FOREGROUND_VAR = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"
MIN_HOOK_PY = (3, 9)
FAASR_PY = "FaaSr_py==0.1.13"  # as deploy.py / monitor.py / faasr_validate.py
DEPLOY_VARS = ("FAASR_GH_USERNAME", "FAASR_ACTION_REPO", "FAASR_S3_ENDPOINT", "FAASR_S3_BUCKET",
               "FAASR_S3_REGION")  # emit.PLACEHOLDER_VARS: filled into the deploy copy
S3_KEY_VARS = ("S3_AccessKey", "S3_SecretKey")  # or their upper-case spelling, as deploy.env_key
UV_TIMEOUT = 600  # first run downloads Python 3.13 and packages
LAUNCH = f"{FOREGROUND_VAR}=1 claude --plugin-dir <path to curate-skills>"
CLASSIC_HOWTO = ("Create a classic token (GitHub → Settings → Developer settings → Personal access tokens → "
                 "Tokens (classic)) with scopes repo and workflow, and put it in GH_PAT")


class Report:
    def __init__(self):
        self.rows: list[dict] = []
        self.secrets: dict[str, str] = {}  # extra values to redact (a token doctor fetched)

    def add(self, group: str, name: str, status: str, msg: str):
        self.rows.append({"group": group, "check": name, "status": status,
                          "message": leakcheck.redact(msg, extra_values=self.secrets)})

    def failed(self) -> bool:
        return any(r["status"] == "fail" for r in self.rows)


def _run(cmd, timeout=60, **kw):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", f"{type(e).__name__}: {e}"


def _tail(text: str, n=3) -> str:
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return " | ".join(lines[-n:]) if lines else "no output"


# ── core ─────────────────────────────────────────────────────────────────────

def check_uv(r: Report) -> str | None:
    uv = shutil.which("uv")
    if not uv:
        r.add("core", "uv", "fail", "uv not found on PATH. Every curate script runs through uv. Install it "
              "(https://docs.astral.sh/uv/getting-started/installation/), open a new terminal, relaunch.")
        return None
    code, out, err = _run([uv, "--version"], timeout=20)
    r.add("core", "uv", "ok", f"{(out or err).strip() or 'uv'} at {uv}")
    return uv


def check_hook_python(r: Report):
    py = shutil.which("python3")
    if not py:
        r.add("core", "python3 (hook)", "fail", "python3 not found on PATH. The write-guard hook runs "
              "`python3`; without it Claude Code BLOCKS EVERY Write, Edit and Bash call while this plugin "
              "is enabled. Install Python 3.9+ (macOS: `xcode-select --install`), or disable the plugin.")
        return
    code, out, err = _run([py, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"], timeout=30)
    ver = out.strip()
    try:
        ok = code == 0 and tuple(int(x) for x in ver.split(".")[:2]) >= MIN_HOOK_PY
    except ValueError:
        ok = False
    if ok:
        r.add("core", "python3 (hook)", "ok", f"Python {ver} at {py}")
    else:
        r.add("core", "python3 (hook)", "fail", f"python3 at {py} is {ver or 'not runnable'} ({_tail(err)}); "
              "the write-guard hook needs 3.9+, and if it cannot run, Claude Code blocks every Write, Edit "
              "and Bash call while this plugin is enabled. Put Python 3.9+ first on PATH.")


def check_uv_envs(r: Report, uv: str | None):
    if not uv:
        r.add("core", "Python 3.13 + packages", "fail", "not checked: uv is missing (see above).")
        return
    # The stage scripts (spec.py's header: pydantic, rank-bm25, cwl-utils, pyyaml, boto3, pegasus-wms.api) and the FaaSr_py
    # validator, each in its own uv env,
    # exactly as the skills run them. Both are read-only; the validator gets an empty workflow.
    code, out, err = _run([uv, "run", "--quiet", str(SCRIPT_DIR / "spec.py"), "--help"], timeout=UV_TIMEOUT)
    stage_ok = code == 0
    code2, out2, err2 = _run([uv, "run", "--quiet", str(SCRIPT_DIR / "faasr_validate.py")], timeout=UV_TIMEOUT,
                             input="{}")
    try:
        res = json.loads(out2.strip().splitlines()[-1])
        val_ok = not res.get("unavailable")
    except (IndexError, ValueError, AttributeError):
        res, val_ok = {}, False
    if stage_ok and val_ok:
        r.add("core", "Python 3.13 + packages", "ok", "uv provides Python 3.13 with the stage packages "
              f"(pydantic, rank-bm25, cwl-utils, pyyaml, boto3, pegasus-wms.api) and {FAASR_PY} (cached for later runs)")
        return
    what = ([] if stage_ok else [f"stage scripts: {_tail(err)}"]) + \
           ([] if val_ok else [f"FaaSr_py: {res.get('error') or _tail(err2)}"])
    r.add("core", "Python 3.13 + packages", "fail", "uv could not set up Python 3.13 and the pinned "
          "packages (" + "; ".join(what) + "). It needs network access the first time (PyPI and "
          "python-build-standalone); check your connection or proxy, then run doctor again.")


def check_foreground(r: Report, env):
    val = env.get(FOREGROUND_VAR)
    if val == "1":
        r.add("core", FOREGROUND_VAR, "ok", "set to 1: generation waits for each curate-mga subagent")
    elif env.get("CLAUDECODE") != "1":
        r.add("core", FOREGROUND_VAR, "warn", "not inside Claude Code, so this session's value can't be "
              "checked. Run /curate-skills:curate-doctor from Claude Code started with the `curate` alias.")
    else:
        r.add("core", FOREGROUND_VAR, "fail", f"{'not set' if val is None else 'set to ' + repr(val)} in this "
              "Claude Code session: generation would stall after every function. Quit and relaunch with "
              f"the `curate` alias: {LAUNCH}")


def _installed_entries(claude_dir: Path, project: Path) -> tuple[list[str], list[str]]:
    """`curate-skills@<marketplace>` installs that apply to this project: user-scope installs (no
    projectPath) everywhere, project/local-scope ones only here. Returns (enabled, unknown):
    enabled = enabledPlugins says true in the user, project or local settings (later wins);
    unknown = installed but not listed in any of them."""
    try:
        data = json.loads((claude_dir / "plugins" / "installed_plugins.json").read_text())
    except (OSError, ValueError):
        return [], []
    enabled: dict = {}
    for f in (claude_dir / "settings.json", project / ".claude" / "settings.json",
              project / ".claude" / "settings.local.json"):
        try:
            enabled.update(json.loads(f.read_text()).get("enabledPlugins") or {})
        except (OSError, ValueError, AttributeError):
            pass
    on, unknown = [], []
    for key, entries in (data.get("plugins") or {}).items():
        if not key.startswith(PLUGIN_NAME + "@"):
            continue
        for e in entries if isinstance(entries, list) else [entries]:
            e = e or {}
            pp = e.get("projectPath")
            if pp and Path(pp).resolve() != project.resolve():
                continue  # a project/local-scope install for another project
            label = f"{key} ({e.get('scope') or ('project' if pp else 'user')} scope)"
            if enabled.get(key) is True:
                on.append(label)
            elif key not in enabled:
                unknown.append(label)
            break
    return on, unknown


def check_loaded_once(r: Report, plugin_root: str | None, claude_dir: Path, project: Path):
    installed, unknown = _installed_entries(claude_dir, project)
    root = plugin_root if plugin_root and not plugin_root.startswith("${") else None
    fix = "Uninstall it (/plugin uninstall <name>) or drop --plugin-dir from the alias."
    if root is None:
        both = installed + unknown
        if both:
            r.add("core", "loaded once", "warn", "can't tell how the plugin is loaded outside Claude Code; it is "
                  f"also installed as {', '.join(both)}. If your alias uses --plugin-dir: {fix}")
        else:
            r.add("core", "loaded once", "ok", "no installed copy; loaded only via --plugin-dir")
        return
    cache = (claude_dir / "plugins").resolve()
    via_dir = cache not in Path(root).resolve().parents
    if via_dir and installed:
        r.add("core", "loaded once", "fail", f"loaded twice: --plugin-dir {root} and the enabled install "
              f"{', '.join(installed)}. Skills, the subagent and the hook would run twice under one name. {fix}")
    elif via_dir and unknown:
        r.add("core", "loaded once", "warn", f"--plugin-dir {root}, and also installed as {', '.join(unknown)} "
              "(not listed in enabledPlugins, so it may be enabled). Check /plugin; if it is enabled: " + fix)
    else:
        r.add("core", "loaded once", "ok", f"{'--plugin-dir' if via_dir else 'installed'}: {root}")


def resolve_catalog(flag, env, config) -> tuple[Path, str]:
    """As catalog_store.resolve_catalog_dir (without a run): --catalog-dir > CURATE_CATALOG_DIR > plugin setting > default."""
    import settings
    for value, source in ((flag, "--catalog-dir"), (env.get("CURATE_CATALOG_DIR"), "CURATE_CATALOG_DIR"),
                          (settings.plugin_value(config, "catalog_dir"), "plugin setting")):
        if value and str(value).strip() and "${" not in str(value):
            return Path(str(value).strip()).expanduser().resolve(), source
    return ((Path.home() / ".curate" / "catalog").resolve(),
            settings.NOT_FILLED if (config or "").strip() else "default")


def check_catalog(r: Report, flag, env, config):
    path, source = resolve_catalog(flag, env, config)
    if path.exists():
        if not path.is_dir():
            r.add("core", "catalog folder", "fail", f"{path} (from {source}) exists but is not a folder.")
        elif os.access(path, os.W_OK | os.X_OK):
            r.add("core", "catalog folder", "ok", f"{path} (from {source}), writable")
        else:
            r.add("core", "catalog folder", "fail", f"{path} (from {source}) is not writable: Gate 4 cannot "
                  "approve a new version (it reserves the number there) and Gate 5 cannot save. Fix its "
                  "permissions or set CURATE_CATALOG_DIR.")
        return
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if os.access(parent, os.W_OK | os.X_OK):
        r.add("core", "catalog folder", "ok", f"{path} (from {source}) will be created on first use")
    else:
        r.add("core", "catalog folder", "fail", f"{path} (from {source}) can't be created: {parent} is not "
              "writable. Set CURATE_CATALOG_DIR to a writable folder.")


def check_catalog_contents(r: Report, uv: str | None, flag, env, config):
    """What is in the catalog (catalog_cmd.py doctor, read-only): its format, damaged versions, links that
    do not resolve, reservations nothing was published under, leftovers, the lock, older-layout files.
    A damaged version or a broken link is a warning: it stops nothing (reuse and rebuild leave it out)."""
    path, _ = resolve_catalog(flag, env, config)
    if not path.is_dir():
        return  # check_catalog said what happens
    if not uv:
        r.add("catalog", "contents", "warn", "not checked: the catalog checks need uv (see above).")
        return
    code, out, err = _run([uv, "run", "--quiet", str(SCRIPT_DIR / "catalog_cmd.py"), "doctor", "--catalog-dir",
                           str(path)], timeout=UV_TIMEOUT)
    try:
        rows = json.loads(out)["checks"]
    except (ValueError, KeyError, TypeError):
        r.add("catalog", "contents", "warn", f"not checked: catalog_cmd.py doctor failed ({_tail(err or out)}).")
        return
    for row in rows:
        if row["check"] == "folder" and row["status"] == "ok":
            continue  # the core row above says it
        r.add("catalog", row["check"], row["status"], row["text"])


# As catalog_rebuild.py (TEMP_BASE, SESSION_RX, VERSION_RX; a test keeps them the same).
REBUILD_TEMP = "curate-rebuild"
REBUILD_SESSION_RX = re.compile(r"\d+-[0-9a-f]+")
REBUILD_VERSION_RX = re.compile(r"\..+\.tmp-rebuild-\d+-[0-9a-f]+")


def _lock_free(lock: Path) -> bool | None:
    """True if nobody holds the lock, False if someone does, None if it cannot be told. Never creates it;
    a shared lock, at once released, so a rebuild is never kept waiting."""
    try:
        import fcntl
        with open(lock, "r") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return False
            fcntl.flock(fh, fcntl.LOCK_UN)
            return True
    except (OSError, ImportError):
        return None


def rebuild_leftovers(project: Path) -> list[tuple[Path, str]]:
    """[(folder, "running" | "free" | "unknown")]: the temporary folders of catalog rebuilds (their test
    sessions, and unfinished versions in this project's workflows/). Read-only."""
    import tempfile
    out = []
    for base, rx in ((Path(tempfile.gettempdir()) / REBUILD_TEMP, REBUILD_SESSION_RX),
                     (project / "workflows", REBUILD_VERSION_RX)):
        try:
            entries = sorted(base.iterdir()) if base.is_dir() else []
        except OSError:
            continue
        for p in entries:
            if not (p.is_dir() and rx.fullmatch(p.name)):
                continue
            lock = p.with_name(p.name + ".lock")
            free = _lock_free(lock) if lock.exists() else None
            out.append((p, "running" if free is False else "free" if free else "unknown"))
    return out


def check_rebuild_leftovers(r: Report, project: Path):
    """Information only: doctor deletes nothing."""
    for folder, state in rebuild_leftovers(project):
        what = "an unfinished rebuilt version" if folder.parent.name == "workflows" else "a rebuild's test session"
        if state == "running":
            msg = f"{folder}: {what}; its rebuild is still running (its lock is held). Leave it"
        elif state == "free":
            msg = (f"{folder}: {what} left by a rebuild that stopped (its lock is free). It can go: the next rebuild "
                   "deletes it, or delete it by hand")
        else:
            msg = (f"{folder}: {what} with no lock file, so doctor can't tell whether it is still in use. Rebuild "
                   "never deletes it; delete it by hand only if no rebuild is running")
        r.add("catalog", "rebuild leftovers", "ok", msg)


def check_gitignore(r: Report, project: Path):
    git = shutil.which("git")
    if not git:
        r.add("core", ".curate/ ignored", "warn", "git not found; if this project is a git repo, add "
              "`.curate/` to its .gitignore.")
        return
    code, out, _ = _run([git, "-C", str(project), "rev-parse", "--is-inside-work-tree"], timeout=20)
    if code != 0 or out.strip() != "true":
        r.add("core", ".curate/ ignored", "ok", f"{project} is not a git repo")
        return
    code, _, _ = _run([git, "-C", str(project), "check-ignore", "-q", ".curate/"], timeout=20)
    if code == 0:
        r.add("core", ".curate/ ignored", "ok", "git ignores .curate/")
    else:
        r.add("core", ".curate/ ignored", "warn", f"git in {project} does not ignore .curate/ (run state, "
              "subagent locks). Add a line `.curate/` to .gitignore.")


# ── deploy ───────────────────────────────────────────────────────────────────

def _key_set(env, name) -> bool:
    return bool(env.get(name) or env.get(name.upper()))


# What each secret looks like, to catch a truncated paste or two values run together. Only the
# length and prefix are checked; a message never holds the value (or its length).
GH_TOKEN_LENGTHS = {"ghp_": 40, "gho_": 40, "ghu_": 40, "ghs_": 40, "ghr_": 40, "github_pat_": 93}


def secret_shape_problems(env) -> list[str]:
    """Why a secret's shape is implausible, by name only."""
    out = []
    tok = str(env.get("GH_PAT", "")).strip()
    if tok:
        prefix = next((p for p in GH_TOKEN_LENGTHS if tok.startswith(p)), None)
        if prefix is None:
            out.append("GH_PAT does not start like a GitHub token (ghp_… for a classic token): check that the whole "
                       "token was pasted, on its own line")
        elif len(tok) != GH_TOKEN_LENGTHS[prefix]:
            # GitHub doesn't guarantee token lengths: "usually", and only ever a warning
            out.append(f"GH_PAT has an unusual length for a {prefix}… token (usually {GH_TOKEN_LENGTHS[prefix]} "
                       "characters): it may be cut short, or run into the next line")
    access = str(env.get("S3_AccessKey") or env.get("S3_ACCESSKEY") or "").strip()
    secret = str(env.get("S3_SecretKey") or env.get("S3_SECRETKEY") or "").strip()
    aws = access[:4] in ("AKIA", "ASIA")
    if access and (aws and len(access) != 20 or not 3 <= len(access) <= 128):
        out.append("S3_AccessKey has an unusual length for an access key ID" + (" (usually 20 characters)" if aws else "")
                   + ": it may be cut short, or run into the next line")
    if secret and (aws and len(secret) != 40 or not 8 <= len(secret) <= 128):
        out.append("S3_SecretKey has an unusual length for a secret access key" + (" (usually 40 characters)" if aws else "")
                   + ": it may be cut short, or run into the next line")
    return out


def check_secret_shapes(r: Report, env):
    problems = secret_shape_problems(env)
    if problems:
        r.add("deploy", "secret shapes", "warn", "; ".join(problems) + " (values not shown)")
    else:
        r.add("deploy", "secret shapes", "ok", "GH_PAT and the S3 keys have plausible lengths (values not shown)")


def check_settings_file(r: Report, info: dict, deploy: bool):
    """The settings file itself: present, mode 600, readable lines. Names and line numbers only."""
    path = info["path"]
    if not info["exists"]:
        if deploy:
            r.add("deploy", "settings file", "warn", f"{path} not found. Unless every deploy variable is set in the "
                  "environment, copy curate-skills/.env.template there, chmod 600 it and fill it in.")
        return
    notes = []
    if info.get("mode") != "600":
        notes.append(f"mode is {info.get('mode')}, not 600: anyone on this machine may read your token and "
                     f"keys. Run: chmod 600 {path}")
    glued = [p for p in info.get("problems") or [] if "glued together" in p]
    unread = [p for p in info.get("problems") or [] if p not in glued]
    if glued:
        notes.append("; ".join(glued))
    if unread:
        notes.append("lines not read: " + "; ".join(unread))
    if notes:
        r.add("deploy", "settings file", "warn", f"{path}: " + " ".join(notes))
    else:
        r.add("deploy", "settings file", "ok", f"{path}, mode 600")


def _source(sources: dict, name: str) -> str:
    for k, v in sources.items():
        if k.upper() == name.upper():
            return f"{k} ({'environment' if v == 'env' else 'file'})"
    return name


def check_deploy_vars(r: Report, env, sources: dict | None = None) -> bool:
    sources = sources or {}
    missing = [n for n in DEPLOY_VARS if not str(env.get(n, "")).strip()]
    missing += [f"{n} (or {n.upper()})" for n in S3_KEY_VARS if not _key_set(env, n)]
    branch = str(env.get("FAASR_ACTION_BRANCH", "")).strip()
    if missing:
        r.add("deploy", "variables", "fail", f"not set: {', '.join(missing)}. Copy curate-skills/.env.template "
              "to ~/.config/curate/.env, chmod 600 it and fill it in (README, Deploy to FaaSr).")
    else:
        r.add("deploy", "variables", "ok", "set: " + ", ".join(_source(sources, n) for n in DEPLOY_VARS + S3_KEY_VARS)
              + f"; branch {branch or 'main (FAASR_ACTION_BRANCH unset)'} (values not shown)")
    for n in ("GITHUB_REPOSITORY", "GITHUB_REF_NAME"):
        if env.get(n):
            r.add("deploy", "variables", "fail", f"{n} is set here; CURATE's deploy code would use it instead of "
                  "FAASR_GH_USERNAME / FAASR_ACTION_REPO / FAASR_ACTION_BRANCH. Unset it.")
    return not missing


AUTO_MODE_SCRIPTS = ("deploy.py", "monitor.py")
PEGASUS_AUTO_MODE_SCRIPTS = ("pegasus_deploy.py", "monitor.py")  # allow_deploy.py --pegasus


def _settings_files(claude_dir: Path, project: Path) -> list[tuple[str, Path]]:
    return [("user", claude_dir / "settings.json"), ("project", project / ".claude" / "settings.json"),
            ("local", project / ".claude" / "settings.local.json")]


def _bash_rule_covers(rule: str, roots: list[str], script: str) -> bool:
    """True when `rule` is a narrow Bash allow rule that approves `uv run --quiet <root>/scripts/<script> …`.

    Only rules whose fixed text (before the first *) already names this plugin's scripts/ folder
    count: auto mode drops broad rules such as Bash(*) or Bash(uv run *) (checked 2026-11-04)."""
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return False
    pat = rule[5:-1].strip()
    if pat.endswith(":*"):  # legacy prefix form, same as " *"
        pat = pat[:-2] + " *"
    fixed = pat.split("*", 1)[0]
    rx = re.compile("^" + ".*".join(re.escape(p) for p in pat.split("*")) + "$")
    for root in roots:
        if not fixed.startswith(f"uv run --quiet {root}/scripts/"):
            continue
        cmd = f"uv run --quiet {root}/scripts/{script}"
        if rx.match(cmd + " status --run r") or rx.match(cmd):
            return True
    return False


def auto_mode_rule(root: str, script: str) -> str:
    return f"Bash(uv run --quiet {root}/scripts/{script} *)"


def check_auto_mode_rules(r: Report, plugin_root: str | None, claude_dir: Path, project: Path,
                          scripts=AUTO_MODE_SCRIPTS, group="deploy"):
    """Auto mode's classifier blocks deploy's writing steps (the skill's own permissions cover only
    the first turn); a narrow allow rule for deploy.py / monitor.py (Pegasus: pegasus_deploy.py /
    monitor.py) lets them through."""
    flag = " --pegasus" if group == "pegasus" else ""
    root = plugin_root if plugin_root and not plugin_root.startswith("${") else str(SCRIPT_DIR.parent)
    roots = list(dict.fromkeys([root.rstrip("/"), str(Path(root).resolve())]))
    found: dict = {}
    for scope, f in _settings_files(claude_dir, project):
        try:
            allow = (json.loads(f.read_text()).get("permissions") or {}).get("allow") or []
        except (OSError, ValueError, AttributeError):
            continue
        for script in scripts:
            if any(isinstance(x, str) and _bash_rule_covers(x, roots, script) for x in allow):
                found.setdefault(script, scope)
    missing = [s for s in scripts if s not in found]
    if not missing:
        r.add(group, "auto mode", "ok", "allow rules for " + ", ".join(f"{s} ({found[s]} settings)"
                                                                         for s in scripts))
        return
    rules = ", ".join(auto_mode_rule(root, s) for s in missing)
    what = "the Pegasus run" if group == "pegasus" else "deploy"
    r.add(group, "auto mode", "warn", f"In auto mode, {what} will be blocked after the first step. Add: "
          f"{rules} to ~/.claude/settings.json (permissions → allow) — in Claude Code: "
          f"! uv run --quiet {root}/scripts/allow_deploy.py{flag} — or use manual mode for {what}.")


def gh_cli_token() -> str | None:
    gh = shutil.which("gh")
    if not gh:
        return None
    code, out, _ = _run([gh, "auth", "token"], timeout=20)
    return out.strip() if code == 0 and out.strip() else None


def check_token(r: Report, env, sources: dict | None = None) -> str | None:
    tok = str(env.get("GH_PAT", "")).strip()
    if tok:
        r.secrets["GH_PAT"] = tok
        where = {"env": " (environment)", "file": " (file)"}.get((sources or {}).get("GH_PAT"), "")
        r.add("deploy", "GitHub token", "ok", f"from GH_PAT{where} (value not shown)")
        return tok
    tok = gh_cli_token()
    if tok:
        r.secrets["gh auth token"] = tok
        r.add("deploy", "GitHub token", "ok", "from `gh auth token` (GH_PAT unset; value not shown)")
        return tok
    r.add("deploy", "GitHub token", "fail", "no token: GH_PAT is not set and `gh auth token` gave none. "
          f"{CLASSIC_HOWTO} (in ~/.config/curate/.env).")
    return None


def _gh_get(url, token, opener=None):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept": "application/vnd.github+json",
                                               "User-Agent": "curate-skills-doctor"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=20) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), None
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, {}, f"{type(e).__name__}"


# What deploy and monitor do with the token, as fine-grained repository permissions.
FINE_GRAINED_NEEDS = "Contents, Workflows and Actions: read and write; Secrets: read"
# Read-only probes for the read half of those (path under /repos/<user>/<repo>, permission).
FINE_GRAINED_READ_PROBES = (("/contents/?ref={branch}", "Contents: read"),
                            ("/actions/workflows?per_page=1", "Actions: read"))


def token_kind(token: str, headers: dict) -> str:
    """classic (incl. gh's OAuth token): GitHub sends X-OAuth-Scopes. fine-grained: github_pat_…
    and no scope header. other: no scope header and an unknown prefix (e.g. a GitHub App token)."""
    if "x-oauth-scopes" in headers:
        return "classic"
    return "fine-grained" if token.startswith("github_pat_") else "other"


def check_repo_online(r: Report, env, token, opener=None):
    user, repo = str(env.get("FAASR_GH_USERNAME", "")).strip(), str(env.get("FAASR_ACTION_REPO", "")).strip()
    branch = str(env.get("FAASR_ACTION_BRANCH", "")).strip() or "main"
    if not (user and repo and token):
        r.add("deploy", "action repo", "fail", "not checked: FAASR_GH_USERNAME, FAASR_ACTION_REPO or the "
              "token is missing (see above).")
        return
    base = f"https://api.github.com/repos/{user}/{repo}"
    status, headers, body = _gh_get(base, token, opener)
    headers = {k.lower(): v for k, v in headers.items()}
    if status != 200:
        why = {401: f"the token was rejected (expired or revoked?). {CLASSIC_HOWTO}",
               404: "not found, or the token can't see it"}.get(status, f"HTTP {status or body}")
        r.add("deploy", "action repo", "fail", f"{user}/{repo}: {why}. Create the repo (README, Deploy to FaaSr) "
              "or fix FAASR_GH_USERNAME / FAASR_ACTION_REPO / the token.")
        return

    # The repo itself: push allowed, branch exists and is the default branch (as deploy's preflight).
    perms = (body or {}).get("permissions") or {}
    notes = []
    if perms and not perms.get("push"):
        notes.append("you can read it but not push (deploy commits the workflow files and functions)")
    status_b, _, _ = _gh_get(f"{base}/branches/{branch}", token, opener)
    if status_b != 200:
        notes.append(f"branch {branch!r} not found (HTTP {status_b}); create it or set FAASR_ACTION_BRANCH")
    default = (body or {}).get("default_branch")
    if default and default != branch:
        notes.append(f"its default branch is {default!r} but FAASR_ACTION_BRANCH is {branch!r}; deploy needs "
                     "them to be the same")
    if notes:
        r.add("deploy", "action repo", "fail", f"{user}/{repo}: " + "; ".join(notes) + ".")
    else:
        r.add("deploy", "action repo", "ok", f"{user}/{repo} branch {branch}: readable, push allowed, default branch")

    # The token's own permissions.
    kind = token_kind(token, headers)
    if kind == "classic":
        scopes = {x.strip() for x in headers["x-oauth-scopes"].split(",") if x.strip()}
        lack = sorted({"repo", "workflow"} - scopes)
        if lack:
            r.add("deploy", "token permissions", "fail", f"classic token with scopes {sorted(scopes)}: lacks "
                  f"{lack}. Deploy needs repo and workflow (workflow to write .github/workflows/). "
                  f"{CLASSIC_HOWTO}.")
        else:
            r.add("deploy", "token permissions", "ok", "classic token with scopes repo and workflow")
        return
    label = "fine-grained token" if kind == "fine-grained" else "token without a scope header (not classic)"
    denied = []
    for path, perm in FINE_GRAINED_READ_PROBES:
        st, _, _ = _gh_get(base + path.format(branch=branch), token, opener)
        if st in (401, 403, 404):
            denied.append(f"{perm} (HTTP {st})")
    if denied:
        r.add("deploy", "token permissions", "fail", f"{label}: not granted on {user}/{repo}: "
              f"{', '.join(denied)}. Recommended: use a classic token (repo + workflow) instead. "
              f"{CLASSIC_HOWTO}. (A fine-grained token needs {FINE_GRAINED_NEEDS} on this repository.)")
    else:
        r.add("deploy", "token permissions", "warn", f"can't verify scopes ({label}): Contents and Actions "
              "read access confirmed. Recommended: use a classic token (repo + workflow); fine-grained write "
              f"access can't be checked. {CLASSIC_HOWTO}. Otherwise make sure this token has "
              f"{FINE_GRAINED_NEEDS} on {user}/{repo}.")


def check_s3_online(r: Report, uv: str | None, env):
    if not uv:
        r.add("deploy", "S3 bucket", "fail", "not checked: uv is missing.")
        return
    code, out, err = _run([uv, "run", "--quiet", "--no-project", "--python", "3.13", "--with", FAASR_PY,
                           "python", str(Path(__file__).resolve()), "_s3probe"], timeout=UV_TIMEOUT, env=dict(env))
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except (IndexError, ValueError):
        res = {"ok": False, "error": f"probe did not run ({_tail(err)})"}
    bucket = env.get("FAASR_S3_BUCKET", "")
    if res.get("ok"):
        r.add("deploy", "S3 bucket", "ok", f"{bucket} answers head_bucket at {env.get('FAASR_S3_ENDPOINT')}")
    else:
        r.add("deploy", "S3 bucket", "fail", f"{bucket or '(FAASR_S3_BUCKET unset)'}: {res.get('error')}. Check "
              "FAASR_S3_ENDPOINT / FAASR_S3_REGION / the bucket name and that S3_AccessKey / S3_SecretKey "
              "belong to it.")


def s3_probe() -> int:
    """Run under uv (Python 3.13 + FaaSr_py, which pins boto3): head_bucket with deploy.py's client."""
    D = None
    try:
        import deploy as D
        cfg = {"Endpoint": os.environ.get("FAASR_S3_ENDPOINT", "").strip(),
               "Bucket": os.environ.get("FAASR_S3_BUCKET", "").strip(),
               "Region": os.environ.get("FAASR_S3_REGION", "").strip() or None}
        if not cfg["Bucket"]:
            print(json.dumps({"ok": False, "error": "FAASR_S3_BUCKET not set"}))
            return 0
        keys, _, problems = D.s3_keys(cfg)
        if problems:
            print(json.dumps({"ok": False, "error": "; ".join(problems)}))
            return 0
        D.boto3_s3(cfg, *keys).head_bucket(Bucket=cfg["Bucket"])
        print(json.dumps({"ok": True}))
    except Exception as e:  # report the class and S3 error code only, never a message that could hold a value
        err = D._s3_error(e) if D is not None else type(e).__name__
        print(json.dumps({"ok": False, "error": f"head_bucket failed: {err}"}))
    return 0


# ── pegasus ──────────────────────────────────────────────────────────────────

PLUGIN_DIR = SCRIPT_DIR.parent
PEGASUS_TOOLS = ("curate_ir/backends/pegasus_backend.py",
            "curate_ir/runner/curate_run.py")
PEGASUS_RUNTIMES = ("docker", "singularity")
RUNTIME_ONLY_DOCKER = ("CURATE_PEGASUS_RUNTIME is singularity, but step images are Docker images: only the Docker "
                       "runtime is supported. Set CURATE_PEGASUS_RUNTIME=docker (or leave it unset)")
# ~/curate-images/ (where launch keeps the step images) can be written, or created in a writable home.
IMAGES_WRITABLE = 'd="$HOME/curate-images"; if [ -d "$d" ]; then test -w "$d"; else test -w "$HOME"; fi'
pegasus_settings = envfile.pegasus_settings
# An ssh destination as ~/.ssh/config names it, or user@host: never an option (leading '-').
SSH_HOST_RX = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*$")
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=5")
PEGASUS_PY = 'PYTHONPATH="$(pegasus-config --python)" python3 -c "import Pegasus.api, yaml"'


def _on(host: str | None, command: str, timeout=60):
    """Run a shell command here, or on `host` through ssh (no password prompt, 5 s to connect)."""
    if host is None:
        return _run(["sh", "-c", command], timeout=timeout)
    return _run(["ssh", *SSH_OPTS, host, command], timeout=timeout)


def check_pegasus_settings(r: Report, s: dict) -> bool:
    where = f"ssh host {s['host']}" if s["host"] else "this machine (CURATE_PEGASUS_HOST unset or local)"
    bad = []
    if s["host"] and not SSH_HOST_RX.match(s["host"]):
        bad.append(f"CURATE_PEGASUS_HOST {s['host']!r} is not an ssh host name (letters, digits, . _ - @; "
                   "no spaces, not starting with -)")
    if s["runtime"] == "singularity":
        bad.append(RUNTIME_ONLY_DOCKER)
    elif s["runtime"] not in PEGASUS_RUNTIMES:
        bad.append(f"CURATE_PEGASUS_RUNTIME is {s['runtime']!r}; use docker (the default)")
    if bad:
        r.add("pegasus", "settings", "fail", "; ".join(bad) + ". Fix it in ~/.config/curate/.env.")
        return False
    r.add("pegasus", "settings", "ok", f"runs on {where}; runtime {s['runtime']}; each step's image is built at "
          "launch from the workflow's base image (chosen at Gate 2)")
    return True


def check_retired_settings(r: Report, environ, path=None):
    """One warning for an old CURATE_PEGASUS_IMAGE (environment or settings file); nothing fails."""
    w = envfile.retired_image_warning(environ, path)
    if w:
        r.add("settings", "CURATE_PEGASUS_IMAGE", "warn", w + ".")


def check_ir_tools(r: Report, plugin_dir: Path = PLUGIN_DIR):
    missing = [t for t in PEGASUS_TOOLS if not (plugin_dir / t).is_file()]
    if missing:
        r.add("pegasus", "IR tools", "fail", f"missing in the plugin ({plugin_dir}): {', '.join(missing)}. "
              "Reinstall or update curate-skills.")
    else:
        r.add("pegasus", "IR tools", "ok", f"{plugin_dir / 'curate_ir'}")


def check_pegasus_host(r: Report, s: dict):
    """Pegasus, its Python API, HTCondor and the container runtime, here or on the ssh host."""
    host = s["host"]
    there = f" on {host}" if host else ""
    if host:
        # asked before logging in: with ControlMaster auto the login below opens a connection itself
        shared = _run(["ssh", "-O", "check", host], timeout=20)[0] == 0
        code, out, err = _on(host, "true", timeout=20)
        if code != 0:
            if hostcmd.no_login(err):
                fix = (("The shared connection does not answer" if shared else "No shared connection is open")
                       + f": {hostcmd.login_hint(host, err)}. Run it in a terminal (the README's Pegasus "
                       "section has the ssh setup). With an ssh key instead, that command must work without "
                       "asking anything.")
            else:
                fix = f"Check that `ssh {host} true` works in a terminal."
            r.add("pegasus", "ssh", "fail", f"cannot log in to {host} without a prompt ({_tail(err)}). {fix}")
            r.add("pegasus", "pegasus", "fail", f"not checked: {host} is not reachable (see above).")
            return
        r.add("pegasus", "ssh", "ok", f"{host} reachable " + (
            f"through a shared connection (ControlMaster); once it has closed, {hostcmd.login_hint(host)}" if shared
            else "(key-based, no prompt)"))

    code, out, err = _on(host, "pegasus-version")
    ver = (out or "").strip()
    if code != 0 or not ver:
        r.add("pegasus", "pegasus-version", "fail", f"pegasus-version not found or failed{there} ({_tail(err)}). "
              "Install Pegasus 5.1+ (pegasus-env's setup_server.sh install) and put it on PATH.")
        return
    major = ver.split(".")[0]
    r.add("pegasus", "pegasus-version", "ok" if major == "5" else "warn",
          f"Pegasus {ver}{there}" + ("" if major == "5" else "; CURATE is tested with Pegasus 5.1"))

    code, out, err = _on(host, PEGASUS_PY)
    if code != 0:
        r.add("pegasus", "Pegasus Python API", "fail", f"python3{there} cannot import Pegasus.api and yaml with "
              f"PYTHONPATH=$(pegasus-config --python) ({_tail(err)}). Install python3-yaml / Pegasus's Python "
              "package for the system python3.")
    else:
        r.add("pegasus", "Pegasus Python API", "ok", f"python3{there} imports Pegasus.api and yaml")

    code, out, err = _on(host, "condor_q -totals")
    if code != 0:
        r.add("pegasus", "HTCondor", "fail", f"condor_q{there} failed ({_tail(err)}). Is HTCondor installed "
              "and running (`systemctl status condor`)?")
    else:
        r.add("pegasus", "HTCondor", "ok", f"the HTCondor scheduler{there} answers")

    code, out, err = _on(host, "docker info --format '{{.ServerVersion}}'")
    if code != 0:
        r.add("pegasus", "container runtime", "fail", f"docker{there} is not usable by this user "
              f"({_tail(err)}). Install Docker and add the user to the docker group (log out and in); launch "
              "builds each step's image with it.")
    else:
        r.add("pegasus", "container runtime", "ok", f"Docker {out.strip()}{there}, usable by this user")

    code, out, err = _on(host, IMAGES_WRITABLE)
    if code != 0:
        r.add("pegasus", "image folder", "fail", f"~/curate-images/{there} cannot be written by this user (launch "
              "keeps the step images there). Fix its permissions, or those of the home folder.")
    else:
        r.add("pegasus", "image folder", "ok", f"~/curate-images/{there} is writable")


# ── main ─────────────────────────────────────────────────────────────────────

def run_checks(args, env=None, claude_dir: Path | None = None, opener=None) -> Report:
    env = os.environ if env is None else env
    claude_dir = claude_dir or Path.home() / ".claude"
    project = Path(env.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    r = Report()
    uv = check_uv(r)
    check_hook_python(r)
    check_uv_envs(r, uv)
    check_foreground(r, env)
    check_loaded_once(r, args.plugin_root, claude_dir, project)
    check_catalog(r, args.catalog_dir, env, args.config_catalog_dir)
    check_catalog_contents(r, uv, args.catalog_dir, env, args.config_catalog_dir)
    check_rebuild_leftovers(r, project)
    check_gitignore(r, project)
    deploy = args.deploy or args.online
    pegasus = getattr(args, "pegasus", False)
    # Fill unset deploy variables from ~/.config/curate/.env, as deploy.py and monitor.py do
    # (environment wins). Only with --deploy / --pegasus; the file's own check runs whenever it exists.
    names = (envfile.DEPLOY_NAMES if deploy else ()) + (envfile.PEGASUS_NAMES if pegasus else ())
    info = envfile.load(env if names else {}, getattr(args, "env_file", None), names=names or None)
    check_settings_file(r, info, deploy)
    check_retired_settings(r, env, getattr(args, "env_file", None))
    if pegasus:
        s = pegasus_settings(env)
        check_ir_tools(r)
        if check_pegasus_settings(r, s):
            check_pegasus_host(r, s)
        check_auto_mode_rules(r, args.plugin_root, claude_dir, project, PEGASUS_AUTO_MODE_SCRIPTS, "pegasus")
    if deploy:
        check_deploy_vars(r, env, info["sources"])
        check_secret_shapes(r, env)
        token = check_token(r, env, info["sources"])
        check_auto_mode_rules(r, args.plugin_root, claude_dir, project)
        if args.online:
            check_repo_online(r, env, token, opener)
            check_s3_online(r, uv, env)
    return r


def render(r: Report) -> str:
    label = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    w = max((len(x["check"]) for x in r.rows), default=0)
    lines = [f"{label[x['status']]}  {x['group']:6s}  {x['check']:{w}s}  {x['message']}" for x in r.rows]
    n = {s: sum(x["status"] == s for x in r.rows) for s in ("ok", "warn", "fail")}
    lines.append(f"\n{n['ok']} ok, {n['warn']} warn, {n['fail']} FAIL"
                 + (" — fix the FAIL lines above, then run doctor again." if n["fail"] else ""))
    return "\n".join(lines)


def main(argv=None) -> int:
    if (argv if argv is not None else sys.argv[1:])[:1] == ["_s3probe"]:
        return s3_probe()
    p = argparse.ArgumentParser(description="Check that curate-skills can run here (read-only).")
    p.add_argument("--deploy", action="store_true", help="also check deploy variables and a GitHub token")
    p.add_argument("--online", action="store_true", help="with --deploy: also read the action repo and "
                   "head_bucket the S3 bucket (implies --deploy)")
    p.add_argument("--pegasus", action="store_true", help="also check the Pegasus target: settings, "
                   "pegasus-version, its Python API, HTCondor and the container runtime (over ssh when "
                   "CURATE_PEGASUS_HOST names a host)")
    p.add_argument("--plugin-root", help="the plugin folder as loaded (the skill passes ${CLAUDE_PLUGIN_ROOT})")
    p.add_argument("--catalog-dir", help="as /curate --catalog")
    p.add_argument("--config-catalog-dir", help="plugin setting value; empty or unsubstituted = unset")
    p.add_argument("--json", action="store_true", help="print the rows as JSON")
    args = p.parse_args(argv)
    r = run_checks(args)
    print(json.dumps({"ok": not r.failed(), "checks": r.rows}, indent=2) if args.json else render(r))
    return 1 if r.failed() else 0


if __name__ == "__main__":
    sys.exit(main())
