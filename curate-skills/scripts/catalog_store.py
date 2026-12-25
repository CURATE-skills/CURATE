"""The catalog on disk, format 2: folders with numbered versions that are never edited (step 13).

  <catalog>/.curate-catalog                 the marker: {"format": 2}
  <catalog>/.curate-catalog.lock            held (flock) by whoever writes
  <catalog>/.tmp/<random>                   a write in progress
  <catalog>/functions/<name>/function.json  labels: name, description, keywords, latest (editable)
  <catalog>/functions/<name>/v<N>/main.py   the code, byte for byte
                                 spec.json  inputs, outputs, params, secrets, what it does
                                 meta.json  packages, spec and code hash, created, from which workflow,
                                            derived_from (name@v<N>, if it came from another catalog version),
                                            change_note (what an adapted step was asked to change, if it had a note)
  <catalog>/workflows/<name>/workflow.json  labels: name, description, created, latest (editable)
  <catalog>/workflows/<name>/v<N>/workflow.yml, inputs.yml   the published version's files, byte for byte
                                 approved.json  what Gate 4 approved, without the functions' code, and
                                                stored_from (project, session, when)
                                 uses.json  {"format": 1, "steps": [...]}: the function version each step uses
                                            (catalog_workflow.py; it rebuilds the version from these)
  <catalog>/workflows/<name>/reserved/v<N>/reservation.json   the number N, held for the project and session
                                            whose Gate 4 published <name>-v<N> (workflow_id, project, session,
                                            reserved_at); not a version

The folders are the source of truth: a version exists when its v<N> folder does, and the latest one is
the highest number ("latest" in function.json is a copy, put right by the next save). A function's
name is its ID. It gets a new version when its code or interface changes (function_hash.py);
a save with the code and interface of any existing version returns that one.

A version is checked against its two hashes whenever it is read, so one edited by hand is refused
(DamagedVersion), never used. It harms nothing else: read_all() leaves it out with a warning, and new
code is still saved as the next version. Descriptions and example file names are not hashed or checked.

A description someone wrote is kept: function.json keeps "description_written", the text CURATE last
wrote, whenever its description is something else (a user's edit at Gate 5, saved as user_description),
so a later save sees the edit and does not replace it. One edited in the file by hand, without that field,
is recognised the same way: it is not the description of the version it was written for.

Files of the older layout in the same folder (functions/<uuid>.json, workflows/*.json, versions/,
reservations.json, .backup-*) are neither read nor changed; old_entries() counts them.

Writing: one writer at a time, by fcntl.flock as in runstate.run_lock: the system drops it when the
process ends, however it ends, so no lock is ever left behind. A writer waits 30 seconds for it
($CURATE_LOCK_TIMEOUT, or Store(root, lock_timeout=...)), then gives up with CatalogBusy. A version is built in .tmp/ and
renamed into place, so it is there completely or not at all; what a killed process leaves in .tmp/
is removed by the next writer. Files of a version are read-only, folders are not (rm -rf works).
Reading takes no lock and creates nothing.

A workflow version holds no code: each step names a function version with its two hashes, which must
still be that version's when the workflow is saved. A workflow version is never overwritten either: one
with the same files and code is "already there", any other is refused (VersionExists).

Workflow numbers (step 13, commit 7): Gate 4 takes the next number, under the lock, after every version and
reservation of the name here and the project's own version folders (reserve_workflow), and holds it with a
reservation, so two projects never publish the same workflow ID. The reservation stays while the version
exists only in its project (that ID is in use); saving the version here replaces it. A session releases
only its own reservation whose version it never published. Numbers can have gaps; none is used twice.
The older layout's reservations.json and workflow entries are not read for numbering.

Used by Gate 5 (catalog_save.py, catalog_workflow.py) and the reuse stage (catalog_reuse.py). catalog.py
still writes and reads the older layout for its own commands, until it is removed.
Standard library only.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

import function_hash
import ids

FORMAT = 2  # the older layout, which has no marker, counts as 1
MARKER = ".curate-catalog"
LOCK = ".curate-catalog.lock"
LOCK_TIMEOUT = 30.0  # seconds; a save itself takes well under one
LOCK_TIMEOUT_ENV = "CURATE_LOCK_TIMEOUT"
TMP = ".tmp"
NAME = re.compile(r"[a-z0-9_]+")
VERSION_DIR = re.compile(r"v([1-9][0-9]*)")


DEFAULT_CATALOG_DIR = Path.home() / ".curate" / "catalog"


class InputError(Exception):
    pass


# ── catalog dir resolution ───────────────────────────────────────────────────

def _usable(value: str | None) -> bool:
    # a flag, the environment or the run's pinned value (the plugin setting: settings.plugin_value)
    return bool(value and value.strip() and "${" not in value)


def resolve_catalog_dir(catalog_dir: str | None = None, session: str | None = None,
                        config_dir: str | None = None) -> tuple[Path, str]:
    if _usable(catalog_dir):
        return Path(catalog_dir).expanduser().resolve(), "--catalog-dir"
    if session:
        state_path = Path(session) / "state.json"
        if state_path.exists():
            pinned = json.loads(state_path.read_text()).get("catalog_dir")
            if _usable(pinned):
                return Path(pinned).expanduser().resolve(), "run state"
    env = os.environ.get("CURATE_CATALOG_DIR")
    if _usable(env):
        return Path(env).expanduser().resolve(), "CURATE_CATALOG_DIR"
    import settings
    cfg = settings.plugin_value(config_dir, "catalog_dir")
    if cfg:
        return Path(cfg).expanduser().resolve(), "plugin setting"
    return DEFAULT_CATALOG_DIR, settings.NOT_FILLED if (config_dir or "").strip() else "default"


class StoreError(Exception):
    pass


class VersionExists(StoreError):
    pass


class CatalogUnavailable(StoreError):
    """The catalog as a whole cannot be used (another format, no lock): no function can be saved."""


class ChangedMeanwhile(StoreError):
    """The function is not as the caller last saw it."""


class CatalogBusy(CatalogUnavailable):
    """Another process kept the catalog's lock for the whole wait. Nothing was written."""


class Reserved(StoreError):
    """A workflow number is held by another project."""


class LinkProblem(StoreError):
    """A function version a workflow uses is missing, damaged or not the one it recorded."""


class DamagedVersion(StoreError):
    """A version that is not what was saved, or cannot be read."""


def check_name(name: str) -> str:
    """A function's name is a folder name, also on disks that ignore case: lower case only."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise StoreError(f"function name {name!r} must be lower-case letters, digits and underscores only")
    return name


def old_entries(root) -> dict:
    """How many entries of the older layout are in the folder, as catalog.py would find them:
    {"functions", "workflows", "versions", "reservations" (0 or 1), "total"}."""
    root = Path(root)
    n = {"functions": sum(p.is_file() for p in root.glob("functions/*.json")),
         "workflows": sum(p.is_file() for p in root.glob("workflows/*.json")),
         "versions": sum(p.is_dir() for p in root.glob("versions/*")),
         "reservations": int((root / "reservations.json").is_file())}
    return {**n, "total": sum(n.values())}


def _counted(n: dict) -> str:
    parts = [f"{n[k]} {k[:-1] if n[k] == 1 else k}" for k in ("functions", "workflows") if n[k]]
    extra = [x for x, c in (("versions/", n["versions"]), ("reservations.json", n["reservations"])) if c]
    if not parts:
        return "files (" + ", ".join(extra) + ")"
    return " and ".join(parts) + (f", and {', '.join(extra)}" if extra else "")


def old_layout_note(root, has_new: bool) -> str | None:
    """The old-format message: once in each command's output, never remembered in a file."""
    root, n = Path(root), old_entries(root)
    if not n["total"]:
        return None
    if not has_new:
        return (f"{root} has only entries of the older catalog layout ({_counted(n)}). This version of CURATE does "
                "not read them: reuse finds nothing here, and they are not listed. They are left as they are.")
    return f"{root} also has {_counted(n)} of the older layout; they are not read."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_bytes(data: dict) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as e:
        raise StoreError(f"{path} cannot be read ({e})") from e
    if not isinstance(data, dict):
        raise StoreError(f"{path} does not hold a JSON object")
    return data


def _spec_json(function: dict) -> dict:
    """spec.json: the interface that is hashed, with the file names and the rank count of the workflow
    it came from as examples, and what it does."""
    seen = function_hash.interface(function)

    def files(key, slot):
        return [{"slot": f"{slot}{i}", "gets": s["gets"], "type": f.get("type") or "any",
                 "kind": f.get("kind") or "file", "read": f.get("read"),
                 "description": f.get("description") or "", "example_file": f.get("name") or ""}
                for i, (f, s) in enumerate(zip(function.get(key) or [], seen[key], strict=True), 1)]
    return {"description": function.get("description") or "", "inputs": files("inputs", "input"),
            "outputs": files("outputs", "output"),
            "params": {"ranked": seen["ranked"], "example_rank": function.get("rank") or 1},
            "secrets": seen["secrets"]}


def stored_function(name: str, spec: dict, meta: dict) -> dict:
    """A version's spec.json and meta.json as a FunctionSpec's dict (without its code)."""
    def files(key):
        return [{"name": f["example_file"], **{k: f[k] for k in ("type", "kind", "read", "description")}}
                for f in spec[key]]
    return {"name": name, "description": spec["description"], "inputs": files("inputs"), "outputs": files("outputs"),
            "rank": spec["params"]["example_rank"], "dependencies": meta["packages"], "secrets": spec["secrets"]}


def check_function(name: str, version: int, code: bytes, spec: dict, meta: dict, folder) -> dict:
    """A function version as get_function gives it, if its code and spec are those its meta.json hashed;
    DamagedVersion otherwise (also for files that are not in the catalog yet, such as an export's)."""
    formats = {"code": (function_hash.format_of(meta.get("code_hash")), function_hash.CODE_FORMAT),
               "spec": (function_hash.format_of(meta.get("spec_hash")), function_hash.SPEC_FORMAT)}
    for what, (made, known) in formats.items():
        if made is None or made > known:
            raise DamagedVersion(f"function {name}@v{version} cannot be used: the {what}_hash in {Path(folder) / 'meta.json'} "
                                 "is not one this version of CURATE can check")
    try:
        code_differs = function_hash.code_hash(code, formats["code"][0]) != meta["code_hash"]
        text = code.decode("utf-8")
    except (UnicodeDecodeError, ValueError, TypeError) as e:
        raise DamagedVersion(f"function {name}@v{version} cannot be used: its code cannot be read ({e})") from e
    differs = [what for what, bad in (("code", code_differs), ("spec", _spec_differs(name, spec, meta, formats["spec"][0])))
               if bad]
    if differs:
        raise DamagedVersion(f"function {name}@v{version} was changed after it was saved (its {' and '.join(differs)} "
                             f"{'differ' if len(differs) > 1 else 'differs'}): {folder}; a version is never edited")
    return {"name": name, "version": version, "code": text, "spec": spec, "meta": meta}


def _spec_differs(name: str, spec: dict, meta: dict, version: int) -> bool:
    """Whether spec.json or the packages are not those that were hashed. "gets" and "ranked" are written
    out for readers; they must say the same as the fields they come from."""
    try:
        function = stored_function(name, spec, meta)
        seen = function_hash.interface(function)
        shown = {k: [f["gets"] for f in spec[k]] for k in ("inputs", "outputs")}
        return (function_hash.spec_hash(function, version) != meta["spec_hash"]
                or spec["params"]["ranked"] is not seen["ranked"]
                or shown != {k: [f["gets"] for f in seen[k]] for k in shown})
    except (KeyError, TypeError, ValueError, AttributeError):  # fields removed, or of another kind
        return True


def _users(labels: dict, curate: str, user: str | None) -> dict:
    """function.json with the user's description, and "description_written" the text CURATE wrote."""
    if user is None:
        return labels
    out = {k: v for k, v in labels.items() if k != "description_written"}
    out["description"] = user
    if user != curate:
        out["description_written"] = curate
    return out


class Store:
    def __init__(self, root, lock_timeout: float | None = None):
        self.root = Path(root)
        self.lock_timeout = lock_timeout  # seconds, 0: try once; None: the environment's, else LOCK_TIMEOUT
        self._writing = False

    # ── the folder ──

    def check_format(self) -> None:
        """Refuse a catalog made by a newer CURATE (no marker: not used in this format yet)."""
        marker = self.root / MARKER
        if marker.exists() and (found := _read_json(marker).get("format")) != FORMAT:
            raise CatalogUnavailable(f"{self.root} is a catalog of format {found!r}; this version of CURATE reads format {FORMAT}")

    def _timeout(self) -> float:
        value = self.lock_timeout if self.lock_timeout is not None else os.environ.get(LOCK_TIMEOUT_ENV) or LOCK_TIMEOUT
        try:
            seconds = float(value)
        except ValueError:
            seconds = -1
        if not (math.isfinite(seconds) and seconds >= 0):
            raise CatalogUnavailable(f"the wait for the catalog's lock ({LOCK_TIMEOUT_ENV}) must be a number of seconds, "
                             f"0 or more, not {value!r}")
        return seconds

    def _wait_for_lock(self, fh, timeout: float) -> None:
        """flock has no time limit of its own, so ask without blocking until it is free or time is up."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                return fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                left = deadline - time.monotonic()
            except OSError as e:
                raise CatalogUnavailable(f"the catalog {self.root} cannot be locked ({e}); nothing was saved") from e
            if left <= 0:
                path = (self.root / LOCK).resolve()
                raise CatalogBusy(
                    f"the catalog is busy: waited {timeout:g} s for its lock, {path}, which another process holds. "
                    f"Nothing was saved. To see which process: lsof {shlex.quote(str(path))}  Try again when it is done, "
                    f"or set {LOCK_TIMEOUT_ENV} to wait longer (seconds)")
            time.sleep(min(0.05, left))

    @contextlib.contextmanager
    def lock(self):
        """The catalog, for writing: created if needed, other writers kept out, leftovers removed.
        CatalogBusy if another writer does not finish in time."""
        if self._writing:
            raise StoreError("this store already holds the catalog's lock")
        timeout = self._timeout()
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            fh = open(self.root / LOCK, "a")
        except OSError as e:
            raise CatalogUnavailable(f"the catalog {self.root} cannot be written ({e}); nothing was saved") from e
        with fh:
            self._wait_for_lock(fh, timeout)  # released when fh closes, or the process ends
            self._writing = True
            try:
                self.check_format()
                shutil.rmtree(self.root / TMP, ignore_errors=True)  # only a writer uses it, and we are the writer
                if not (self.root / MARKER).exists():
                    try:
                        self._replace(self.root / MARKER, {"format": FORMAT, "about": "A CURATE catalog (catalog_store.py)"})
                    except OSError as e:
                        raise CatalogUnavailable(f"the catalog {self.root} cannot be written ({e}); nothing was saved") from e
                yield self
            finally:
                shutil.rmtree(self.root / TMP, ignore_errors=True)
                self._writing = False

    def init(self) -> None:
        with self.lock():
            (self.root / "functions").mkdir(exist_ok=True)
            (self.root / "workflows").mkdir(exist_ok=True)

    def _tmp(self) -> Path:
        if not self._writing:
            raise StoreError("writing to the catalog needs its lock (with store.lock(): ...)")
        (self.root / TMP).mkdir(exist_ok=True)
        return self.root / TMP / secrets.token_hex(8)

    def _replace(self, path: Path, data: dict) -> None:
        """Write a JSON file that may change (the marker, labels): the old text or the new, never half."""
        tmp = self._tmp()
        tmp.write_bytes(_json_bytes(data))
        os.replace(tmp, path)

    def publish(self, dest: Path, files: dict[str, bytes]) -> None:
        """Create the version folder `dest` with these files ({relative path: bytes}), read-only,
        all at once. Never overwrites: VersionExists if `dest` is there. Needs the lock."""
        tmp = self._tmp()
        if dest.exists():
            raise VersionExists(f"{dest} already exists; a version is never overwritten")
        for rel, data in files.items():
            (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp / rel).write_bytes(data)
            (tmp / rel).chmod(0o444)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(tmp, dest)  # fails if dest has appeared, whatever made it
        except OSError as e:
            if dest.exists():
                raise VersionExists(f"{dest} already exists; a version is never overwritten") from e
            raise

    # ── paths and versions ──

    def function_dir(self, name: str) -> Path:
        return self._named("functions", check_name(name))

    def workflow_dir(self, name: str) -> Path:
        try:
            return self._named("workflows", ids.check_name(name))
        except ids.IdError as e:
            raise StoreError(str(e)) from e

    def _named(self, kind: str, name: str) -> Path:
        """<catalog>/<kind>/<name>; refused if a folder there differs from it only by case (made by hand:
        on a disk that ignores case it would be the same folder)."""
        parent = self.root / kind
        for p in parent.iterdir() if parent.is_dir() else []:
            if p.name != name and p.name.lower() == name:
                raise StoreError(f"{p} and {name!r} differ only by upper and lower case; rename that folder")
        return parent / name

    @staticmethod
    def versions_in(folder: Path) -> list[int]:
        """The version numbers in a function's or workflow's folder, in order."""
        if not folder.is_dir():
            return []
        return sorted(int(m.group(1)) for p in folder.iterdir() if (m := VERSION_DIR.fullmatch(p.name)) and p.is_dir())

    # ── functions: reading ──

    def function_names(self) -> list[str]:
        self.check_format()
        parent = self.root / "functions"
        return sorted(p.name for p in (parent.iterdir() if parent.is_dir() else [])
                      if NAME.fullmatch(p.name) and self.versions_in(p))

    def function_versions(self, name: str) -> list[int]:
        self.check_format()
        return self.versions_in(self.function_dir(name))

    def latest_version(self, name: str) -> int | None:
        return max(self.function_versions(name), default=None)

    def has_version(self, name: str, version: int) -> bool:
        return version in self.function_versions(name)

    def function_labels(self, name: str) -> dict:
        """function.json, with "latest" from the folders (a save may be between the two, or was killed)."""
        latest = self.latest_version(name)
        if latest is None:
            raise StoreError(f"the catalog has no function {name}")
        path = self.function_dir(name) / "function.json"
        labels = _read_json(path) if path.exists() else \
            {"name": name, "description": self._described(name, latest) or "", "keywords": []}
        return {**labels, "latest": latest}

    def get_function(self, name: str, version: int | None = None) -> dict:
        """{"name", "version", "code", "spec", "meta"} of a version (default: the latest). Raises
        DamagedVersion, saying whether the code or the spec differs, if it is not what was saved: also
        for the latest one, which is never replaced by an older one silently."""
        have = self.function_versions(name)
        version = max(have, default=None) if version is None else version
        if version not in have:
            raise StoreError(f"the catalog has no function {name}" + (f"@v{version}" if have else ""))
        folder = self.function_dir(name) / f"v{version}"
        try:
            spec, meta = _read_json(folder / "spec.json"), _read_json(folder / "meta.json")
            code = (folder / "main.py").read_bytes()
        except (OSError, StoreError) as e:
            raise DamagedVersion(f"function {name}@v{version} cannot be used: {e}") from e
        return check_function(name, version, code, spec, meta, folder)

    def read_all(self) -> tuple[list[dict], list[str]]:
        """(every version of every function that can be used, as get_function gives it, and a warning for
        each one left out)."""
        out, warnings = [], []
        for name in self.function_names():
            try:
                numbers = self.function_versions(name)
            except StoreError as e:  # another folder with this name in upper case
                warnings.append(str(e))
                continue
            for v in numbers:
                try:
                    out.append(self.get_function(name, v))
                except DamagedVersion as e:
                    warnings.append(f"skipped: {e}")
        return out, warnings

    # ── functions: saving ──

    def find_version(self, name: str, function) -> int | None:
        """The first version with this code and interface, going by the stored hashes."""
        want = (function_hash.code_hash(function_hash._get(function, "code", "") or ""), function_hash.spec_hash(function))
        folder = self.function_dir(name)
        return next((v for v in self.versions_in(folder) if self._hashes(folder / f"v{v}") == want), None)

    def seen(self, name: str) -> str:
        """What a caller saw of a function: its versions and labels as they are now, for save_function's `expect`."""
        folder = self.function_dir(name)
        labels = folder / "function.json"
        text = labels.read_bytes() if labels.exists() else b""
        return f"{self.versions_in(folder)} {hashlib.sha256(text).hexdigest()}"

    def save_function(self, function, workflow: str = "", keywords: list[str] | None = None,
                      relabel: bool = False, expect: str | None = None, derived_from: str | None = None,
                      user_description: str | None = None, change_note: str | None = None) -> dict:
        """Save a FunctionSpec (or its dict) with its code: {"name", "version", "created"}. The same code
        and interface as an existing version: that version, and nothing is created. Otherwise the next
        version. `workflow`: where it came from. `keywords`: used by the function's first save only.
        `relabel`: also give an existing function these keywords (None: as they are) and this description
        (next_labels). `expect`: what seen() gave; ChangedMeanwhile if that is no longer so.
        `derived_from`: the catalog version it came from (name@v<N>), kept in a new version's meta.json, and
        `change_note` what it was asked to change. `user_description`: what the user wrote (next_labels).
        A damaged version is refused only when it is the one to reuse."""
        if not isinstance(function, dict):
            function = function.model_dump()
        name, code = check_name(function.get("name")), function.get("code") or ""
        if not code.strip():
            raise StoreError(f"function {name} has no code")
        code_hash, spec_hash = function_hash.code_hash(code), function_hash.spec_hash(function)
        with self.lock():
            folder = self.function_dir(name)
            have = self.versions_in(folder)
            if expect is not None and self.seen(name) != expect:
                raise ChangedMeanwhile(f"function {name} was changed in the catalog meanwhile")
            if (folder / "function.json").exists():
                _read_json(folder / "function.json")  # unreadable: say so before anything is written
            same = self.find_version(name, function)
            version = same or max(have, default=0) + 1
            if same:
                self.get_function(name, same)  # refused if it is no longer what was saved
            else:
                self.publish(folder / f"v{version}", {
                    "main.py": code.encode("utf-8"), "spec.json": _json_bytes(_spec_json(function)),
                    "meta.json": _json_bytes({
                        "packages": function_hash.interface(function)["packages"], "spec_hash": spec_hash,
                        "code_hash": code_hash, "created": _now(), "workflow": workflow,
                        **({"derived_from": derived_from} if derived_from else {}),
                        **({"change_note": change_note} if change_note else {})})})
            before, after = self.next_labels(name, version, function.get("description") if relabel else None,
                                             keywords, relabel, user_description)
            if after != before:
                self._replace(folder / "function.json", after)
        return {"name": name, "version": version, "created": not same}

    def next_labels(self, name: str, version: int, description: str | None = None, keywords: list[str] | None = None,
                    relabel: bool = False, user_description: str | None = None) -> tuple[dict | None, dict]:
        """function.json as it is (None: there is none) and as a save that gave `version` leaves it; writes
        nothing. `version` may be the next one, not there yet: then `description` is what it will say.

        "latest" follows the folders, also when an earlier save was killed before it got here. The
        description follows the latest version, or with `relabel` the saved function, unless it was edited by
        hand: it is not what was last written. That is the description of the version it was written for, or
        "description_written" if a save changed it without a new version. Keywords change only with `relabel`.
        `user_description` (the user's edit) is written whatever was there; "description_written" then keeps
        the text CURATE would have written, so later saves keep the edit."""
        folder = self.function_dir(name)
        have = self.versions_in(folder)
        latest, path = max([version, *have]), folder / "function.json"
        saved = self._described(name, latest) if latest in have else description
        if not path.exists():
            after = {"name": name, "description": (description if version == latest else None) or saved or "",
                     "keywords": list(keywords or []), "latest": latest}
            return None, _users(after, after["description"], user_description)
        before = _read_json(path)
        after = {**before, "latest": latest}
        was = before.get("latest")
        wrote = before.get("description_written") or (self._described(name, was) if was in have else None)
        new = description if relabel and description and version == latest else saved if was != latest else None
        if wrote is not None and before.get("description") == wrote:
            if new:  # never to nothing
                after["description"] = new
                after.pop("description_written", None)
                if new != saved:
                    after["description_written"] = new
        elif was != latest:  # edited by hand: from now on it differs from the latest version's
            after.pop("description_written", None)
        if relabel and keywords is not None:
            after["keywords"] = list(keywords)
        if user_description is not None:
            hand = wrote is None or before.get("description") != wrote  # edited before: kept above, not CURATE's
            curate = (new or wrote or saved or "") if hand else after["description"]
            after = _users(after, curate, user_description)
        return before, after

    def relabel(self, name: str, version: int, keywords: list[str] | None = None, user_description: str | None = None,
                expect: str | None = None) -> bool:
        """Give a function the user's keywords and/or description, without a version (a linked step the user
        edited at Gate 5). True if function.json changed."""
        with self.lock():
            if expect is not None and self.seen(name) != expect:
                raise ChangedMeanwhile(f"function {name} was changed in the catalog meanwhile")
            self.get_function(name, version)  # refused if damaged
            before, after = self.next_labels(name, version, None, keywords, keywords is not None, user_description)
            if after != before:
                self._replace(self.function_dir(name) / "function.json", after)
        return after != before

    @staticmethod
    def _hashes(version_dir: Path) -> tuple:
        try:
            meta = _read_json(version_dir / "meta.json")
        except StoreError:  # damaged: not a version to reuse, and no reason to refuse a new one
            return None, None
        return meta.get("code_hash"), meta.get("spec_hash")

    def _described(self, name: str, version: int) -> str | None:
        """The description a version was saved with; None if its spec.json is damaged."""
        try:
            return _read_json(self.function_dir(name) / f"v{version}" / "spec.json").get("description")
        except StoreError:
            return None

    # ── workflows ──

    def workflow_names(self) -> list[str]:
        self.check_format()
        parent = self.root / "workflows"
        return sorted(p.name for p in (parent.iterdir() if parent.is_dir() else [])
                      if ids.NAME.match(p.name) and self.versions_in(p))

    def workflow_versions(self, name: str) -> list[int]:
        self.check_format()
        return self.versions_in(self.workflow_dir(name))

    def workflow_labels(self, name: str) -> dict:
        """workflow.json, with "latest" from the folders."""
        have = self.workflow_versions(name)
        if not have:
            raise StoreError(f"the catalog has no workflow {name}")
        path = self.workflow_dir(name) / "workflow.json"
        labels = _read_json(path) if path.exists() else {"name": name, "description": self._workflow_described(name, max(have)) or ""}
        return {**labels, "latest": max(have)}

    def get_workflow(self, name: str, version: int) -> dict:
        """{"name", "version", "files": {name: bytes}, "uses", "approved"} of a workflow version, as stored
        (its functions are checked when it is rebuilt: catalog_workflow.rebuild). DamagedVersion if a file is
        missing or cannot be read."""
        if version not in self.workflow_versions(name):
            raise StoreError(f"the catalog has no workflow {name} v{version}")
        folder = self.workflow_dir(name) / f"v{version}"
        try:
            files = {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}
            missing = [f for f in WORKFLOW_FILES if f not in files]
            if missing:
                raise StoreError(f"{', '.join(missing)} missing")
            uses, approved = json.loads(files["uses.json"]), json.loads(files["approved.json"])
        except (OSError, ValueError, StoreError) as e:
            raise DamagedVersion(f"workflow {name} v{version} cannot be used: {e} ({folder})") from e
        return {"name": name, "version": version, "files": files, "uses": uses, "approved": approved}

    def check_uses(self, steps: list[dict]) -> None:
        """Each step's function version must be there, undamaged, with the hashes the step recorded.
        LinkProblem otherwise."""
        for u in steps:
            label = f"{u.get('name')}@v{u.get('version')}"
            try:
                got = self.get_function(u["name"], u["version"])
            except DamagedVersion as e:
                raise LinkProblem(f"step {u.get('step')}: {e}") from e
            except StoreError as e:
                raise LinkProblem(f"step {u.get('step')}: function {label} is no longer in the catalog") from e
            if (got["meta"].get("code_hash"), got["meta"].get("spec_hash")) != (u.get("code_hash"), u.get("spec_hash")):
                raise LinkProblem(f"step {u.get('step')}: function {label} in the catalog is not the one this "
                                  "workflow uses (its code or interface hash differs)")

    def save_workflow(self, name: str, version: int, files: dict[str, bytes], expect: str | None = None,
                      description: str | None = None) -> dict:
        """Save a workflow version: `files` are WORKFLOW_FILES (inputs.yml optional). Its uses.json steps are
        checked first (check_uses). The same version already there with the same workflow.yml, inputs.yml and
        code: that one, nothing is written ("created": False, "stored_from" of the one there). Another one:
        VersionExists, naming where it came from. `expect`: what seen_workflow() gave; ChangedMeanwhile if
        that is no longer so. workflow.json follows (workflow_labels); `description`: the user's, for it."""
        uses = json.loads(files["uses.json"])
        with self.lock():
            folder = self.workflow_dir(name)
            if expect is not None and self.seen_workflow(name) != expect:
                raise ChangedMeanwhile(f"workflow {name} was changed in the catalog meanwhile")
            self.check_uses(uses["steps"])
            if (folder / "workflow.json").exists():
                _read_json(folder / "workflow.json")  # unreadable: say so before anything is written
            dest = folder / f"v{version}"
            there = self.versions_in(folder)
            created = version not in there
            held = self.workflow_reservations(name).get(version)
            project = (json.loads(files["approved.json"]).get("stored_from") or {}).get("project")
            if created and held is not None and held.get("project") != project:
                raise Reserved(f"{name} v{version} is reserved {held_by(held)}; this version is from {project}")
            if created:
                self.publish(dest, files)
                there.append(version)
            else:
                old = self.get_workflow(name, version)
                if not same_workflow(old["files"], files):
                    raise VersionExists(f"{name} v{version} is already in the catalog {where_from(old['approved'])}, "
                                        "with other content; a version is never overwritten")
            if held is not None:  # used: the version is here now
                self._unreserve(name, version)
            before, after = self.next_workflow_labels(name, there, description)
            if after != before:
                self._replace(folder / "workflow.json", after)
        return {"name": name, "version": version, "created": created,
                **({} if created else {"stored_from": old["approved"].get("stored_from")})}

    # ── workflow numbers ──

    def workflow_reservations(self, name: str) -> dict[int, dict]:
        """{number: reservation.json} of a workflow name's reservations; one that cannot be read is
        {"unreadable": reason} (it still holds its number)."""
        self.check_format()
        folder = self.workflow_dir(name) / RESERVED
        out = {}
        for n in self.versions_in(folder):
            try:
                out[n] = _read_json(folder / f"v{n}" / "reservation.json")
            except StoreError as e:
                out[n] = {"unreadable": str(e)}
        return out

    def taken_numbers(self, name: str) -> dict[int, str | None]:
        """{number: content hash or None} of a name here: its versions (with the content hash they were
        approved with) and its reservations (None). For ids.versions."""
        out: dict[int, str | None] = {n: None for n in self.workflow_reservations(name)}
        for n in self.workflow_versions(name):
            out[n] = self._workflow_approved(name, n).get("content_hash")
        return out

    def reserve_workflow(self, name: str, project, session: str | None, project_versions) -> dict:
        """Gate 4: hold the next number of workflow `name` for this project and session; the reservation,
        with "reused": True if this session already holds one it never published. `project_versions(name)`
        gives the project's own version numbers of a name: it is read under the lock. The session's other
        reservations it never published (another name, chosen before) are released. CatalogBusy etc. if
        the catalog cannot be used."""
        project = project_key(project)
        with self.lock():
            folder = self.workflow_dir(name)
            mine = self.held_for(name, project, session, project_versions)
            for other, n in self._unpublished(project, session, project_versions):
                if (other, n) != (name, mine and mine["version"]):
                    self._unreserve(other, n)  # chosen before, under another name or number, never published
            if mine:
                return {**mine, "reused": True}
            taken = set(self.versions_in(folder)) | set(self.workflow_reservations(name)) | set(project_versions(name))
            version = max(taken, default=0) + 1
            record = {"workflow_id": ids.workflow_id(name, version), "name": name, "version": version,
                      "project": project, "session": session, "reserved_at": _now()}
            dest = folder / RESERVED / f"v{version}"
            if dest.exists():
                raise VersionExists(f"{dest} already exists")
            try:
                tmp = self._tmp()
                tmp.mkdir()
                (tmp / "reservation.json").write_bytes(_json_bytes(record))
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.rename(tmp, dest)  # whole or not at all; fails if dest has appeared
            except OSError as e:
                raise CatalogUnavailable(f"the catalog {self.root} cannot be written ({e}); nothing was reserved") from e
        return {**record, "reused": False}

    def held_for(self, name: str, project, session: str | None, project_versions) -> dict | None:
        """This session's reservation of `name` whose version it has not published yet (its number is the
        one its Gate 4 takes again), or None. Reads only."""
        return next((self.workflow_reservations(name)[n] for other, n in self._unpublished(project, session, project_versions)
                     if other == name), None)

    def _unpublished(self, project, session: str | None, project_versions) -> list[tuple[str, int]]:
        if session is None:
            return []
        project, out = project_key(project), []
        for other in self._reservation_names():
            for n, held in self.workflow_reservations(other).items():
                if held.get("session") == session and held.get("project") == project and \
                        n not in project_versions(other) and n not in self.workflow_versions(other):
                    out.append((other, n))
        return out

    def release_reservation(self, name: str, version: int, project, session: str | None) -> bool:
        """Release this session's reservation of `name` v`version` (its version was not published)."""
        with self.lock():
            held = self.workflow_reservations(name).get(version)
            if not held or held.get("project") != project_key(project) or held.get("session") != session:
                return False
            self._unreserve(name, version)
            return True

    def _unreserve(self, name: str, version: int) -> None:
        folder = self.workflow_dir(name) / RESERVED
        shutil.rmtree(folder / f"v{version}", ignore_errors=True)
        with contextlib.suppress(OSError):
            folder.rmdir()  # only when no other reservation is left
        with contextlib.suppress(OSError):
            folder.parent.rmdir()  # a name with nothing else in it

    def _reservation_names(self) -> list[str]:
        parent = self.root / "workflows"
        return sorted(p.name for p in (parent.iterdir() if parent.is_dir() else [])
                      if ids.NAME.match(p.name) and self.versions_in(p / RESERVED))

    def _workflow_approved(self, name: str, version: int) -> dict:
        try:
            return _read_json(self.workflow_dir(name) / f"v{version}" / "approved.json")
        except StoreError:
            return {}

    def seen_workflow(self, name: str) -> str:
        folder = self.workflow_dir(name)
        labels = folder / "workflow.json"
        return f"{self.versions_in(folder)} {hashlib.sha256(labels.read_bytes() if labels.exists() else b'').hexdigest()}"

    def next_workflow_labels(self, name: str, have: list[int], description: str | None = None) -> tuple[dict | None, dict]:
        """workflow.json as it is (None: none) and as it should be with the versions `have`: "latest" follows
        the folders, and the description the latest version's unless it was edited by hand (it is not the
        description of the version that was latest when it was written). "created" stays. `description`: the
        user's, written whatever was there (it is not a version's, so later saves keep it)."""
        path, latest = self.workflow_dir(name) / "workflow.json", max(have)
        described = self._workflow_described(name, latest) or ""
        if not path.exists():
            return None, {"name": name, "description": description or described, "created": _now(), "latest": latest}
        before = _read_json(path)
        after = {**before, "latest": latest}
        was = before.get("latest")
        if was != latest and was in have and before.get("description") == self._workflow_described(name, was):
            after["description"] = described or before.get("description", "")
        if description:
            after["description"] = description
        return before, after

    def relabel_workflow(self, name: str, description: str) -> bool:
        """Give a workflow the user's description, without a version (later saves keep it: it is not a
        version's). True if workflow.json changed."""
        with self.lock():
            have = self.workflow_versions(name)
            if not have:
                raise StoreError(f"the catalog has no workflow {name}")
            before, after = self.next_workflow_labels(name, have, description)
            if after != before:
                self._replace(self.workflow_dir(name) / "workflow.json", after)
        return after != before

    def _workflow_described(self, name: str, version: int) -> str | None:
        try:
            spec = _read_json(self.workflow_dir(name) / f"v{version}" / "approved.json").get("spec") or {}
        except StoreError:
            return None
        return spec.get("description")


WORKFLOW_FILES = ("workflow.yml", "approved.json", "uses.json")  # and inputs.yml, if the version has one
RESERVED = "reserved"


def project_key(project) -> str:
    """How a project is named in reservations and stored_from: its resolved path."""
    return str(Path(project).resolve())


def held_by(held: dict) -> str:
    if held.get("unreadable"):
        return f"(its reservation.json cannot be read: {held['unreadable']})"
    return f"by {held.get('project') or 'an unknown project'} (session {held.get('session')}, {held.get('reserved_at')})"


def same_workflow(a: dict[str, bytes], b: dict[str, bytes]) -> bool:
    """The same version: the same workflow.yml and inputs.yml, and each step the same code (so the same
    version hash); approved.json may differ in when, where and by which session it was approved."""
    def code(files):
        return [(u.get("step"), u.get("kind"), u.get("code_hash")) for u in json.loads(files["uses.json"]).get("steps") or []]
    return all(a.get(f) == b.get(f) for f in ("workflow.yml", "inputs.yml")) and code(a) == code(b)


def where_from(approved: dict) -> str:
    src = approved.get("stored_from") or {}
    parts = [f"from {src['project']}" if src.get("project") else "from an unknown project",
             *([f"session {src['session']}"] if src.get("session") else []),
             *([f"saved {src['saved_at']}"] if src.get("saved_at") else [])]
    return f"({', '.join(parts)})"
