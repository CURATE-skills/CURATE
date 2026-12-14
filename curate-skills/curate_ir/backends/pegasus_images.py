"""The step images of a CURATE Pegasus workflow, built on the Pegasus host (step 10).

  python3 pegasus_backend.py image FOLDER/workflow.yml [--where NAME] [--timeout 1800]

FOLDER is the bundle prepare wrote: its workflow.yml carries curate.images ({"base", "steps":
{step: hash}, "images": {hash: {"packages"}}}) and FOLDER/images/<hash>/Dockerfile. For each hash,
run as the launching user, in ~/curate-images/ (the real path of that user's home):

  a. <hash>.tar exists                      -> reused
  b. else take <hash>.lock (flock) and look for the tar again (another launch may have built it)
  c. the base image is present (docker image inspect), else docker pull; a failed pull stops with
     "<where> couldn't download base image X. Only public registry images are supported." and
     docker's error in parentheses
  d. docker build -t curate-env:<hash> (no --pull: the base just checked is the one used)
  e. one docker run checks that python3 and pip run in the image and imports each declared package
     (distribution -> import name: packages_distributions() inside the image, then IMPORT_NAMES,
     then "-" -> "_"); pip refusing an externally managed base (PEP 668) is said plainly
  f. writes <hash>.Dockerfile, <hash>.freeze (pip freeze, plus the base image's digest) and
     <hash>.log, then docker save to a temporary file in the same folder, renamed into place last:
     the tar only ever exists complete, and it is what marks the image done. A failure in c-e, or
     before them, leaves <hash>.log too, starting with a header: time, base, what failed
  then, for every step on every launch (reused images too): its code is imported inside its image
  (docker run --rm, the bundle's functions/ mounted read-only, the module loaded without calling
  main), so an import its packages do not provide stops the launch before submit. A tag missing
  from Docker (e.g. after a prune) is loaded back from the tar first (docker load -i).
  g. everything shares one deadline (--timeout, 1800 s); past it: "the build may still be running on
     <where>; it's safe to run launch again". The lock means one hash is never built twice at once.

Building and tagging (build_image) is kept apart from delivering the tar (save_tar), so a registry
delivery can be added later. Docker only. Standard library only (+ PyYAML through the backend's load);
runs on the host's system python3. Prints JSON {"ok", "images": {hash: {...}}, "error"}.
"""
from __future__ import annotations

import fcntl
import json
import os
import socket
import subprocess
import time
from pathlib import Path

DEFAULT_TIMEOUT = 1800
IMAGES_DIR = "curate-images"
TAG = "curate-env:{h}"
LOCK_POLL = 2.0

# distribution -> import name, for when the image's own metadata cannot say (packages_distributions()
# is asked first). Keys are normalized (lower case, "-").
IMPORT_NAMES = {
    "scikit-learn": "sklearn", "scikit-image": "skimage", "beautifulsoup4": "bs4", "pillow": "PIL",
    "pyyaml": "yaml", "opencv-python": "cv2", "opencv-python-headless": "cv2",
    "opencv-contrib-python": "cv2", "python-dateutil": "dateutil", "pymupdf": "fitz",
    "python-dotenv": "dotenv", "pypdf2": "PyPDF2", "attrs": "attr", "protobuf": "google.protobuf",
    "msgpack-python": "msgpack", "pyzmq": "zmq", "pycryptodome": "Crypto", "python-docx": "docx",
    "python-pptx": "pptx", "faiss-cpu": "faiss", "tensorflow-cpu": "tensorflow", "pytorch": "torch",
    "netcdf4": "netCDF4", "gdal": "osgeo", "pyopenssl": "OpenSSL", "markdown": "markdown",
    "typing-extensions": "typing_extensions", "jinja2": "jinja2", "lxml": "lxml",
}

# Run inside the image with python3: python3, pip, pip freeze and each package's import, as JSON.
CHECK_SCRIPT = r"""
import importlib, json, subprocess, sys
pkgs, table = json.loads(sys.argv[1]), json.loads(sys.argv[2])
norm = lambda s: s.lower().replace("_", "-").replace(".", "-")
out = {"python": sys.version.split()[0], "imports": {}}
pip = subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True, text=True)
out["pip"] = pip.returncode == 0
out["pip_error"] = (pip.stderr or pip.stdout).strip()[-500:]
freeze = subprocess.run([sys.executable, "-m", "pip", "freeze"], capture_output=True, text=True)
out["freeze"] = freeze.stdout
try:
    from importlib.metadata import packages_distributions
    by_dist = {}
    for mod, dists in packages_distributions().items():
        for d in dists:
            by_dist.setdefault(norm(d), []).append(mod)
except Exception:
    by_dist = {}
for p in pkgs:
    found = sorted(m for m in by_dist.get(p, []) if not m.startswith("_"))
    names = found or ([table[p]] if p in table else [p.replace("-", "_")])
    if p in table and table[p] in names:
        names = [table[p]] + [n for n in names if n != table[p]]
    errors = []
    for name in names:
        try:
            importlib.import_module(name)
            out["imports"][p] = {"ok": True, "module": name}
            break
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {e}")
    else:
        out["imports"][p] = {"ok": False, "module": names[0], "error": "; ".join(errors)[-500:]}
print("CURATE_CHECK " + json.dumps(out))
"""


# Run inside a step's image: load its code as a module (top-level imports run; main is not called).
IMPORT_SCRIPT = r"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("curate_step", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
except ModuleNotFoundError as e:
    print("CURATE_MISSING " + (e.name or str(e)).split(".")[0], flush=True)
    sys.exit(3)
print("CURATE_IMPORTED", flush=True)
"""


class ImageError(Exception):
    pass


class Deadline:
    def __init__(self, seconds: float, where: str):
        self.seconds = seconds
        self.end = time.monotonic() + seconds
        self.where = where

    def left(self) -> float:
        left = self.end - time.monotonic()
        if left <= 0:
            raise ImageError(self.timeout_message())
        return left

    def timeout_message(self) -> str:
        return f"the build may still be running on {self.where}; it's safe to run launch again"


def _run(argv, timeout):
    """(exit code, stdout, stderr). Tests replace RUN."""
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


RUN = _run


def docker(dl: Deadline, *args):
    try:
        return RUN(["docker", *args], timeout=dl.left())
    except subprocess.TimeoutExpired:
        raise ImageError(dl.timeout_message()) from None
    except OSError as e:  # no docker command on this host
        raise ImageError(f"docker could not be started on {dl.where}: {e}") from None


def images_root() -> Path:
    """~/curate-images/ of the user running this, through any symlink in the home path."""
    return Path(os.path.realpath(os.path.expanduser("~"))) / IMAGES_DIR


def tail(text: str, n: int = 12) -> str:
    return "\n".join((text or "").strip().splitlines()[-n:])


# ── c, d: the base and the build ─────────────────────────────────────────────

def ensure_base(dl: Deadline, base: str, log: list[str]) -> None:
    log.append(f"$ docker image inspect {base}")  # before it runs: a timeout still shows which command
    code, _, err = docker(dl, "image", "inspect", base)
    if code == 0:
        log.append("present")
        return
    log += [err.strip(), f"$ docker pull {base}"]
    code, out, err = docker(dl, "pull", base)
    log.append(f"{out}{err}")
    if code != 0:
        raise ImageError(f"{dl.where} couldn't download base image {base}. Only public registry images are "
                         f"supported. (docker pull: {tail(err or out, 3)})")


def build_image(dl: Deadline, h: str, base: str, context: Path, log: list[str]) -> None:
    """docker build -t curate-env:<hash> from images/<hash>/ (the Dockerfile alone is the context)."""
    code, out, err = docker(dl, "build", "-t", TAG.format(h=h), str(context))
    log.append(f"$ docker build -t {TAG.format(h=h)} {context}\n{out}{err}")
    if code != 0:
        text = out + err
        if "externally-managed-environment" in text or "externally managed" in text:
            raise ImageError(f"pip in base image {base} refuses to install packages: its Python is externally "
                             "managed (PEP 668). Choose a base whose pip may install, such as python:3.13-slim, "
                             "at Gate 2 (a new version).")
        raise ImageError(f"docker build of image {h} (FROM {base}) failed on {dl.where}:\n{tail(text)}")


# ── e: what runs in the image ────────────────────────────────────────────────

def check_image(dl: Deadline, h: str, base: str, packages: list[str], steps: list[str], log: list[str]) -> dict:
    code, out, err = docker(dl, "run", "--rm", "--network", "none", "--entrypoint", "python3", TAG.format(h=h),
                            "-c", CHECK_SCRIPT, json.dumps(packages), json.dumps(IMPORT_NAMES))
    log.append(f"$ docker run --rm --network none --entrypoint python3 {TAG.format(h=h)} -c <check>\n{out}{err}")
    line = next((l for l in out.splitlines() if l.startswith("CURATE_CHECK ")), None)
    if code != 0 or line is None:
        raise ImageError(f"python3 does not run in image {h} (FROM {base}); a base needs Python 3 and pip: "
                         f"{tail(err or out, 3)}")
    res = json.loads(line[len("CURATE_CHECK "):])
    if not res.get("pip"):
        raise ImageError(f"pip does not run in image {h} (FROM {base}); a base needs Python 3 and pip: "
                         f"{res.get('pip_error')}")
    bad = {p: r for p, r in res["imports"].items() if not r["ok"]}
    if bad:
        who = ", ".join(steps)
        raise ImageError("; ".join(f"package {p} is installed in image {h} (steps {who}) but `import {r['module']}` "
                                   f"fails: {r.get('error')}" for p, r in sorted(bad.items())))
    return res


def base_digest(dl: Deadline, base: str) -> str:
    code, out, _ = docker(dl, "image", "inspect", "--format", "{{json .RepoDigests}}", base)
    try:
        digests = json.loads(out) if code == 0 else []
    except ValueError:
        digests = []
    return digests[0] if digests else f"{base} (no registry digest)"


# ── f: the tar, complete or not at all ───────────────────────────────────────

def save_tar(dl: Deadline, h: str, root: Path) -> Path:
    """docker save to a temporary file next to the tar, renamed into place: never a partial tar."""
    final = root / f"{h}.tar"
    tmp = root / f".{h}.tar.tmp-{os.getpid()}"
    try:
        code, out, err = docker(dl, "save", "-o", str(tmp), TAG.format(h=h))
        if code != 0 or not tmp.is_file():
            raise ImageError(f"docker save of image {h} failed on {dl.where}: {tail(err or out, 3)}")
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            tmp.unlink()
    return final


def failure_header(base: str, error: ImageError) -> str:
    """The top of <hash>.log when the image was not made."""
    return (f"# time: {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n# base image: {base}\n"
            f"# failed: {str(error).splitlines()[0]}\n")


# ── a–g for one hash ─────────────────────────────────────────────────────────

def remove_stale_temps(root: Path, h: str, older_than: float) -> list[str]:
    """With the lock held: the .<hash>.tar.tmp-* files of launches killed mid-save, older than a whole
    deadline (a newer one may still belong to a save that outlived its launch's timeout)."""
    gone, now = [], time.time()
    for p in root.glob(f".{h}.tar.tmp-*"):
        try:
            if now - p.stat().st_mtime > older_than:
                p.unlink()
                gone.append(p.name)
        except OSError:
            pass
    return gone


def lock(dl: Deadline, path: Path):
    """An exclusive flock on `path`, waiting until the deadline. Returns the open file (keep it)."""
    f = open(path, "a")
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            try:
                time.sleep(min(LOCK_POLL, dl.left()))
            except ImageError:
                f.close()
                raise


def ensure(dl: Deadline, folder: Path, h: str, base: str, packages: list[str], steps: list[str]) -> dict:
    root = images_root()
    root.mkdir(parents=True, exist_ok=True)
    tar = root / f"{h}.tar"
    rec = {"tar": str(tar), "steps": steps, "packages": packages, "base": base}
    if tar.is_file():
        return {**rec, "source": "reused"}
    held = lock(dl, root / f"{h}.lock")
    try:
        if tar.is_file():  # built by another launch while this one waited
            return {**rec, "source": "reused"}
        remove_stale_temps(root, h, dl.seconds)
        context = folder / "images" / h
        log: list[str] = []
        try:
            if not (context / "Dockerfile").is_file():
                raise ImageError(f"{context}/Dockerfile is missing from the workflow folder")
            ensure_base(dl, base, log)
            build_image(dl, h, base, context, log)
            res = check_image(dl, h, base, packages, steps, log)
            digest = base_digest(dl, base)
        except ImageError as e:
            log.insert(0, failure_header(base, e))
            raise
        finally:
            (root / f"{h}.log").write_text("\n".join(log))
        (root / f"{h}.Dockerfile").write_text((context / "Dockerfile").read_text())
        (root / f"{h}.freeze").write_text(f"# base image: {digest}\n# python {res['python']}\n{res['freeze']}")
        save_tar(dl, h, root)
        return {**rec, "source": "built"}
    finally:
        held.close()


# ── every step: its code imports in its image ────────────────────────────────

def ensure_tag(dl: Deadline, h: str) -> bool:
    """curate-env:<hash> is in Docker; loaded from the tar if it is not (pruned). True if loaded."""
    code, _, _ = docker(dl, "image", "inspect", TAG.format(h=h))
    if code == 0:
        return False
    tar = images_root() / f"{h}.tar"
    if not tar.is_file():
        raise ImageError(f"image {h} is neither in Docker nor in {tar}; run launch again to build it")
    code, out, err = docker(dl, "load", "-i", str(tar))
    if code != 0:
        raise ImageError(f"docker load -i {tar} failed on {dl.where}: {tail(err or out, 3)}")
    return True


def code_of(meta: dict, step: str) -> str | None:
    """The step's code file in the folder (functions/<file>.py), from curate.replicas."""
    return next((rel for lfn, rel in sorted((meta.get("replicas") or {}).items())
                 if lfn.startswith(f"code__{step}__")), None)


def check_step(dl: Deadline, folder: Path, meta: dict, step: str, h: str) -> None:
    rel = code_of(meta, step)
    if not rel:
        raise ImageError(f"step {step} has no code file in curate.replicas")
    functions = (folder / "functions").resolve()
    code, out, err = docker(dl, "run", "--rm", "--network", "none",
                            "-v", f"{functions}:/curate/functions:ro", "--entrypoint", "python3",
                            TAG.format(h=h), "-c", IMPORT_SCRIPT, f"/curate/{rel}")
    if code == 0 and "CURATE_IMPORTED" in out:
        return
    missing = next((l.split(" ", 1)[1].strip() for l in out.splitlines() if l.startswith("CURATE_MISSING ")), None)
    if missing:
        raise ImageError(f"step {step} imports {missing}, which isn't in its image; declare it and make a new version")
    raise ImageError(f"step {step}: its code fails when imported in its image {h}:\n{tail(err or out)}")


def build_all(wf: dict, where: str | None = None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Every image of the workflow (the backend's load() result), in hash order."""
    where = where or socket.gethostname().split(".")[0]
    meta = (wf.get("_meta") or {}).get("images")
    if not meta or not meta.get("steps"):
        return {"ok": False, "error": "the workflow has no curate.images: it was prepared before step images; "
                                      "prepare it again (a new run)"}
    folder = Path(wf["_folder"])
    by_hash: dict[str, list[str]] = {}
    for step, h in sorted(meta["steps"].items()):
        by_hash.setdefault(h, []).append(step)
    dl = Deadline(timeout, where)
    out = {"ok": True, "where": where, "root": str(images_root()), "base": meta["base"], "images": {}}
    for h in sorted(by_hash):
        packages = (meta["images"].get(h) or {}).get("packages") or []
        try:
            out["images"][h] = ensure(dl, folder, h, meta["base"], packages, by_hash[h])
        except ImageError as e:
            return {**out, "ok": False, "error": str(e), "failed": h}
    out["steps"] = {}
    for h in sorted(by_hash):
        try:
            if ensure_tag(dl, h):
                out["images"][h]["loaded_from_tar"] = True
            for step in by_hash[h]:
                check_step(dl, folder, wf["_meta"], step, h)
                out["steps"][step] = {"image_hash": h, "image_source": out["images"][h]["source"],
                                      "base_image": meta["base"]}
        except ImageError as e:
            return {**out, "ok": False, "error": str(e), "failed": h}
    return out
