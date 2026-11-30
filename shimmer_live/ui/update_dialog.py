"""The version button on the start page and the dialog that installs a new release."""
import logging

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QMessageBox, QProgressBar, QPushButton,
                               QTextBrowser, QVBoxLayout)

from .. import __version__, updater
from .common import FONT_L, MUTED, fit_to_screen, run_bg, set_role, ui_call

log = logging.getLogger("shimmerlive.update")


class VersionButton(QPushButton):
    """'v0.3.3': click to check for updates. Becomes 'Update to v0.3.4…' when a newer release exists."""
    update_clicked = Signal(object)          # Release

    def __init__(self):
        super().__init__()
        self.release = None
        self._checking = False
        set_role(self, "small")
        self.clicked.connect(self._click)
        self._show()

    def _show(self):
        if self.release is not None:
            self.setText(f"Update to {self.release.tag}…")
            set_role(self, "primary")
            self.setToolTip(f"You have version {__version__}. Version {self.release.version} is available: click "
                            f"to see what is new and install it.")
        else:
            self.setText(f"v{__version__}")
            self.setToolTip(f"Shimmer Live version {__version__}. Click to check for a newer version.")

    def check(self, quiet=True):
        """Ask GitHub for the latest release in the background. quiet: say nothing when offline / up to date."""
        if self._checking:
            return
        self._checking = True
        if not quiet:
            self.setText("checking…")

        def done(rel):
            self._checking = False
            self.release = rel if updater.is_newer(rel.tag) else None
            self._show()
            log.info("latest release %s (this is %s)", rel.tag, __version__)
            if not quiet and self.release is None:
                QMessageBox.information(self.window(), "Shimmer Live is up to date",
                                        f"You have the latest version ({__version__}).")

        def failed(e):
            self._checking = False
            self._show()
            log.info("update check failed: %s", e)
            if not quiet:
                QMessageBox.warning(self.window(), "Update check failed", str(e))
        run_bg(updater.latest_release, done, failed, name="update-check")

    def _click(self):
        if self.release is not None:
            self.update_clicked.emit(self.release)
        else:
            self.check(quiet=False)


class UpdateDialog(QDialog):
    """What is new, then download → unpack → close → (helper) install → restart."""

    def __init__(self, parent, release, inst=None):
        super().__init__(parent)
        self.release, self.inst = release, inst or updater.detect_install()
        self.staged = False                  # True when the update is ready: the app must close now
        self.tree = None                     # the unpacked new version (None for a git folder)
        self._cancel = False
        self.setWindowTitle("Update Shimmer Live")
        v = QVBoxLayout(self)
        title = QLabel(f"Version {release.version} is available (you have {__version__}).")
        title.setStyleSheet(f"font-size: {FONT_L}pt; font-weight: 600;")
        v.addWidget(title)
        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(release.notes or f"See what is new on the [release page]({release.page}).")
        v.addWidget(notes, 1)
        self.why_not = updater.can_install(self.inst, release)
        how = {"exe": "The new version is downloaded and installed in this folder:",
               "source": "The new source is downloaded and copied into this folder (your .venv and own files "
                         "are kept):",
               "git": "This git folder is moved to the new tag (git fetch + fast-forward):"}.get(self.inst.mode, "")
        self.info = QLabel(self.why_not or f"{how}\n{self.inst.root}\n\nShimmer Live then closes and starts "
                                           f"again by itself.")
        self.info.setWordWrap(True)
        self.info.setStyleSheet(f"color: {MUTED};")
        v.addWidget(self.info)
        self.bar = QProgressBar()
        self.bar.setVisible(False)
        v.addWidget(self.bar)
        self.buttons = QDialogButtonBox()
        self.btn_page = self.buttons.addButton("Open release page", QDialogButtonBox.ActionRole)
        self.btn_page.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(release.page)))
        self.btn_install = self.buttons.addButton("Install and restart", QDialogButtonBox.ActionRole)
        set_role(self.btn_install, "primary")
        self.btn_install.setEnabled(not self.why_not)
        self.btn_install.clicked.connect(self._install)
        self.btn_close = self.buttons.addButton("Later", QDialogButtonBox.RejectRole)
        self.btn_close.clicked.connect(self.reject)
        v.addWidget(self.buttons)
        fit_to_screen(self, 640, 520)

    def _progress(self, done, total):
        def show():
            if total:
                self.bar.setRange(0, 1000)
                self.bar.setValue(int(1000 * done / total))
                self.bar.setFormat(f"{done / 1e6:.0f} of {total / 1e6:.0f} MB")
            else:
                self.bar.setRange(0, 0)
        ui_call(show)

    def _install(self):
        self.btn_install.setEnabled(False)
        self.btn_page.setEnabled(False)
        self.btn_close.setText("Cancel")
        self.bar.setVisible(True)
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(True)
        self.info.setText("Updating the git folder…" if self.inst.mode == "git" else "Downloading…")

        def done(tree):
            if self._cancel:
                return
            self.staged, self.tree = True, tree
            self.info.setText("Installing: Shimmer Live closes now and starts again in a few seconds.")
            self.accept()

        def failed(e):
            log.warning("update failed: %s", e)
            self.bar.setVisible(False)
            self.btn_close.setText("Close")
            self.btn_page.setEnabled(True)
            self.btn_install.setEnabled(not self._cancel)
            self.info.setText("Cancelled." if self._cancel else f"The update was not installed.\n{e}")
            updater.cleanup_staging()
        run_bg(lambda: updater.prepare(self.inst, self.release, self._progress, lambda: self._cancel),
               done, failed, name="update")

    def reject(self):
        self._cancel = True                  # a running download stops at its next chunk
        super().reject()
