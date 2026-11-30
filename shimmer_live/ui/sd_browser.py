"""SD card browser: see what is on a Shimmer's SD card and download it (raw files, or as a recording)."""
import datetime as dt
import logging
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
                               QLabel, QMessageBox, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout)

from .. import sdcard
from ..recorder import VALUES_CAL, VALUES_RAW
from .common import MUTED, WARNING, fit_to_screen, run_bg, set_role, style_table, ui_call
from .dialogs import SaveRecordingDialog

log = logging.getLogger("shimmerlive.ui.sdcard")

COLUMNS = ("Session", "Device", "Started", "Duration", "Size", "Sensors", "Rate", "Notes")


def _size(n):
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB" if n >= 1e5 else f"{n / 1e3:.0f} kB"


def _duration(s):
    s = int(round(s))
    return f"{s // 3600}h {s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s"


class SdBrowserDialog(QDialog):
    """Pick where the card is, list its recordings, save the selected ones."""

    def __init__(self, parent, cfg, watcher=None):
        super().__init__(parent)
        self.cfg, self.watcher = cfg, watcher
        self.source = None                  # the open sdcard.Source
        self.root = None
        self.runs = []
        self.busy = False
        self._cancel = False
        self._paused_watcher = False
        self.setWindowTitle("SD cards")
        fit_to_screen(self, 1100, 640)
        v = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Card:"))
        self.sources = QComboBox()
        self.sources.setMinimumWidth(360)
        top.addWidget(self.sources, 1)
        self.btn_open = QPushButton("Open")
        self.btn_open.setToolTip("Show what is on this card")
        self.btn_open.clicked.connect(self._open_selected)
        top.addWidget(self.btn_open)
        self.btn_folder = QPushButton("Open a folder…")
        self.btn_folder.setToolTip("A micro-SD in a normal card reader, or files copied earlier")
        self.btn_folder.clicked.connect(self._pick_folder)
        top.addWidget(self.btn_folder)
        v.addLayout(top)

        self.status = QLabel("Choose where the SD card is. Nothing on the card is ever changed or deleted.")
        self.status.setWordWrap(True)
        self.status.setStyleSheet(f"color: {MUTED};")
        v.addWidget(self.status)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        style_table(self.table)
        v.addWidget(self.table, 1)

        self.bar = QProgressBar()
        self.bar.setVisible(False)
        v.addWidget(self.bar)

        acts = QHBoxLayout()
        acts.addWidget(QLabel("Values to save:"))
        self.values = QComboBox()
        self.values.addItem("Raw device values", VALUES_RAW)
        self.values.addItem("Calibrated (mV, µS)", VALUES_CAL)
        self.values.setCurrentIndex(1 if cfg.data.get("record_values") == VALUES_CAL else 0)
        acts.addWidget(self.values)
        acts.addStretch(1)
        self.btn_raw = QPushButton("Copy raw files…")
        self.btn_raw.setToolTip("Copy the Shimmer's own files (000, 001, …) of the selected recordings to a folder")
        self.btn_raw.clicked.connect(self._copy_raw)
        self.btn_rec = set_role(QPushButton("Save as recording…"), "primary")
        self.btn_rec.setToolTip("Convert the selected recordings into one recording ZIP (CSV per Shimmer, "
                                "quality checks, the raw files included), like a live recording")
        self.btn_rec.clicked.connect(self._save_recording)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._request_cancel)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.reject)
        for b in (self.btn_raw, self.btn_rec, self.btn_cancel, self.btn_close):
            acts.addWidget(b)
        v.addLayout(acts)
        self._fill_sources()
        self._update_buttons()

    # ---------------- sources ----------------
    def _fill_sources(self):
        self.sources.clear()
        w = self.watcher
        if w is not None:
            for unit, slot in w.docked():
                if not unit.device.control_port:
                    continue                                 # a single dock: its card reader, below
                where = w.where(unit, slot.slot)
                self.sources.addItem(f"{slot.name or 'Shimmer'} · {where}",
                                     lambda u=unit, s=slot, wh=where: sdcard.BaseSlotSource(
                                         u.link, s.slot, f"{s.name or 'Shimmer'} · {wh}"))
        self.sources.addItem(sdcard.ReaderSource.label, sdcard.ReaderSource)
        self.sources.setCurrentIndex(0)

    def _open_selected(self):
        make = self.sources.currentData()
        if make is not None:
            self._open(make())

    def _pick_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Folder with the SD card's files (or the card itself)")
        if path:
            self._open(sdcard.FolderSource(path))

    def _open(self, source):
        if self.busy:
            return
        if isinstance(source, sdcard.BaseSlotSource) and self.watcher is not None:
            if self.watcher.busy:
                QMessageBox.information(self, "SD cards", "The base is busy (reading slots, setting up or "
                                        "updating firmware). Try again in a moment.")
                return
        old, self.source, self.root = self.source, None, None
        self.runs = []
        self._render()
        self._set_busy(True, f"Opening {source.label}…" + ("  (the card takes a few seconds to appear)"
                                                          if not isinstance(source, sdcard.FolderSource) else ""))
        self.bar.setRange(0, 0)
        if isinstance(source, sdcard.BaseSlotSource):
            self._pause_watcher(True)

        def work():
            if old is not None:
                old.close()
            root = source.open()
            try:
                return root, sdcard.scan(root)
            except Exception:
                source.close()
                raise

        def done(res):
            self.source, (self.root, self.runs) = source, res
            self._set_busy(False)
            n = len(self.runs)
            where = source.label if isinstance(source, sdcard.FolderSource) else f"{source.label} — {self.root}"
            self.status.setText(f"{where}: " + (
                f"{n} recording(s), {_size(sum(r.bytes for r in self.runs))}. Select one or more to save them."
                if n else "no Shimmer recordings found (looked for numbered files such as data/…/000)."))
            self._render()

        def failed(e):
            self._set_busy(False)
            if isinstance(source, sdcard.BaseSlotSource):
                self._pause_watcher(False)
            self.status.setText(f"Could not open {source.label}: {e}")
        run_bg(work, done, failed, name="sd-open")

    def _pause_watcher(self, pause):
        """While the base shows a card, its slots must not be polled (that would switch the routing)."""
        if self.watcher is None or pause == self._paused_watcher:
            return
        self._paused_watcher = pause
        self.watcher.updating = pause
        if not pause:
            self.watcher.rescan()

    # ---------------- table ----------------
    def _render(self):
        t = self.table
        t.setRowCount(len(self.runs))
        for i, r in enumerate(self.runs):
            started = (dt.datetime.fromtimestamp(r.start_unix).strftime("%Y-%m-%d %H:%M:%S")
                       if r.start_unix else "—")
            cells = (r.session_name or r.session or "—", r.device, started,
                     ("~" + _duration(r.duration_s)) if r.rate_hz else "—", _size(r.bytes),
                     ", ".join(r.sensors) or "—", f"{r.rate_hz:g} Hz" if r.rate_hz else "—", "; ".join(r.notes))
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if c == 0 and r.session:
                    item.setToolTip(str(r.path))
                if c == len(cells) - 1 and r.notes:
                    item.setForeground(Qt.darkYellow if not r.error else Qt.red)
                    item.setToolTip("\n".join(r.notes))
                t.setItem(i, c, item)
        t.resizeColumnsToContents()
        self._update_buttons()

    def selected(self) -> list:
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [self.runs[r] for r in rows if r < len(self.runs)]

    def _update_buttons(self):
        sel = self.selected()
        for b in (self.btn_raw, self.btn_rec):
            b.setEnabled(bool(sel) and not self.busy)
        self.btn_rec.setEnabled(bool(sel) and not self.busy and all(not r.error for r in sel))
        for b in (self.btn_open, self.btn_folder, self.sources):
            b.setEnabled(not self.busy)

    def _set_busy(self, busy, text=""):
        self.busy, self._cancel = busy, False
        self.bar.setVisible(busy)
        self.btn_cancel.setVisible(busy)
        self.btn_close.setEnabled(not busy)
        if text:
            self.status.setText(text)
        self._update_buttons()

    def _request_cancel(self):
        self._cancel = True
        self.status.setText("Cancelling…")

    # ---------------- downloads ----------------
    def _copy_raw(self):
        runs = self.selected()
        dest = QFileDialog.getExistingDirectory(self, "Copy the raw files to…", str(self.cfg.recordings_dir))
        if not runs or not dest:
            return
        total = sum(r.bytes for r in runs)
        self._set_busy(True, f"Copying {sum(len(r.files) for r in runs)} file(s), {_size(total)}…")
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)

        def progress(done, tot):
            ui_call(lambda: self.bar.setValue(int(1000 * done / tot) if tot else 1000))

        def done(files):
            self._set_busy(False, f"Copied {len(files)} file(s) to {dest}.")
            if QMessageBox.question(self, "SD cards", f"Copied {len(files)} file(s) ({_size(total)}) to\n{dest}"
                                    "\n\nOpen that folder?") == QMessageBox.Yes:
                QDesktopServices.openUrl(QUrl.fromLocalFile(dest))

        def failed(e):
            self._set_busy(False, "Copy cancelled." if isinstance(e, sdcard.Cancelled) else f"Copy failed: {e}")
        run_bg(lambda: sdcard.copy_raw(runs, Path(dest), progress, lambda: self._cancel), done, failed,
               name="sd-copy")

    def _save_recording(self):
        runs = self.selected()
        if not runs:
            return
        values = self.values.currentData()
        folder = Path(self.cfg.recordings_dir)
        self._set_busy(True, "Preparing the recording…")
        self.bar.setRange(0, 0)

        def progress(text):
            ui_call(lambda: self.status.setText(text))

        def done(rec):
            self._set_busy(False, "Recording ready: check it and save it.")
            dlg = SaveRecordingDialog(self, rec)
            dlg.exec()
            if dlg.saved_path is not None:
                self.status.setText(f"Saved: {dlg.saved_path}")

        def failed(e):
            self._set_busy(False, "Cancelled." if isinstance(e, sdcard.Cancelled) else
                           f"Could not make a recording: {e}")
        run_bg(lambda: sdcard.to_recording(runs, folder, values, progress, lambda: self._cancel), done, failed,
               name="sd-recording")

    # ---------------- closing ----------------
    def reject(self):
        if self.busy:
            self._request_cancel()
            return
        src, self.source = self.source, None
        watcher = self.watcher if self._paused_watcher else None
        self._paused_watcher = False
        if src is not None:
            # unmount / give the base its routing back; then the watcher resumes. The callback must not
            # touch this dialog: it may already be deleted when the worker finishes.
            def resume(*_):
                if watcher is not None:
                    watcher.updating = False
                    watcher.rescan()
            run_bg(src.close, resume, resume, name="sd-close")
        elif watcher is not None:
            watcher.updating = False
            watcher.rescan()
        super().reject()
