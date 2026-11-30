"""SD card browser: finding recordings on a card, copying them, turning them into a recording (card read-only)."""
import os
import shutil
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from shimmer_live import export, sdcard, sdlog

DATA = Path(__file__).parent / "data" / "sd_ecg_8395_000.bin"     # 30 s logged by a real Shimmer3


def _card(root):
    """A card as the firmware writes it, with the usual mess around it."""
    a = root / "data" / "P_12_1793714116" / "ecg_8395-000"
    a.mkdir(parents=True)
    shutil.copy(DATA, a / "000")
    shutil.copy(DATA, a / "001")
    (a / "002").write_bytes(b"")                                   # docked before it was stopped
    b = root / "data" / "P_12_1793714116" / "ecg_8395-001"
    b.mkdir()
    shutil.copy(DATA, b / "000")
    bad = root / "data" / "other_1793000000" / "broken-000"
    bad.mkdir(parents=True)
    (bad / "000").write_bytes(b"\x01" * 50)                        # shorter than a header
    (root / "data" / "notes.txt").write_text("not a log")
    (root / "sdlog.cfg").write_text("cfg")
    (root / "System Volume Information").mkdir()
    (root / "System Volume Information" / "000").write_bytes(b"x" * 999)
    (root / ".Trash-1000" / "x").mkdir(parents=True)
    (root / ".Trash-1000" / "x" / "000").write_bytes(b"x")
    return root


def _snapshot(root):
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def test_scan_finds_runs_and_reads_only_headers(tmp_path):
    card = _card(tmp_path / "card")
    runs = {r.device: r for r in sdcard.scan(card)}
    assert set(runs) == {"ecg_8395-000", "ecg_8395-001", "broken-000"}
    a = runs["ecg_8395-000"]
    assert (a.session, a.session_name, a.config_time) == ("P_12_1793714116", "P_12", 1793714116)
    assert [f.name for f in a.files] == ["000", "001", "002"] and a.empty == 1
    assert a.rate_hz == 256.0 and a.has_rtc and a.samples == 2 * 7442
    assert "EXG1_24BIT" in a.sensors and abs(a.duration_s - 2 * 7442 / 256) < 1e-6
    real = sdlog.read_files([DATA])
    assert abs(a.start_unix - real.rtc_unix[0]) < 1e-6              # header start = first sample time
    assert any("empty" in n for n in a.notes)
    assert runs["broken-000"].error and runs["broken-000"].notes


def test_scan_any_folder_layout(tmp_path):
    run = tmp_path / "copied" / "ecg_8395-000"                      # files copied without data/<session>
    run.mkdir(parents=True)
    shutil.copy(DATA, run / "000")
    (run / "readme.md").write_text("x")
    runs = sdcard.scan(tmp_path / "copied")
    assert len(runs) == 1 and runs[0].session == "" and runs[0].key == "ecg_8395-000"
    assert sdcard.scan(run)[0].device == "ecg_8395-000"              # the run folder itself
    assert sdcard.scan(tmp_path / "empty_dir_missing") == []


def test_copy_raw_keeps_layout_skips_same_and_cancels_cleanly(tmp_path):
    card = _card(tmp_path / "card")
    before = _snapshot(card)
    runs = [r for r in sdcard.scan(card) if r.session_name == "P_12"]
    seen = []
    out = sdcard.copy_raw(runs, tmp_path / "out", lambda d, t: seen.append((d, t)))
    assert {p.relative_to(tmp_path / "out").as_posix() for p in out} == {
        "P_12_1793714116/ecg_8395-000/000", "P_12_1793714116/ecg_8395-000/001",
        "P_12_1793714116/ecg_8395-000/002", "P_12_1793714116/ecg_8395-001/000"}
    assert seen[-1][0] == seen[-1][1] == sum(r.bytes for r in runs)
    assert (tmp_path / "out" / "P_12_1793714116" / "ecg_8395-000" / "000").read_bytes() == DATA.read_bytes()
    sdcard.copy_raw(runs, tmp_path / "out")                          # again: nothing new, no error
    with pytest.raises(sdcard.Cancelled):
        sdcard.copy_raw(runs, tmp_path / "out2", cancelled=lambda: True)
    assert not any(p.is_file() for p in (tmp_path / "out2").rglob("*"))   # no half files
    assert _snapshot(card) == before                                 # the card was only read


def test_selected_runs_become_a_normal_recording(tmp_path):
    card = _card(tmp_path / "card")
    before = _snapshot(card)
    runs = [r for r in sdcard.scan(card) if r.session_name == "P_12"]
    texts = []
    folder = sdcard.to_recording(runs, tmp_path / "recs", "raw", texts.append)
    assert texts and folder.exists()
    a = export.analyze(folder)
    assert sorted(d.meta["name"] for d in a.devices) == ["ecg_8395-000", "ecg_8395-001"]
    samples = {d.meta["name"]: d.stats["samples"] for d in a.devices}
    assert samples == {"ecg_8395-000": 2 * 7442, "ecg_8395-001": 7442}
    z = export.write_zip(a, "from_card", "", tmp_path)
    names = zipfile.ZipFile(z).namelist()
    assert "ecg_8395-000.csv" in names and any(n.startswith("sd_raw/ecg_8395-001/") for n in names)
    assert _snapshot(card) == before


def test_recording_refuses_when_nothing_is_readable(tmp_path):
    card = _card(tmp_path / "card")
    broken = [r for r in sdcard.scan(card) if r.device == "broken-000"]
    with pytest.raises(ValueError, match="nothing could be read"):
        sdcard.to_recording(broken, tmp_path / "recs", "raw")
    with pytest.raises(ValueError):
        sdcard.to_recording([], tmp_path / "recs", "raw")


def test_same_device_name_in_two_sessions_gets_unique_names(tmp_path):
    for sess in ("A_1793714116", "B_1793714117"):
        d = tmp_path / "data" / sess / "ecg_8395-000"
        d.mkdir(parents=True)
        shutil.copy(DATA, d / "000")
    names = sdcard._unique_names(sdcard.scan(tmp_path))
    assert len(set(names.values())) == 2


def test_folder_source_and_reader_source_timeout(tmp_path, monkeypatch):
    assert sdcard.FolderSource(tmp_path).open() == tmp_path
    with pytest.raises(FileNotFoundError):
        sdcard.FolderSource(tmp_path / "nope").open()
    monkeypatch.setattr(sdlog, "linux_mount_card", lambda: None)
    monkeypatch.setattr(sdlog, "windows_card_drives", lambda: [])
    monkeypatch.setattr(sdcard.time, "sleep", lambda s: None)
    with pytest.raises(TimeoutError, match="Open a folder"):
        sdcard.ReaderSource(timeout_s=0, platform="linux").open()
    with pytest.raises(TimeoutError):
        sdcard.ReaderSource(timeout_s=0, platform="win32").open()


def test_reader_source_mounts_and_unmounts_on_linux(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(sdlog, "linux_mount_card", lambda: (tmp_path, "/dev/sda1"))
    monkeypatch.setattr(sdlog, "linux_unmount", calls.append)
    src = sdcard.ReaderSource(platform="linux")
    assert src.open() == tmp_path
    src.close()
    assert calls == ["/dev/sda1"]


def test_reader_source_uses_the_card_drive_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(sdlog, "windows_card_drives", lambda: [tmp_path])
    assert sdcard.ReaderSource(platform="win32").open() == tmp_path


def test_base_slot_source_routes_the_card_and_gives_it_back(tmp_path, monkeypatch):
    class Link:
        lock = threading.RLock()
        cmds = []

        def select_sd(self, slot):
            self.cmds.append(("sd", slot))

        def disconnect(self):
            self.cmds.append(("off",))
    link = Link()
    monkeypatch.setattr(sdlog.DockedCard, "_find", lambda self, before: tmp_path)
    monkeypatch.setattr(sdlog, "_windows_removable_drives", lambda: set())
    monkeypatch.setattr(sdlog.time, "sleep", lambda s: None)
    src = sdcard.BaseSlotSource(link, 3, "Shimmer3-8395 · base slot 3")
    assert src.open() == tmp_path
    src.close()
    assert link.cmds == [("sd", 3), ("off",)]


@pytest.mark.skipif(sys.platform == "win32", reason="Linux udisks path")
def test_linux_rescan_only_touches_shimmer_readers_without_a_card(tmp_path, monkeypatch):
    sysblock = tmp_path / "sys" / "block"
    for name, model, size in (("sda", "SHIMM HS-SD/MMC", "0"), ("sdb", "SHIMM HS-SD/MMC", "31116288"),
                              ("sdc", "USB DISK", "0")):
        (sysblock / name / "device").mkdir(parents=True)
        (sysblock / name / "device" / "model").write_text(model)
        (sysblock / name / "device" / "vendor").write_text("Shimmer" if "SHIMM" in model else "Generic")
        (sysblock / name / "size").write_text(size)
    real_path = sdlog.Path
    monkeypatch.setattr(sdlog, "Path", lambda p, *a: real_path(str(sysblock)) if p == "/sys/block" else real_path(p, *a))
    calls = []

    class R:
        returncode, stderr = 0, ""
    monkeypatch.setattr(sdlog.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or R())
    sdlog._last_rescan.clear()
    sdlog.linux_rescan_readers()
    assert len(calls) == 1 and calls[0][0] == "gdbus" and calls[0][calls[0].index("--object-path") + 1] \
        == "/org/freedesktop/UDisks2/block_devices/sda"
    sdlog.linux_rescan_readers()                                     # not again within a few seconds
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive letters")
def test_windows_card_drives_runs_on_windows():
    drives = sdlog.windows_card_drives()                             # real Win32 calls, no popup, no error
    assert isinstance(drives, list)


def test_browser_dialog_lists_a_folder(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from shimmer_live.config import Config
    from shimmer_live.ui.common import init_bridge
    from shimmer_live.ui.sd_browser import SdBrowserDialog
    app = widgets.QApplication.instance() or widgets.QApplication([])
    init_bridge()
    card = _card(tmp_path / "card")
    d = SdBrowserDialog(None, Config(tmp_path / "c.json"))
    assert d.sources.count() == 1                                    # no base: only the dock's reader
    d._open(sdcard.FolderSource(card))
    for _ in range(200):
        app.processEvents()
        if not d.busy:
            break
        import time
        time.sleep(0.02)
    assert d.table.rowCount() == 3 and "3 recording(s)" in d.status.text()
    assert not d.btn_rec.isEnabled()                                 # nothing selected yet
    d.table.selectRow(0)
    assert d.btn_raw.isEnabled()
    d.reject()
    # Delete only this dialog, now, on this (the GUI) thread. Flushing every pending deferred delete
    # (sendPostedEvents(None, DeferredDelete)) would also destroy pages other test files left with
    # deleteLater() (test_imports), which crashes Qt.
    import shiboken6
    shiboken6.delete(d)
    app.processEvents()
