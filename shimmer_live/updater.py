"""Update Shimmer Live from its GitHub releases.

The app checks the latest release (version tags v0.3.4, ...) and, when it is newer, downloads and installs it.
How depends on how this copy was installed:

  exe      the packaged app (ShimmerLive.exe from the release zip): download the zip of this platform
  source   a source folder run with run_linux.sh / run_windows.bat: download the tag's source zip
  git      a git clone: fast-forward to the tag (only with no local changes)
  manual   anything else (e.g. a packaged app with no zip for this platform): open the release page

The running app cannot replace its own files (on Windows they are locked), so the new files are unpacked into
a staging folder and a helper process finishes the job once the app has closed: it waits for the app to exit,
copies the new files over the old ones and starts the app again. The helper is the NEW version's code
(`--finish-update`): the staged ShimmerLive.exe for the packaged app, the staged source for a source folder.

Standard library only: the helper runs before anything else is known to work.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import __version__

log = logging.getLogger("shimmerlive.update")

REPO = "CP-Tech-Research-Lab/shimmer_live"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
SOURCE_ZIP = f"https://github.com/{REPO}/archive/refs/tags/{{tag}}.zip"
USER_AGENT = "ShimmerLive-updater"
FINISH_FLAG = "--finish-update"
PLATFORM = "windows" if sys.platform == "win32" else "linux" if sys.platform.startswith("linux") else sys.platform
EXE_NAME = "ShimmerLive.exe" if sys.platform == "win32" else "ShimmerLive"
WAIT_FOR_EXIT_S = 90


class UpdateError(Exception):
    """Something the user should read (no traceback needed)."""


def version_tuple(text):
    """'v0.3.10' -> (0, 3, 10); anything unparsable -> None."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", (text or "").strip())
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def is_newer(tag, current=__version__):
    new, cur = version_tuple(tag), version_tuple(current)
    return new is not None and cur is not None and new > cur


# ------------------------------------------------------------------ how this copy was installed

@dataclass
class Install:
    mode: str               # "exe" | "source" | "git" | "manual"
    root: Path              # the folder that gets replaced (exe: the one with ShimmerLive.exe; else the repo)
    venv: bool = False      # source/git: running from root/.venv (so the launcher script can be used)


def detect_install():
    if getattr(sys, "frozen", False):
        return Install("exe", Path(sys.executable).resolve().parent)
    root = Path(__file__).resolve().parent.parent
    try:
        venv = Path(sys.prefix).resolve() == (root / ".venv").resolve()
    except OSError:
        venv = False
    if (root / ".git").exists():
        return Install("git", root, venv)
    if (root / "requirements.txt").is_file() and (root / "shimmer_live" / "__init__.py").is_file():
        return Install("source", root, venv)
    return Install("manual", root)


def staging_dir():
    from .config import config_dir
    return config_dir() / "update"


def cleanup_staging():
    """Remove what a finished update left behind (best effort: the helper may still be exiting)."""
    d = staging_dir()
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ the latest release

@dataclass
class Release:
    tag: str
    name: str
    notes: str
    page: str
    asset_url: str = ""     # the packaged app's zip for this platform, if the release has one
    asset_size: int = 0

    @property
    def version(self):
        return self.tag.lstrip("v")


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)


def parse_release(data):
    tag = data.get("tag_name") or ""
    rel = Release(tag, data.get("name") or tag, data.get("body") or "", data.get("html_url") or RELEASES_PAGE)
    pattern = re.compile(rf"ShimmerLive-.*-{re.escape(PLATFORM)}\.zip", re.IGNORECASE)
    for a in data.get("assets") or []:
        if pattern.fullmatch(a.get("name", "")):
            rel.asset_url, rel.asset_size = a.get("browser_download_url", ""), int(a.get("size") or 0)
            break
    return rel


def _latest_from_api():
    with _get(API_LATEST) as r:
        return parse_release(json.loads(r.read().decode("utf-8")))


def _latest_from_web():
    """Without the API (limited to 60 requests per hour per IP, shared by a whole lab behind one router):
    github.com/<repo>/releases/latest redirects to the latest tag, and release zips have fixed URLs."""
    with _get(f"{RELEASES_PAGE}/latest") as r:
        page = r.geturl()
    m = re.search(r"/releases/tag/([^/?#]+)$", page)
    if not m:
        raise UpdateError("No release found on GitHub.")
    tag = urllib.parse.unquote(m.group(1))
    rel = Release(tag, tag, "", page)
    url = f"{RELEASES_PAGE}/download/{tag}/ShimmerLive-{tag}-{PLATFORM}.zip"
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as r:
            rel.asset_url, rel.asset_size = url, int(r.headers.get("Content-Length") or 0)
    except urllib.error.HTTPError:
        pass                                             # no zip for this platform
    return rel


def latest_release():
    """The latest published release (no drafts or pre-releases). Raises UpdateError when offline etc."""
    try:
        return _latest_from_api()
    except (OSError, ValueError) as e:
        log.info("GitHub API unavailable (%s); asking the release page", e)
    try:
        return _latest_from_web()
    except OSError as e:
        raise UpdateError(f"Could not reach GitHub to check for updates ({e}).") from e


def can_install(inst, rel):
    """'' when this copy can install `rel` by itself, else why not (then the release page is offered)."""
    if inst.mode == "manual":
        return "This copy of Shimmer Live was not installed from a release zip or a source folder."
    if inst.mode == "exe" and not rel.asset_url:
        return f"Release {rel.tag} has no ready-made app for {PLATFORM} (yet: it is built a few minutes after " \
               f"the version is tagged)."
    try:
        probe = inst.root / ".shimmer-update-write-test"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
    except OSError:
        return f"Shimmer Live cannot write to its own folder ({inst.root}). Install the new version by hand, " \
               f"or move the app to a folder you can write to (e.g. Documents)."
    return ""


# ------------------------------------------------------------------ download and prepare (inside the app)

def download(url, dest, progress=None, cancelled=lambda: False):
    """Download url to dest; progress(done_bytes, total_bytes) from time to time."""
    try:
        with _get(url, timeout=30) as r, open(dest, "wb") as f:
            total, done = int(r.headers.get("Content-Length") or 0), 0
            while chunk := r.read(256 * 1024):
                if cancelled():
                    raise UpdateError("Cancelled.")
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except OSError as e:
        raise UpdateError(f"Download failed ({e}).") from e


def _unzip(archive, into):
    into.mkdir(parents=True)
    try:
        with zipfile.ZipFile(archive) as z:
            for m in z.namelist():                       # never write outside the staging folder
                target = (into / m).resolve()
                if not target.is_relative_to(into.resolve()):
                    raise UpdateError(f"Unsafe path in the downloaded archive: {m}")
            z.extractall(into)
    except (zipfile.BadZipFile, OSError) as e:
        raise UpdateError(f"The downloaded file is damaged ({e}).") from e


def find_tree(extracted, mode):
    """The folder inside the unpacked archive that replaces the installed one."""
    want = (lambda d: (d / EXE_NAME).is_file()) if mode == "exe" else \
           (lambda d: (d / "shimmer_live" / "__init__.py").is_file() and (d / "requirements.txt").is_file())
    for d in [extracted, *sorted(p for p in extracted.rglob("*") if p.is_dir())]:
        if want(d):
            return d
    raise UpdateError("The downloaded archive does not contain Shimmer Live.")


def _git(root, *args, timeout=120):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=timeout, env=env,
                           creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError(f"git {args[0]} failed ({e}).") from e
    return r.returncode, (r.stdout + r.stderr).strip()


def git_update(root, tag):
    """Fast-forward a git clone to `tag`; refuse with local changes or local commits."""
    code, out = _git(root, "fetch", "--tags", "origin")
    if code:
        raise UpdateError(f"git fetch failed:\n{out}")
    code, out = _git(root, "status", "--porcelain", "--untracked-files=no")
    if code or out:
        raise UpdateError("This git folder has local changes. Commit or stash them, then update with git.")
    code, branch = _git(root, "symbolic-ref", "-q", "--short", "HEAD")
    if code:                                             # detached HEAD (e.g. an older tag checked out)
        code, out = _git(root, "checkout", "-q", tag)
    else:
        code, out = _git(root, "merge", "--ff-only", "-q", tag)
    if code:
        raise UpdateError(f"Could not move this git folder to {tag} (it has its own commits?):\n{out}")
    log.info("git folder moved to %s", tag)


def prepare(inst, rel, progress=None, cancelled=lambda: False):
    """Download and unpack `rel` (or update the git clone). Returns the staged tree, or None for git.
    Background thread."""
    if inst.mode == "git":
        git_update(inst.root, rel.tag)
        return None
    stage = staging_dir()
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    archive = stage / "download.zip"
    download(rel.asset_url if inst.mode == "exe" else SOURCE_ZIP.format(tag=rel.tag), archive, progress, cancelled)
    _unzip(archive, stage / "new")
    archive.unlink()
    tree = find_tree(stage / "new", inst.mode)
    if inst.mode == "source":
        m = re.search(r'__version__\s*=\s*"([^"]+)"', (tree / "shimmer_live" / "__init__.py").read_text("utf-8"))
        if not m or version_tuple(m.group(1)) != version_tuple(rel.tag):
            raise UpdateError(f"The downloaded source is not version {rel.version}.")
    return tree


def helper_command(inst, tree):
    """The command that finishes the update after the app has closed (run by the NEW version's code)."""
    args = [FINISH_FLAG, "--pid", str(os.getpid()), "--mode", inst.mode, "--dest", str(inst.root),
            "--venv" if inst.venv else "--no-venv"]
    if inst.mode == "exe":
        return [str(tree / EXE_NAME), *args, "--src", str(tree)]
    code = tree if inst.mode == "source" else inst.root
    boot = ("import sys; sys.path.insert(0, sys.argv[1]); del sys.argv[1]; "
            "from shimmer_live.updater import finish_main; sys.exit(finish_main(sys.argv[1:]))")
    extra = ["--src", str(tree)] if inst.mode == "source" else []
    return [sys.executable, "-c", boot, str(code), FINISH_FLAG, *args[1:], *extra]


def start_detached(cmd, cwd=None, new_console=False):
    kw = dict(cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              close_fds=True)
    if sys.platform == "win32":
        kw["creationflags"] = (subprocess.CREATE_NEW_CONSOLE if new_console else subprocess.DETACHED_PROCESS) \
            | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, **kw)


def launch_helper(inst, tree):
    cmd = helper_command(inst, tree)
    log.info("starting the update helper: %s", cmd)
    start_detached(cmd, cwd=str(tree or inst.root))


# ------------------------------------------------------------------ the helper (after the app has closed)

def _alive(pid):
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000 | 0x1000, False, pid)     # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(h, 0) == 0x102          # WAIT_TIMEOUT: still running
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                                          # a zombie has exited too
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def wait_for_exit(pid, timeout=WAIT_FOR_EXIT_S):
    end = time.monotonic() + timeout
    while _alive(pid):
        if time.monotonic() > end:
            return False
        time.sleep(0.3)
    return True


def _retry(fn, *args, tries=20):
    """Windows: antivirus or the just-closed app may hold a file for a moment."""
    for k in range(tries):
        try:
            return fn(*args)
        except OSError:
            if k == tries - 1:
                raise
            time.sleep(0.5)


def _files(tree):
    return {p.relative_to(tree) for p in tree.rglob("*") if p.is_file() and "__pycache__" not in p.parts}


def install_tree(src, dest, mode):
    """Copy the new files over the installed ones.

    exe:    dest becomes exactly src (old DLLs and modules must not linger).
    source: every file of src is copied; inside the shimmer_live package, files the new version no longer has
            are removed (a stale module could still be loaded, e.g. a removed built-in plugin). Everything else
            in the folder (.venv, your own files) is kept."""
    new = _files(src)
    for rel in sorted(new):
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        _retry(shutil.copy2, src / rel, dest / rel)
    if mode == "exe":
        stale = _files(dest) - new
    else:
        pkg = dest / "shimmer_live"
        stale = {p.relative_to(dest) for p in pkg.rglob("*")
                 if p.is_file() and "__pycache__" not in p.parts} - new if pkg.is_dir() else set()
    for rel in stale:
        _retry((dest / rel).unlink)
    if mode == "exe":                                            # now-empty folders of the old version
        for d in sorted((p for p in dest.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()


def relaunch(mode, dest, venv):
    if mode == "exe":
        return start_detached([str(dest / EXE_NAME)], cwd=str(dest))
    if venv and sys.platform == "win32" and (dest / "run_windows.bat").is_file():
        # the launcher installs changed requirements first, in a console window as usual
        return start_detached(["cmd.exe", "/c", str(dest / "run_windows.bat")], cwd=str(dest), new_console=True)
    if venv and sys.platform != "win32" and (dest / "run_linux.sh").is_file():
        return start_detached(["bash", str(dest / "run_linux.sh")], cwd=str(dest))
    return start_detached([sys.executable, "-m", "shimmer_live"], cwd=str(dest))


def finish_main(argv):
    import argparse
    p = argparse.ArgumentParser(prog=FINISH_FLAG)
    p.add_argument(FINISH_FLAG, dest="flag", action="store_true")
    p.add_argument("--pid", type=int, required=True)
    p.add_argument("--mode", choices=["exe", "source", "git"], required=True)
    p.add_argument("--dest", type=Path, required=True)
    p.add_argument("--src", type=Path)
    p.add_argument("--venv", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--no-relaunch", action="store_true", help="tests")
    a = p.parse_args(argv)
    _log_to_file()
    log.info("finishing update: %s", vars(a))
    try:
        if not wait_for_exit(a.pid):
            log.error("the app (pid %s) did not close; update not installed", a.pid)
            return 1
        if a.src is not None:
            install_tree(a.src, a.dest, a.mode)
        log.info("update installed in %s", a.dest)
        code = 0
    except Exception:                                             # noqa: BLE001 - logged, the app restarts anyway
        log.exception("update failed")
        code = 1
    if not a.no_relaunch:
        try:
            relaunch(a.mode, a.dest, a.venv)
        except OSError:
            log.exception("could not restart the app")
            code = 1
    return code


def _log_to_file():
    try:
        from .config import config_dir
        h = logging.FileHandler(config_dir() / "update.log", encoding="utf-8")
    except OSError:
        return
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
