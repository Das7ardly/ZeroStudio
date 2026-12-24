"""Subtitle sync check: compares every added subtitle with its episode and shows how far it is off."""
import os

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QProgressBar,
                               QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from .. import sync
from .theme import C
from .widgets import CheckCell

COL_USE, COL_SUB, COL_RESULT, COL_SHIFT, COL_MATCH, COL_REF = range(6)
COLOR = {sync.IN_SYNC: "ok", sync.SHIFTED: "accent_hi", sync.AUDIO: "warn", sync.NO_MATCH: "bad", sync.FAILED: "bad"}
TIP = {sync.IN_SYNC: "The timing already fits.",
       sync.SHIFTED: "The corrected timing fits the subtitles inside the episode.",
       sync.AUDIO: "There is no text subtitle in the episode, so the audio was used. That is less certain: watch a "
                   "minute of one episode before you use it for a season.",
       sync.NO_MATCH: "No shift makes this file fit. It is probably for another episode or another cut.",
       sync.FAILED: "This file could not be checked."}


class _Worker(QThread):
    step = Signal(int, str)
    result = Signal(object)

    def __init__(self, engine, items, fallback, parent=None):
        super().__init__(parent)
        self.engine, self.items, self.fallback = engine, items, fallback
        self.cancel = False

    def run(self):
        try:
            sync.prune()
        except OSError:
            pass
        for i, (mf, subs) in enumerate(self.items):
            name = os.path.basename(mf.path)
            self.step.emit(i, name)
            try:
                res = sync.check(self.engine, mf, subs, self.fallback, lambda: self.cancel,
                                 lambda what, i=i, name=name: self.step.emit(i, f"{name}: {what}"))
            except sync.Cancelled:
                return
            except Exception as e:  # noqa: BLE001 - one bad episode must not end the check
                res = [{"episode": mf.path, "sub": p, "status": sync.FAILED, "reference": "", "shift": str(e)[:200],
                        "before": None, "after": None, "file": ""} for p in subs]
            for r in res:
                self.result.emit(r)


class SyncDialog(QDialog):
    def __init__(self, ctx, items, parent=None):
        """items = [(MediaFile of the episode, [subtitle paths])]. After accept(): self.chosen = results to use."""
        super().__init__(parent)
        self.results, self.chosen = [], []
        self.setWindowTitle("Subtitle sync")
        self.resize(980, 520)
        lay = QVBoxLayout(self)
        intro = QLabel("Each added subtitle is compared with the subtitles inside its episode, or with the audio when "
                       "there are none. Your files are not changed: ticked rows are muxed with the corrected timing.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Use", "Subtitle", "Result", "Shift", "Match", "Compared with"])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        h = self.table.horizontalHeader()
        for col, w in ((COL_USE, 44), (COL_RESULT, 160), (COL_SHIFT, 210), (COL_MATCH, 110), (COL_REF, 150)):
            self.table.setColumnWidth(col, w)
        h.setSectionResizeMode(COL_SUB, QHeaderView.Stretch)
        self.table.horizontalHeaderItem(COL_MATCH).setToolTip(
            "How well the lines fit the reference, before and after. The same dialogue in two languages is usually "
            "60-90 %, unrelated subtitles stay under 20 %.")
        lay.addWidget(self.table, 1)
        self.bar = QProgressBar()
        self.bar.setRange(0, len(items))
        self.bar.setTextVisible(False)
        self.bar.setMaximumHeight(8)
        lay.addWidget(self.bar)
        self.label = QLabel("", objectName="Muted")
        lay.addWidget(self.label)
        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_close = QPushButton("Cancel")
        self.btn_use = QPushButton("Use corrected timing", objectName="Primary")
        self.btn_use.setEnabled(False)
        row.addWidget(self.btn_close)
        row.addWidget(self.btn_use)
        lay.addLayout(row)
        self.btn_close.clicked.connect(self.reject)
        self.btn_use.clicked.connect(self._use)
        self.total = len(items)
        self.worker = _Worker(ctx.engine, items, ctx.settings.fallback_sub_charset or "cp1251", self)
        self.worker.step.connect(self._step)
        self.worker.result.connect(self._add)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def _step(self, i, text):
        self.bar.setValue(i)
        self.label.setText(f"Episode {i + 1} of {self.total}: {text}")

    def _add(self, r):
        t, row = self.table, self.table.rowCount()
        self.results.append(r)
        t.insertRow(row)
        use = CheckCell(r["status"] == sync.SHIFTED and bool(r["file"]))
        use.box.setEnabled(bool(r["file"]))
        use.box.toggled.connect(self._refresh)
        t.setCellWidget(row, COL_USE, use)
        match = "" if r["before"] is None else f"{max(0, r['before']):.0%} to {max(0, r['after']):.0%}"
        if r["status"] == sync.IN_SYNC and r["before"] is not None:
            match = f"{max(0, r['before']):.0%}"
        shift = "" if r["status"] == sync.NO_MATCH else r["shift"]
        for col, text in ((COL_SUB, os.path.basename(r["sub"])), (COL_RESULT, r["status"]), (COL_SHIFT, shift),
                          (COL_MATCH, match), (COL_REF, r["reference"])):
            it = QTableWidgetItem(text)
            it.setToolTip(TIP[r["status"]] if col == COL_RESULT else r["sub"] if col == COL_SUB else text)
            t.setItem(row, col, it)
        t.item(row, COL_RESULT).setForeground(QColor(C[COLOR[r["status"]]]))
        self._refresh()

    def _ticked(self):
        return [r for i, r in enumerate(self.results) if r["file"] and self.table.cellWidget(i, COL_USE).isChecked()]

    def _refresh(self):
        n = len(self._ticked())
        self.btn_use.setEnabled(n > 0 and not self.worker.isRunning())
        self.btn_use.setText(f"Use corrected timing for {n} file{'s' if n != 1 else ''}" if n else "Use corrected timing")

    def _finished(self):
        self.bar.setValue(self.total)
        self.btn_close.setText("Close")
        count = {}
        for r in self.results:
            count[r["status"]] = count.get(r["status"], 0) + 1
        self.label.setText(", ".join(f"{n} {s[0].lower() + s[1:]}" for s, n in count.items()) or "Nothing was checked")
        self._refresh()

    def _use(self):
        self.chosen = self._ticked()
        self.accept()

    def done(self, code):
        self.worker.cancel = True
        self.worker.wait()
        super().done(code)
