"""The order of the Shimmers: saved, changed by dragging, Shimmers in use to the top, checked in turn."""
import os

import pytest

from shimmer_live import priority
from shimmer_live.config import Config

A, B, C, D = (f"AA:00:00:00:00:0{i}" for i in range(1, 5))


@pytest.fixture
def cfg(tmp_path):
    return Config(tmp_path / "cfg.json")


def test_unranked_ones_follow_the_ranked_ones_by_name(cfg):
    cfg.data["priority"] = [C, A]
    assert priority.order(cfg, [A, B, C, D], {B: "Shimmer3-ZZZZ", D: "Shimmer3-0000"}) == [C, A, D, B]


def test_drag_moves_and_is_saved(cfg, tmp_path):
    shown = [A, B, C, D]                                     # nothing ranked yet: the shown order counts
    priority.move(cfg, shown, D, B)                          # D dropped above B
    assert cfg.data["priority"] == [A, D, B, C]
    priority.move(cfg, [A, D, B, C], A, C, after=True)        # A dropped below C
    assert Config(tmp_path / "cfg.json").data["priority"] == [D, B, C, A]      # survives a restart
    priority.move(cfg, [D, B, C, A], A, A)                   # onto itself: nothing changes
    assert cfg.data["priority"] == [D, B, C, A]


def test_used_ones_go_to_the_top_keeping_their_order(cfg):
    cfg.data["priority"] = [A, B, C, D]
    priority.promote(cfg, [D, B])
    assert cfg.data["priority"] == [D, B, A, C]


def test_rotation_carries_on_after_the_last_one_checked():
    assert priority.rotation([A, B, C, D], None) == [A, B, C, D]
    assert priority.rotation([A, B, C, D], B) == [C, D, A, B]
    assert priority.rotation([A, B, C, D], D) == [A, B, C, D]
    assert priority.rotation([A, B, C, D], "gone") == [A, B, C, D]


@pytest.fixture
def page(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from shimmer_live.ui.common import init_bridge
    from shimmer_live.ui.devices_page import DevicesPage
    _app = widgets.QApplication.instance() or widgets.QApplication([])
    init_bridge()
    p = DevicesPage(Config(tmp_path / "cfg.json"), None, "no Bluetooth in test")
    yield p
    p._shown = False
    p._presence_timer.stop()
    import shiboken6
    shiboken6.delete(p)              # only this page: flushing every pending deletion would also destroy pages
                                     # other test files left for later, and crash Qt


def _names(page):
    return [r.name for r in page.rows if not r.header]


def test_table_follows_the_order_and_dragging_changes_it(page):
    from shimmer_live.bt.base import BtDevice
    page.paired = [BtDevice(m, f"Shimmer3-{m[-2:]}", True) for m in (A, B, C, D)]
    page.base.state = "none"
    page.cfg.data["priority"] = [C, A]
    page._render_all()
    assert _names(page) == ["Shimmer3-03", "Shimmer3-01", "Shimmer3-02", "Shimmer3-04"]
    rows = {r.name: i for i, r in enumerate(page.rows)}
    page._row_dropped(rows["Shimmer3-04"], rows["Shimmer3-03"], False)          # 04 dragged to the top
    assert _names(page) == ["Shimmer3-04", "Shimmer3-03", "Shimmer3-01", "Shimmer3-02"]
    header = next(i for i, r in enumerate(page.rows) if r.header)
    rows = {r.name: i for i, r in enumerate(page.rows)}
    page._row_dropped(rows["Shimmer3-02"], header, True)                        # onto the group title: first
    assert _names(page)[0] == "Shimmer3-02"
    page._used([B, A])                                                          # live data with 02 and 01
    assert _names(page)[:2] == ["Shimmer3-02", "Shimmer3-01"]


def test_a_real_drop_on_the_table_is_reported_not_applied_by_qt(page):
    from PySide6.QtCore import QMimeData, QPointF, Qt
    from PySide6.QtGui import QDropEvent
    t = page.table
    t.setRowCount(4)
    t.setColumnCount(2)
    t.resize(400, 300)
    t.setCurrentCell(3, 1)
    seen = []
    t.row_dropped.connect(lambda *a: seen.append(a))
    centre = t.visualRect(t.model().index(0, 1)).center()                       # onto row 0
    ev = QDropEvent(QPointF(centre), Qt.CopyAction, QMimeData(), Qt.LeftButton, Qt.NoModifier)
    t.dropEvent(ev)
    assert seen and seen[0][:2] == (3, 0) and t.rowCount() == 4


def test_the_shimmer_being_checked_has_a_yellow_row(page):
    from shimmer_live.bt.base import BtDevice
    from shimmer_live.ui.devices_page import CHECKING_BG
    page.paired = [BtDevice(m, f"Shimmer3-{m[-2:]}", True) for m in (A, B)]
    page.base.state = "none"
    page._render_all()
    row = {r.name: i for i, r in enumerate(page.rows)}
    colour = lambda name: page.table.item(row[name], 1).background().color().name()   # noqa: E731
    page._knock_queue = [B, A]
    page._set_activity("knock")
    assert colour("Shimmer3-02") == CHECKING_BG and colour("Shimmer3-01") != CHECKING_BG
    page._knock_queue = [A]                                  # B checked, now A
    page._render_table()
    assert colour("Shimmer3-01") == CHECKING_BG and colour("Shimmer3-02") != CHECKING_BG
    page._set_activity("")                                   # round over (also when cut short by its budget)
    assert CHECKING_BG not in (colour("Shimmer3-01"), colour("Shimmer3-02"))
