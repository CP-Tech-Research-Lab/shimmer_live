"""Look at what is on a Shimmer's SD card and download it, whoever recorded it (this app, Consensys, the button).

Where the card can come from (a Source):
  BaseSlotSource   a Shimmer in a Base6U/15U slot: the base shows its card to this PC (sdlog.DockedCard).
  ReaderSource     the card reader of a single Shimmer Dock (or any Shimmer reader): the card shows up when the
                   docked Shimmer hands it over. Linux: udisks rescans the reader and mounts it, no root needed.
                   Windows: a removable drive with a data folder or sdlog.cfg at the top.
  FolderSource     any folder, e.g. the micro-SD taken out and put in a normal card reader.

On a card, the Shimmer firmware writes <card>/data/<session>_<config time>/<device name>-NNN/000, 001, ...
(one -NNN folder per start of logging). Each such folder is a Run. Everything here only READS the card.
"""
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import clocks, sdlog

log = logging.getLogger("shimmerlive.sdcard")

HEADER_BYTES = 0x100                  # pyshimmer reader_const.DATA_LOG_OFFSET
SKIP_DIRS = {"system volume information", "$recycle.bin", "lost+found"}
MAX_DEPTH = 6
CHUNK = 1024 * 1024


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ what is on the card
@dataclass
class Run:
    """One start-to-stop of logging on one Shimmer: a folder of numbered files."""
    path: Path
    session: str                      # parent folder, e.g. "P_12_1793714116" ("" if at the top)
    device: str                       # folder, e.g. "ecg_8395-000"
    files: list                       # [Path] in recording order
    bytes: int = 0
    empty: int = 0                    # 0-byte files: docked (or battery died) before logging was stopped
    rate_hz: float = 0.0
    sensors: list = field(default_factory=list)
    has_rtc: bool = False
    start_unix: float | None = None   # from the Shimmer's clock (only if it was set)
    samples: int = 0                  # estimated from the file sizes
    error: str = ""

    @property
    def duration_s(self) -> float:
        return self.samples / self.rate_hz if self.rate_hz else 0.0

    @property
    def key(self) -> str:
        return f"{self.session}/{self.device}" if self.session else self.device

    @property
    def session_name(self) -> str:
        """'P_12_1793714116' -> 'P_12' (the folder ends with the config time)."""
        m = re.fullmatch(r"(.*)_(\d{9,11})", self.session)
        return m.group(1) if m else self.session

    @property
    def config_time(self) -> int:
        m = re.fullmatch(r".*_(\d{9,11})", self.session)
        return int(m.group(1)) if m else 0

    @property
    def notes(self) -> list:
        out = []
        if self.error:
            out.append(self.error)
        if self.empty:
            out.append(f"{self.empty} empty file(s): docked before it was stopped?")
        if not self.error and not self.has_rtc:
            out.append("clock not set: times are relative")
        return out


def _numbered_files(d: Path) -> list:
    try:
        files = [f for f in d.iterdir() if f.name.isdigit() and f.is_file()]
    except OSError:
        return []
    return sorted(files, key=lambda f: int(f.name))


def _read_header(run: Run):
    from pyshimmer.reader.binary_reader import ShimmerBinaryReader
    first = next((f for f in run.files if f.stat().st_size > HEADER_BYTES), None)
    if first is None:
        run.error = "no data (all files empty)"
        return
    try:
        with open(first, "rb") as fh:
            br = ShimmerBinaryReader(fh)
            run.rate_hz = clocks.TICKS_PER_S / br.sample_rate if br.sample_rate else 0.0
            run.sensors = [s.name for s in br.enabled_sensors]
            run.has_rtc = br.has_global_clock
            if run.has_rtc:
                run.start_unix = (br.start_timestamp + br.global_clock_diff) / clocks.TICKS_PER_S
            block, per_block = br.block_size, br.samples_per_block
    except Exception as e:                            # noqa: BLE001 - shown in the table, others still listed
        run.error = f"not a Shimmer log ({type(e).__name__}: {e})"
        return
    if block:
        data = sum(max(0, f.stat().st_size - HEADER_BYTES) for f in run.files)
        run.samples = int(data / block * per_block)


def scan(root, max_depth=MAX_DEPTH) -> list:
    """Every Run below root (a card, or any folder). Reads only the first file's header of each run."""
    root = Path(root)
    runs = []
    for dirpath, dirnames, _files in os.walk(root):
        d = Path(dirpath)
        depth = len(d.relative_to(root).parts)
        dirnames[:] = sorted(n for n in dirnames if not n.startswith(".") and n.lower() not in SKIP_DIRS
                             and depth < max_depth)
        files = _numbered_files(d)
        if not files:
            continue
        session = d.parent.name if d != root and d.parent != root and d.parent.name.lower() != "data" else ""
        run = Run(d, session, d.name, files)
        for f in files:
            size = f.stat().st_size
            run.bytes += size
            run.empty += size == 0
        _read_header(run)
        runs.append(run)
    runs.sort(key=lambda r: (r.start_unix is None, -(r.start_unix or 0), r.key))
    return runs


# ------------------------------------------------------------------ downloading
def _copy(src: Path, dest: Path, progress, cancelled, done):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as fi, open(dest, "wb") as fo:
        while chunk := fi.read(CHUNK):
            if cancelled():
                raise Cancelled()
            fo.write(chunk)
            done[0] += len(chunk)
            progress(done[0])
    shutil.copystat(src, dest)


def copy_raw(runs, dest, progress=lambda done, total: None, cancelled=lambda: False) -> list:
    """Copy the runs' files to dest/<session>/<device>/<file>. Existing identical files are skipped."""
    dest = Path(dest)
    total = sum(r.bytes for r in runs)
    done, out = [0], []
    for r in runs:
        for f in r.files:
            target = dest / r.session / r.device / f.name if r.session else dest / r.device / f.name
            size = f.stat().st_size
            if target.exists() and target.stat().st_size == size:
                done[0] += size
                progress(done[0], total)
            else:
                try:
                    _copy(f, target, lambda n: progress(n, total), cancelled, done)
                except Cancelled:
                    target.unlink(missing_ok=True)          # never leave half a file
                    raise
            out.append(target)
    return out


def _unique_names(runs):
    names, seen = {}, {}
    for r in runs:
        n = r.device
        if n in seen.values():
            n = f"{r.session_name or r.session}_{r.device}"
        k = 2
        base = n
        while n in seen.values():
            n, k = f"{base}_{k}", k + 1
        seen[r.key] = n
        names[r.key] = n
    return names


TIMING = ("Opened with the SD card browser: sample times are each Shimmer's own clock as it was set before "
          "logging (by this app, Consensys or the dock), with no PC offset measured; Shimmers whose clock was "
          "not set have times counted from their power-on.")


def to_recording(runs, out_folder, values, progress=lambda text: None, cancelled=lambda: False) -> Path:
    """Read the runs (copied to a temporary folder first: the card is only read) and write a recorder-style
    working folder that the usual Save dialog turns into the recording ZIP (one 'device' per run)."""
    if not runs:
        raise ValueError("no recording selected")
    names = _unique_names(runs)
    tmp = Path(tempfile.mkdtemp(prefix="shimmer_sdcard_"))
    loaded, problems = {}, []
    try:
        total = sum(r.bytes for r in runs)
        for i, r in enumerate(runs, start=1):
            progress(f"copying {names[r.key]} ({i}/{len(runs)})…")
            copied = copy_raw([r], tmp / str(i), lambda d, t: None, cancelled)
            progress(f"reading {names[r.key]} ({i}/{len(runs)})…")
            try:
                data = sdlog.read_files(copied)
            except ValueError as e:
                problems.append(f"{r.key}: {e}")
                continue
            loaded[f"sd:{r.key}"] = (names[r.key], data, copied)
        if cancelled():
            raise Cancelled()
        if not loaded:
            raise ValueError("nothing could be read:\n" + "\n".join(problems))
        progress("building the recording…")
        first = runs[0]
        session = {
            "name": first.session_name or first.device, "config_time": first.config_time,
            "start_unix_ns": clocks.unix_ns(), "start_shared_ticks": clocks.shared_clock_ticks(),
            "clocks": clocks.clock_report(), "values": values, "keypoint_definitions": [], "keypoints": [],
            "timing": TIMING,
            "devices": {k: {"name": name, "label": "", "firmware": "",
                            "problems": list(d.problems) + [p for p in problems]}
                        for k, (name, d, _files) in loaded.items()},
        }
        log.info("SD card: %d run(s) -> recording (%d MB)", len(loaded), total // 1_000_000)
        return sdlog.build_recording(session, loaded, out_folder, values)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ where the card is
class Source:
    label = ""

    def open(self) -> Path:            # background thread
        raise NotImplementedError

    def close(self):                   # background thread
        pass


class FolderSource(Source):
    def __init__(self, path):
        self.path = Path(path)
        self.label = f"Folder: {self.path}"

    def open(self):
        if not self.path.is_dir():
            raise FileNotFoundError(f"{self.path} is not a folder")
        return self.path


class BaseSlotSource(Source):
    """A Shimmer in a base slot: the base routes its card to this PC (SDC,NN$)."""

    def __init__(self, link, slot, label):
        self.link, self.slot, self.label = link, slot, label
        self._card = None

    def open(self):
        with self.link.lock:
            self._card = sdlog.DockedCard(self.link, self.slot)
            return self._card.__enter__()

    def close(self):
        if self._card is not None:
            with self.link.lock:
                self._card.__exit__(None, None, None)
            self._card = None


class ReaderSource(Source):
    """The card reader of a single Shimmer Dock: the card appears when the docked Shimmer hands it over."""
    label = "Shimmer Dock (its card reader)"

    def __init__(self, timeout_s=sdlog.SD_APPEAR_TIMEOUT_S, platform=None):
        self.timeout_s = timeout_s
        self.platform = platform or sys.platform
        self._unmount = None

    def _find(self):
        if self.platform == "win32":
            drives = sdlog.windows_card_drives()
            return drives[0] if drives else None
        found = sdlog.linux_mount_card()
        if found is None:
            return None
        mp, mounted_here = found
        self._unmount = mounted_here
        return mp

    def open(self):
        end = time.monotonic() + self.timeout_s
        while True:
            root = self._find()
            if root is not None:
                return root
            if time.monotonic() > end:
                raise TimeoutError("No Shimmer SD card showed up. The docked Shimmer only hands its card to "
                                   "the computer when it is switched on, seated well and not recording; "
                                   "or take the micro-SD out and use 'Open a folder…'.")
            time.sleep(1.0)

    def close(self):
        if self._unmount:
            sdlog.linux_unmount(self._unmount)
            self._unmount = None
