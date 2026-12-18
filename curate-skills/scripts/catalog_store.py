"""The catalog on disk, format 2: folders with numbered versions that are never edited (step 13).

  <catalog>/.curate-catalog                 the marker: {"format": 2}
  <catalog>/.curate-catalog.lock            held (flock) by whoever writes
  <catalog>/.tmp/<random>                   a write in progress
  <catalog>/functions/<name>/function.json  labels: name, description, keywords, latest (editable)
  <catalog>/functions/<name>/v<N>/main.py   the code, byte for byte
                                 spec.json  inputs, outputs, params, secrets, what it does
                                 meta.json  packages, spec and code hash, created, from which workflow,
                                            derived_from (name@v<N>, if it came from another catalog version)
  <catalog>/workflows/<name>/workflow.json  labels: name, description, created, latest (editable)
  <catalog>/workflows/<name>/v<N>/workflow.yml, inputs.yml   the published version's files, byte for byte
                                 approved.json  what Gate 4 approved, without the functions' code, and
                                                stored_from (project, session, when)
                                 uses.json  {"format": 1, "steps": [...]}: the function version each step uses
                                            (catalog_workflow.py; it rebuilds the version from these)

The folders are the source of truth: a version exists when its v<N> folder does, and the latest one is
the highest number ("latest" in function.json is a copy, put right by the next save). A function's
name is its ID. It gets a new version when its code or interface changes (function_hash.py);
a save with the code and interface of any existing version returns that one.

A version is checked against its two hashes whenever it is read, so one edited by hand is refused
(DamagedVersion), never used. It harms nothing else: read_all() leaves it out with a warning, and new
code is still saved as the next version. Descriptions and example file names are not hashed or checked.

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
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / LOCK, "a") as fh:
            self._wait_for_lock(fh, timeout)  # released when fh closes, or the process ends
            self._writing = True
            try:
                self.check_format()
                shutil.rmtree(self.root / TMP, ignore_errors=True)  # only a writer uses it, and we are the writer
                if not (self.root / MARKER).exists():
                    self._replace(self.root / MARKER, {"format": FORMAT, "about": "A CURATE catalog (catalog_store.py)"})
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
        formats = {"code": (function_hash.format_of(meta.get("code_hash")), function_hash.CODE_FORMAT),
                   "spec": (function_hash.format_of(meta.get("spec_hash")), function_hash.SPEC_FORMAT)}
        for what, (made, known) in formats.items():
            if made is None or made > known:
                raise DamagedVersion(f"function {name}@v{version} cannot be used: the {what}_hash in {folder / 'meta.json'} "
                                     "is not one this version of CURATE can check")
        differs = [what for what, bad in (
            ("code", function_hash.code_hash(code, formats["code"][0]) != meta["code_hash"]),
            ("spec", _spec_differs(name, spec, meta, formats["spec"][0]))) if bad]
        if differs:
            raise DamagedVersion(f"function {name}@v{version} was changed after it was saved (its {' and '.join(differs)} "
                                 f"{'differ' if len(differs) > 1 else 'differs'}): {folder}; a version is never edited")
        return {"name": name, "version": version, "code": code.decode("utf-8"), "spec": spec, "meta": meta}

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
                      relabel: bool = False, expect: str | None = None, derived_from: str | None = None) -> dict:
        """Save a FunctionSpec (or its dict) with its code: {"name", "version", "created"}. The same code
        and interface as an existing version: that version, and nothing is created. Otherwise the next
        version. `workflow`: where it came from. `keywords`: used by the function's first save only.
        `relabel`: also give an existing function these keywords (None: as they are) and this description
        (next_labels). `expect`: what seen() gave; ChangedMeanwhile if that is no longer so.
        `derived_from`: the catalog version it came from (name@v<N>), kept in a new version's meta.json.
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
                        **({"derived_from": derived_from} if derived_from else {})})})
            before, after = self.next_labels(name, version, function.get("description") if relabel else None,
                                             keywords, relabel)
            if after != before:
                self._replace(folder / "function.json", after)
        return {"name": name, "version": version, "created": not same}

    def next_labels(self, name: str, version: int, description: str | None = None, keywords: list[str] | None = None,
                    relabel: bool = False) -> tuple[dict | None, dict]:
        """function.json as it is (None: there is none) and as a save that gave `version` leaves it; writes
        nothing. `version` may be the next one, not there yet: then `description` is what it will say.

        "latest" follows the folders, also when an earlier save was killed before it got here. The
        description follows the latest version, or with `relabel` the saved function, unless it was edited by
        hand: it is not what was last written. That is the description of the version it was written for, or
        "description_written" if a save changed it without a new version. Keywords change only with `relabel`."""
        folder = self.function_dir(name)
        have = self.versions_in(folder)
        latest, path = max([version, *have]), folder / "function.json"
        saved = self._described(name, latest) if latest in have else description
        if not path.exists():
            return None, {"name": name, "description": (description if version == latest else None) or saved or "",
                          "keywords": list(keywords or []), "latest": latest}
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
        return before, after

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

    def save_workflow(self, name: str, version: int, files: dict[str, bytes], expect: str | None = None) -> dict:
        """Save a workflow version: `files` are WORKFLOW_FILES (inputs.yml optional). Its uses.json steps are
        checked first (check_uses). The same version already there with the same workflow.yml, inputs.yml and
        code: that one, nothing is written ("created": False, "stored_from" of the one there). Another one:
        VersionExists, naming where it came from. `expect`: what seen_workflow() gave; ChangedMeanwhile if
        that is no longer so. workflow.json follows (workflow_labels)."""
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
            if created:
                self.publish(dest, files)
                there.append(version)
            else:
                old = self.get_workflow(name, version)
                if not same_workflow(old["files"], files):
                    raise VersionExists(f"{name} v{version} is already in the catalog {where_from(old['approved'])}, "
                                        "with other content; a version is never overwritten")
            before, after = self.next_workflow_labels(name, there)
            if after != before:
                self._replace(folder / "workflow.json", after)
        return {"name": name, "version": version, "created": created,
                **({} if created else {"stored_from": old["approved"].get("stored_from")})}

    def seen_workflow(self, name: str) -> str:
        folder = self.workflow_dir(name)
        labels = folder / "workflow.json"
        return f"{self.versions_in(folder)} {hashlib.sha256(labels.read_bytes() if labels.exists() else b'').hexdigest()}"

    def next_workflow_labels(self, name: str, have: list[int]) -> tuple[dict | None, dict]:
        """workflow.json as it is (None: none) and as it should be with the versions `have`: "latest" follows
        the folders, and the description the latest version's unless it was edited by hand (it is not the
        description of the version that was latest when it was written). "created" stays."""
        path, latest = self.workflow_dir(name) / "workflow.json", max(have)
        described = self._workflow_described(name, latest) or ""
        if not path.exists():
            return None, {"name": name, "description": described, "created": _now(), "latest": latest}
        before = _read_json(path)
        after = {**before, "latest": latest}
        was = before.get("latest")
        if was != latest and was in have and before.get("description") == self._workflow_described(name, was):
            after["description"] = described or before.get("description", "")
        return before, after

    def _workflow_described(self, name: str, version: int) -> str | None:
        try:
            spec = _read_json(self.workflow_dir(name) / f"v{version}" / "approved.json").get("spec") or {}
        except StoreError:
            return None
        return spec.get("description")


WORKFLOW_FILES = ("workflow.yml", "approved.json", "uses.json")  # and inputs.yml, if the version has one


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
