"""The in-app updater: release parsing, staging, the helper that installs after the app closed, git clones."""
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from shimmer_live import __version__, updater

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _config_dir(tmp_path, monkeypatch):
    """Staging folder and update.log go to a temporary config folder (also for helper subprocesses)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


def test_versions():
    assert updater.version_tuple("v0.3.10") == (0, 3, 10)
    assert updater.version_tuple("0.4") == (0, 4)
    assert updater.version_tuple("v1.0-rc1") is None
    assert updater.is_newer("v0.3.10", "0.3.9")
    assert not updater.is_newer("v0.3.3", "0.3.3")
    assert not updater.is_newer("v0.3.2", "0.3.3")
    assert not updater.is_newer("nightly", "0.3.3")


def test_parse_release_picks_this_platforms_zip():
    other = "linux" if updater.PLATFORM == "windows" else "windows"
    data = {"tag_name": "v9.0.0", "body": "notes", "html_url": "https://x/rel",
            "assets": [{"name": f"ShimmerLive-v9.0.0-{other}.zip", "browser_download_url": "https://x/other"},
                       {"name": f"ShimmerLive-v9.0.0-{updater.PLATFORM}.zip", "browser_download_url": "https://x/me",
                        "size": 1234}]}
    rel = updater.parse_release(data)
    assert (rel.tag, rel.version, rel.asset_url, rel.asset_size) == ("v9.0.0", "9.0.0", "https://x/me", 1234)
    assert updater.parse_release({"tag_name": "v9.0.0"}).asset_url == ""


def test_detect_install_from_source():
    inst = updater.detect_install()
    assert inst.mode in ("git", "source") and inst.root == ROOT


def test_can_install(tmp_path):
    rel = updater.Release("v9.0.0", "", "", "")
    assert updater.can_install(updater.Install("source", tmp_path), rel) == ""
    assert "no ready-made app" in updater.can_install(updater.Install("exe", tmp_path), rel)
    assert updater.can_install(updater.Install("manual", tmp_path), rel)
    rel.asset_url = "https://x"
    assert updater.can_install(updater.Install("exe", tmp_path), rel) == ""
    assert "cannot write" in updater.can_install(updater.Install("exe", tmp_path / "missing"), rel)


def _write(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in root.rglob("*") if p.is_file()}


def test_install_tree_exe_mirrors(tmp_path):
    src, dest = tmp_path / "new", tmp_path / "app"
    _write(src, {updater.EXE_NAME: "new exe", "_internal/a.dll": "A2", "_internal/sub/b.pyd": "B"})
    _write(dest, {updater.EXE_NAME: "old exe", "_internal/a.dll": "A1", "_internal/old.dll": "X",
                  "_internal/gone/c.dll": "C"})
    updater.install_tree(src, dest, "exe")
    assert _tree(dest) == _tree(src)
    assert not (dest / "_internal" / "gone").exists()


def test_install_tree_source_keeps_own_files(tmp_path):
    src, dest = tmp_path / "new", tmp_path / "repo"
    _write(src, {"requirements.txt": "new", "shimmer_live/__init__.py": "v2", "shimmer_live/new_mod.py": "n"})
    _write(dest, {"requirements.txt": "old", "shimmer_live/__init__.py": "v1", "shimmer_live/removed.py": "r",
                  "shimmer_live/__pycache__/x.pyc": "c", ".venv/lib/site.py": "venv", "my_notes.txt": "mine"})
    updater.install_tree(src, dest, "source")
    assert _tree(dest) == {"requirements.txt": "new", "shimmer_live/__init__.py": "v2",
                           "shimmer_live/new_mod.py": "n", "shimmer_live/__pycache__/x.pyc": "c",
                           ".venv/lib/site.py": "venv", "my_notes.txt": "mine"}


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)


def _fake_download(archive):
    def download(url, dest, progress=None, cancelled=lambda: False):
        shutil.copy(archive, dest)
        if progress:
            progress(1, 1)
    return download


def test_prepare_source_checks_version(tmp_path, monkeypatch):
    archive = tmp_path / "src.zip"
    _zip(archive, {"shimmer_live-9.0.0/requirements.txt": "",
                   "shimmer_live-9.0.0/shimmer_live/__init__.py": '__version__ = "9.0.0"\n'})
    monkeypatch.setattr(updater, "download", _fake_download(archive))
    rel = updater.Release("v9.0.0", "", "", "")
    tree = updater.prepare(updater.Install("source", tmp_path / "repo"), rel)
    assert tree.name == "shimmer_live-9.0.0" and (tree / "requirements.txt").is_file()
    with pytest.raises(updater.UpdateError, match="not version 9.1.0"):
        updater.prepare(updater.Install("source", tmp_path / "repo"), updater.Release("v9.1.0", "", "", ""))


def test_prepare_exe_and_bad_archives(tmp_path, monkeypatch):
    archive = tmp_path / "app.zip"
    _zip(archive, {f"ShimmerLive/{updater.EXE_NAME}": "exe", "ShimmerLive/_internal/a.dll": "A"})
    monkeypatch.setattr(updater, "download", _fake_download(archive))
    rel = updater.Release("v9.0.0", "", "", "", asset_url="https://x")
    tree = updater.prepare(updater.Install("exe", tmp_path / "app"), rel)
    assert tree.name == "ShimmerLive" and (tree / updater.EXE_NAME).is_file()
    _zip(archive, {"other/readme.txt": "x"})
    with pytest.raises(updater.UpdateError, match="does not contain"):
        updater.prepare(updater.Install("exe", tmp_path / "app"), rel)
    _zip(archive, {"../evil.txt": "x"})
    with pytest.raises(updater.UpdateError):
        updater.prepare(updater.Install("exe", tmp_path / "app"), rel)
    assert not (updater.staging_dir().parent / "evil.txt").exists()
    archive.write_bytes(b"not a zip")
    with pytest.raises(updater.UpdateError, match="damaged"):
        updater.prepare(updater.Install("exe", tmp_path / "app"), rel)


def test_wait_for_exit():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    try:
        assert not updater.wait_for_exit(p.pid, timeout=0.3)
        assert updater.wait_for_exit(p.pid, timeout=20)
    finally:
        p.wait()


def test_helper_installs_source_after_app_exits(tmp_path):
    """The real helper command, run as the app would start it: waits for the app, then copies the new source."""
    repo, new = tmp_path / "repo", tmp_path / "staged" / "shimmer_live-9.0.0"
    _write(repo, {"requirements.txt": "old", "shimmer_live/__init__.py": '__version__ = "0.0.1"\n',
                  "shimmer_live/obsolete.py": "", "notes.txt": "mine"})
    shutil.copytree(ROOT / "shimmer_live", new / "shimmer_live", ignore=shutil.ignore_patterns("__pycache__"))
    (new / "requirements.txt").write_text("new", encoding="utf-8")
    app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])      # stands in for the app
    try:
        cmd = updater.helper_command(updater.Install("source", repo), new)
        cmd = [c if c != str(os.getpid()) else str(app.pid) for c in cmd] + ["--no-relaunch"]
        r = subprocess.run(cmd, cwd=new, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert app.poll() is not None                   # it did wait for the app to close
    finally:
        app.wait()
    assert (repo / "requirements.txt").read_text() == "new"
    assert (repo / "shimmer_live" / "updater.py").is_file()
    assert not (repo / "shimmer_live" / "obsolete.py").exists()
    assert (repo / "notes.txt").read_text() == "mine"


@pytest.mark.parametrize("mode,venv,expect", [
    ("exe", False, [updater.EXE_NAME]),
    ("source", True, ["run_windows.bat"] if sys.platform == "win32" else ["bash", "run_linux.sh"]),
    ("git", False, ["-m", "shimmer_live"]),
])
def test_relaunch_command(tmp_path, monkeypatch, mode, venv, expect):
    _write(tmp_path, {"run_linux.sh": "", "run_windows.bat": ""})
    seen = []
    monkeypatch.setattr(updater, "start_detached", lambda cmd, cwd=None, new_console=False: seen.append(cmd))
    updater.relaunch(mode, tmp_path, venv)
    flat = " ".join(seen[0])
    assert all(e in flat for e in expect), seen


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_update(tmp_path):
    def git(cwd, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                       capture_output=True)
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    _write(origin, {"a.txt": "1"})
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    _write(origin, {"a.txt": "2"})
    git(origin, "commit", "-qam", "two")
    git(origin, "tag", "v9.0.0")
    updater.git_update(clone, "v9.0.0")
    assert (clone / "a.txt").read_text() == "2"

    _write(origin, {"a.txt": "3"})
    git(origin, "commit", "-qam", "three")
    git(origin, "tag", "v9.1.0")
    (clone / "a.txt").write_text("local edit")
    with pytest.raises(updater.UpdateError, match="local changes"):
        updater.git_update(clone, "v9.1.0")


def test_update_ui(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from shimmer_live.ui.common import init_bridge
    from shimmer_live.ui.update_dialog import UpdateDialog, VersionButton
    _app = widgets.QApplication.instance() or widgets.QApplication([])
    init_bridge()
    b = VersionButton()
    assert b.text() == f"v{__version__}"
    b.release = updater.Release("v99.0.0", "", "## New\n- things", "https://x")
    b._show()
    assert b.text() == "Update to v99.0.0…"
    d = UpdateDialog(None, b.release, updater.Install("source", tmp_path))
    assert d.btn_install.isEnabled() and not d.staged
    d2 = UpdateDialog(None, b.release, updater.Install("exe", tmp_path))
    assert not d2.btn_install.isEnabled()              # no zip for this platform in that release
    for w in (b, d, d2):
        w.deleteLater()


def test_latest_from_web_without_api(monkeypatch):
    """When the API is rate-limited, the latest tag comes from the release page's redirect."""
    class Resp:
        def __init__(self, url, length=0):
            self.url, self.headers = url, {"Content-Length": str(length)}

        def geturl(self):
            return self.url

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=None):
        url = req.full_url
        if url == f"{updater.RELEASES_PAGE}/latest":
            return Resp(f"{updater.RELEASES_PAGE}/tag/v9.0.0")
        if url.endswith(f"-{updater.PLATFORM}.zip"):
            return Resp(url, 5_000_000)
        raise updater.urllib.error.HTTPError(url, 403, "rate limit", {}, None)
    monkeypatch.setattr(updater.urllib.request, "urlopen", urlopen)
    rel = updater.latest_release()
    assert rel.tag == "v9.0.0" and rel.asset_size == 5_000_000
    assert rel.asset_url.endswith(f"/download/v9.0.0/ShimmerLive-v9.0.0-{updater.PLATFORM}.zip")
