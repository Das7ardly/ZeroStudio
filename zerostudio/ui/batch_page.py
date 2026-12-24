"""Batch multiplex: many episodes + a folder of subtitles, same language rules for all."""
import os

from PySide6.QtCore import QMimeData, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIntValidator
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QGridLayout, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QRadioButton, QScrollArea,
                               QSizePolicy, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import sync
from ..batch import AUDIO_EXTS, Rules, episode_key, match_subtitles, plan_episode
from ..commands import build_mux_args, expected_result, mux_inputs
from ..jobs import Job
from ..mediainfo import detect_text_charset, identify
from .fileinfo import TYPE_NAME
from .icons import icon
from .setup_dialog import AlassSetupDialog
from .sync_dialog import SyncDialog
from .theme import C
from .widgets import (DropFilter, LangCombo, LangListEdit, add_shortcuts, card, expand_paths, page_header, pick_files,
                      pick_folder, run_async)

VIDEO_EXTS = ("mkv", "mp4", "m4v", "avi", "ts", "m2ts", "mov", "webm")
SUB_EXTS = ("srt", "ass", "ssa", "sup", "sub", "idx", "vtt", "usf")
EXTRA_EXTS = SUB_EXTS + AUDIO_EXTS
DEFAULT_SUB = [("smart", "Smart: preferred, but not when audio is already that language"),
               ("first", "Always the first preferred subtitle"), ("none", "No default subtitle")]


class EpisodeTree(QTreeWidget):
    """Added files can be dragged onto another episode. Data: UserRole = path, UserRole + 2 = "added" / "episode"."""
    paired = Signal(list, str)       # added files, episode
    MIME = "application/x-zerostudio-added"

    def __init__(self):
        super().__init__()
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)

    def _files(self):
        return [i.data(0, Qt.UserRole) for i in self.selectedItems() if i.data(0, Qt.UserRole + 2) == "added"]

    def mimeTypes(self):
        return [self.MIME]

    def mimeData(self, items):
        data = QMimeData()
        if any(i.data(0, Qt.UserRole + 2) == "added" for i in items):
            data.setData(self.MIME, b"1")
        return data

    def startDrag(self, actions):
        if self._files():
            super().startDrag(actions)

    def _episode_at(self, pos):
        it = self.itemAt(pos)
        while it is not None and it.parent() is not None:
            it = it.parent()
        return it.data(0, Qt.UserRole) if it is not None and it.data(0, Qt.UserRole + 2) == "episode" else ""

    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(self.MIME):
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        super().dragMoveEvent(e)          # scrolls near the edges
        if e.mimeData().hasFormat(self.MIME) and self._episode_at(e.position().toPoint()):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        episode, files = self._episode_at(e.position().toPoint()), self._files()
        e.setDropAction(Qt.IgnoreAction)       # the list is rebuilt from the plan, Qt must not move rows itself
        e.accept()
        if episode and files:
            QTimer.singleShot(0, lambda: self.paired.emit(files, episode))


class BatchMuxPage(QWidget):
    def __init__(self, app_ctx, parent=None):
        super().__init__(parent)
        self.ctx = app_ctx
        s = app_ctx.settings
        self.episodes = {}       # path -> MediaFile
        self.subs = {}           # added files (subtitles and audio): path -> MediaFile
        self.overrides = {}      # episode path -> {"source:track_id": keep?}
        self.plans = {}          # episode path -> (spec, summary)
        self.manual = {}         # added file -> episode chosen by hand ('' = none)
        self.synced = {}         # (episode, added file) -> (corrected copy, "+2.4 s")
        self.unchecked = set()   # episodes the user excluded
        self._pending = 0

        # The page scrolls when the window is too low for everything (small screens with "More rules" open)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        body.setMinimumWidth(1)      # never wider than the window: squeeze, don't scroll sideways
        scroll.setWidget(body)
        outer.addWidget(scroll)
        root = QVBoxLayout(body)
        root.setContentsMargins(22, 8, 22, 12)
        root.setSpacing(12)
        root.addLayout(page_header("Batch episodes",
                                   "Add a season plus its subtitle and audio files. They are matched by S01E02, 1x02 or "
                                   "file name, unwanted tracks are dropped, and every episode is muxed with the same "
                                   "rules. Tick or untick any track below to override."))

        # Rules
        rc, rl = card("Rules", "applied to every episode")
        self.preset = QComboBox()
        self.preset.setMinimumWidth(200)
        self.preset.setToolTip("Switch all rules below at once, More rules included")
        self.btn_preset_save = QPushButton("Save as preset", objectName="Flat")
        self.btn_preset_del = QPushButton("Delete", objectName="Flat")
        rc.title_row.addWidget(QLabel("Preset", objectName="Muted"))
        rc.title_row.addWidget(self.preset)
        rc.title_row.addWidget(self.btn_preset_save)
        rc.title_row.addWidget(self.btn_preset_del)
        g = QGridLayout()       # everyday rules, always visible
        g2 = QGridLayout()      # the rest, behind "More rules"
        for grid in (g, g2):
            grid.setHorizontalSpacing(10)
            grid.setVerticalSpacing(8)
            grid.setColumnMinimumWidth(0, 112)
            grid.setColumnMinimumWidth(2, 112)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(3, 1)
        g.addWidget(self._lab("Keep audio", "audio"), 0, 0)
        self.audio_keep = LangListEdit(s.batch_audio_keep)
        self.audio_keep.setPlaceholderText("all  (or e.g. bul, eng)")
        self.audio_keep.setToolTip("Audio languages to keep, in order of preference. The first one becomes Default.\n"
                                   "If an episode has none of them, all its audio is kept.")
        g.addWidget(self.audio_keep, 0, 1)
        g.addWidget(self._lab("Keep subtitles", "subtitles"), 0, 2)
        self.sub_keep = LangListEdit(s.batch_sub_keep)
        self.sub_keep.setPlaceholderText("all  (or e.g. bul, eng)")
        self.sub_keep.setToolTip("Embedded subtitle languages to keep, in order of preference. Added subtitle files "
                                 "are always kept.")
        g.addWidget(self.sub_keep, 0, 3)
        self.keep_und = QCheckBox("Keep tracks without a language (und)")
        self.keep_und.setChecked(s.batch_keep_und)
        g2.addWidget(self.keep_und, 1, 3)
        self.drop_sdh = QCheckBox("Remove SDH / CC / Signs")
        self.drop_sdh.setChecked(s.batch_drop_sdh)
        self.drop_sdh.setToolTip("Hearing-impaired and signs-only subtitles: the Matroska hearing-impaired flag, or "
                                 "SDH, HI, CC, Signs or Songs in the track or file name\n(e.g. 'English SDH', "
                                 "'English[CC]', 'English[Signs]', 'Signs & Songs').\nThe only subtitle of a language is never removed.")
        self.drop_img = QCheckBox("Remove PGS / image subs")
        self.drop_img.setChecked(s.batch_drop_image_subs)
        self.drop_img.setToolTip("Blu-ray PGS, DVD VobSub and DVB bitmap subtitles (not text).\n"
                                 "The only subtitle of a language is never removed.")
        self.one_per_lang = QCheckBox("Only one subtitle per language")
        self.one_per_lang.setChecked(s.batch_one_sub_per_lang)
        self.one_per_lang.setToolTip("Keeps the best one per language: your added file first, then text over PGS, "
                                     "then regular over SDH.\nForced subtitles are separate and stay.")
        self.drop_subs = QCheckBox("Remove all embedded subtitles")
        self.drop_subs.setChecked(s.batch_drop_embedded_subs)
        g2.addWidget(self._lab("Subtitle clean-up", "subtitles"), 2, 0)
        g2.addWidget(self.drop_sdh, 2, 1)
        g2.addWidget(self.drop_img, 2, 3)
        g2.addWidget(self.one_per_lang, 3, 1)
        g2.addWidget(self.drop_subs, 3, 3)
        g2.addWidget(QLabel("Default subtitle"), 1, 0)
        self.default_sub = QComboBox()
        for key, text in DEFAULT_SUB:
            self.default_sub.addItem(text, key)
        self.default_sub.setCurrentIndex(max(0, self.default_sub.findData(s.batch_default_sub)))
        g2.addWidget(self.default_sub, 1, 1)
        g2.addWidget(self._lab("Added audio", "audio"), 0, 0)
        self.ext_audio_lang = LangCombo(s.batch_ext_audio_lang)
        self.ext_audio_lang.setToolTip("Language for added audio files (dubs) when the file name doesn't say.")
        g2.addWidget(self.ext_audio_lang, 0, 1)
        g2.addWidget(QLabel("Name / delay"), 0, 2)
        ar = QHBoxLayout()
        self.ext_audio_name = QLineEdit(s.batch_ext_audio_name)
        self.ext_audio_name.setPlaceholderText("optional, e.g. Български дублаж")
        self.ext_audio_delay = QLineEdit(str(s.batch_ext_audio_delay or "0"))
        self.ext_audio_delay.setValidator(QIntValidator(-3600000, 3600000))
        self.ext_audio_delay.setMaximumWidth(90)
        self.ext_audio_delay.setToolTip("Shift added audio by this many milliseconds (negative = earlier) "
                                        "if the dub is out of sync.")
        ar.addWidget(self.ext_audio_name, 1)
        ar.addWidget(self.ext_audio_delay)
        ar.addWidget(QLabel("ms"))
        g2.addLayout(ar, 0, 3)
        g.addWidget(self._lab("Added subtitles", "subtitles"), 1, 0)
        self.ext_lang = LangCombo(s.batch_ext_lang)
        self.ext_lang.setToolTip("Used when the subtitle file name has no language (Show.S01E02.bg.srt says bul).")
        g.addWidget(self.ext_lang, 1, 1)
        g.addWidget(QLabel("Track name"), 1, 2)
        self.ext_name = QLineEdit(s.batch_ext_name)
        self.ext_name.setPlaceholderText("optional, e.g. Български")
        g.addWidget(self.ext_name, 1, 3)
        # By track number (position among that type: Audio 1, Audio 2, Subtitles 1 ...)
        self.audio_num_mode, self.audio_nums = self._num_row(s.batch_audio_by_num, s.batch_audio_nums, "audio")
        self.sub_num_mode, self.sub_nums = self._num_row(s.batch_sub_by_num, s.batch_sub_nums, "subtitles")
        g2.addWidget(self._lab("Audio by track", "audio"), 4, 0)
        na = QHBoxLayout()
        na.addWidget(self.audio_num_mode)
        na.addWidget(self.audio_nums, 1)
        g2.addLayout(na, 4, 1)
        g2.addWidget(self._lab("Subs by track", "subtitles"), 4, 2)
        ns = QHBoxLayout()
        ns.addWidget(self.sub_num_mode)
        ns.addWidget(self.sub_nums, 1)
        g2.addLayout(ns, 4, 3)
        self.reorder = QCheckBox("Order tracks by language preference (added files first)")
        self.reorder.setChecked(s.batch_reorder)
        g2.addWidget(self.reorder, 5, 1, 1, 3)
        rl.addLayout(g)
        rc.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        mrow = QHBoxLayout()
        self.btn_more = QPushButton("More rules", objectName="Expander")
        self.btn_more.setCheckable(True)
        self.btn_more.setChecked(bool(s.batch_more_rules))
        self.btn_more.setCursor(Qt.PointingHandCursor)
        self.btn_more.setToolTip("Added audio, default subtitle, SDH / PGS clean-up, tracks by number, track order")
        self.more_summary = QLabel("", objectName="Muted")
        mrow.addWidget(self.btn_more)
        mrow.addWidget(self.more_summary, 1)
        rl.addLayout(mrow)
        self.more = QWidget()
        g2.setContentsMargins(0, 0, 0, 0)
        self.more.setLayout(g2)
        rl.addWidget(self.more)
        self.btn_more.toggled.connect(self._toggle_more)
        self._toggle_more(self.btn_more.isChecked(), save=False)
        root.addWidget(rc)

        # Episodes
        ec, el = card("Episodes")
        self.status = QLabel("", objectName="Muted")
        ec.title_row.addWidget(self.status)
        self.tree = EpisodeTree()
        self.tree.paired.connect(self._pair)
        self.tree.setHeaderLabels(["Episode / track", "Now in the file", "After muxing", "Notes"])
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setAlternatingRowColors(True)
        self.tree.setMinimumHeight(190)
        hh = self.tree.header()
        hh.setSectionResizeMode(0, QHeaderView.Interactive)
        hh.setSectionResizeMode(1, QHeaderView.Interactive)
        hh.setSectionResizeMode(2, QHeaderView.Interactive)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        for col, w in ((0, 300), (1, 250), (2, 250)):
            self.tree.setColumnWidth(col, w)
        self.hint = QLabel("Drop episodes, subtitle files, audio files or whole folders here", objectName="DropHint",
                           alignment=Qt.AlignCenter)
        el.addWidget(self.tree, 1)
        el.addWidget(self.hint, 1)
        self.unmatched = QLabel("", objectName="Muted")
        self.unmatched.setWordWrap(True)
        self.unmatched.setStyleSheet(f"color: {C['warn']};")
        el.addWidget(self.unmatched)
        br = QHBoxLayout()
        self.btn_eps = QPushButton("Add files")
        self.btn_eps.setIcon(icon("plus", C["text"], 18))
        self.btn_eps.setToolTip("Episodes, subtitle files and audio files (dubs: .ac3 .eac3 .aac .dts .mka .flac "
                                ".opus ...) in one go.\nZeroStudio tells them apart and matches subtitles and audio "
                                "to their episodes.  Ctrl+O")
        self.btn_folder = QPushButton("Add folder")
        self.btn_folder.setIcon(icon("folder", C["text"], 18))
        self.btn_folder.setToolTip("Adds every video, subtitle and audio file inside (subfolders too)")
        self.btn_remove = QPushButton("Remove")
        self.btn_remove.setToolTip("Remove the selected episodes or added files from the list (Delete)")
        self.btn_clear = QPushButton("Clear")
        for b in (self.btn_eps, self.btn_folder, self.btn_remove, self.btn_clear):
            br.addWidget(b)
        br.addStretch(1)
        self.btn_reset = QPushButton("Undo my changes", objectName="Flat")
        self.btn_reset.setToolTip("Forget what you ticked, paired or synced by hand and use the rules again")
        self.btn_reset.clicked.connect(self._reset_overrides)
        br.addWidget(self.btn_reset)
        self.btn_expand = QPushButton("Expand all", objectName="Flat")
        self.btn_collapse = QPushButton("Collapse all", objectName="Flat")
        self.btn_expand.clicked.connect(self.tree.expandAll)
        self.btn_collapse.clicked.connect(self.tree.collapseAll)
        br.addWidget(self.btn_expand)
        br.addWidget(self.btn_collapse)
        el.addLayout(br)
        root.addWidget(ec, 1)

        # Output
        oc, ol = card()
        orow = QHBoxLayout()
        orow.addWidget(QLabel("Save to"))
        self.rb_sub = QRadioButton('Subfolder "muxed" next to the episodes')
        self.rb_custom = QRadioButton("Folder")
        grp = QButtonGroup(self)
        grp.addButton(self.rb_sub)
        grp.addButton(self.rb_custom)
        (self.rb_custom if s.batch_out_mode == "custom" else self.rb_sub).setChecked(True)
        self.out_dir = QLineEdit(s.batch_out_dir)
        self.out_dir.setPlaceholderText("Choose a folder")
        self.btn_out = QPushButton("Browse")
        orow.addWidget(self.rb_sub)
        orow.addWidget(self.rb_custom)
        orow.addWidget(self.out_dir, 1)
        orow.addWidget(self.btn_out)
        ol.addLayout(orow)
        arow = QHBoxLayout()
        self.summary = QLabel("", objectName="Muted")
        arow.addWidget(self.summary, 1)
        self.btn_sync = QPushButton("Check subtitle sync")
        self.btn_sync.setToolTip("Compares every added .srt / .ass with its episode and corrects the timing: constant "
                                 "shift, other frame rate, cut-out breaks.\nYour files are not changed.")
        self.btn_sync.clicked.connect(self.check_sync)
        arow.addWidget(self.btn_sync)
        self.btn_go = QPushButton("Mux episodes", objectName="Primary")
        self.btn_go.setToolTip("Ctrl+Enter")
        self.btn_go.setIcon(icon("play", C["on_accent"], 18))
        arow.addWidget(self.btn_go)
        ol.addLayout(arow)
        root.addWidget(oc)

        # Signals
        self._timer = QTimer(self, singleShot=True, interval=250, timeout=self.replan)
        self.preset.activated.connect(lambda _i: self._use_preset(self.preset.currentData()))
        self.btn_preset_save.clicked.connect(self._save_preset)
        self.btn_preset_del.clicked.connect(self._delete_preset)
        for w in (self.audio_keep, self.sub_keep, self.ext_name, self.ext_audio_name, self.ext_audio_delay,
                  self.audio_nums, self.sub_nums):
            w.textChanged.connect(self._timer.start)
        self.audio_num_mode.currentIndexChanged.connect(self._timer.start)
        self.sub_num_mode.currentIndexChanged.connect(self._timer.start)
        for w in (self.keep_und, self.drop_subs, self.reorder, self.drop_sdh, self.drop_img, self.one_per_lang):
            w.toggled.connect(self._timer.start)
        self.default_sub.currentIndexChanged.connect(self._timer.start)
        self.ext_lang.currentTextChanged.connect(self._timer.start)
        self.ext_audio_lang.currentTextChanged.connect(self._timer.start)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        def pat(exts):
            return " ".join("*." + e for e in exts)
        self.btn_eps.clicked.connect(lambda: self.add_paths(pick_files(
            self, s, "Add episodes, subtitles and audio",
            f"Episodes, subtitles and audio ({pat(VIDEO_EXTS + EXTRA_EXTS)});;Video files ({pat(VIDEO_EXTS)});;"
            f"Subtitles ({pat(SUB_EXTS)});;Audio ({pat(AUDIO_EXTS)});;All files (*)")))
        self.btn_folder.clicked.connect(self._add_folder)
        self.btn_remove.clicked.connect(self._remove)
        self.btn_clear.clicked.connect(self._clear)
        self.btn_out.clicked.connect(self._browse_out)
        self.btn_go.clicked.connect(self.start)
        self.tree.itemChanged.connect(self._item_changed)
        for w in (self, self.tree):
            DropFilter(w, lambda paths: self.add_paths(expand_paths(paths, VIDEO_EXTS + EXTRA_EXTS)))
        add_shortcuts(self, add=self.btn_eps.click, start=self.btn_go.click, remove=(self.tree, self._remove))
        self._show_presets()
        self._refresh()

    # ---------- presets ----------
    def _show_presets(self):
        """Fill the list and select the preset that equals the current rules ("Own rules" when none does)."""
        s = self.ctx.settings
        now = s.current_preset()
        self.preset.blockSignals(True)
        self.preset.clear()
        if not now:
            self.preset.addItem("Own rules", "")
        for name in s.batch_presets:
            self.preset.addItem(name, name)
        self.preset.setCurrentIndex(max(0, self.preset.findData(now)))
        self.preset.blockSignals(False)
        self.btn_preset_del.setEnabled(bool(now))

    def _use_preset(self, name):
        if not name:
            return
        s = self.ctx.settings
        s.apply_preset(name)
        widgets = {self.audio_keep: s.batch_audio_keep, self.sub_keep: s.batch_sub_keep, self.ext_name: s.batch_ext_name,
                   self.ext_audio_name: s.batch_ext_audio_name, self.ext_audio_delay: str(s.batch_ext_audio_delay or "0"),
                   self.audio_nums: s.batch_audio_nums, self.sub_nums: s.batch_sub_nums}
        for edit, text in widgets.items():
            edit.setText(text)
        for box, on in ((self.keep_und, s.batch_keep_und), (self.drop_subs, s.batch_drop_embedded_subs),
                        (self.drop_sdh, s.batch_drop_sdh), (self.drop_img, s.batch_drop_image_subs),
                        (self.one_per_lang, s.batch_one_sub_per_lang), (self.reorder, s.batch_reorder)):
            box.setChecked(bool(on))
        for combo, val in ((self.default_sub, s.batch_default_sub), (self.audio_num_mode, s.batch_audio_by_num),
                           (self.sub_num_mode, s.batch_sub_by_num)):
            combo.setCurrentIndex(max(0, combo.findData(val)))
        self.ext_lang.set_code(s.batch_ext_lang)
        self.ext_audio_lang.set_code(s.batch_ext_audio_lang)
        self._timer.stop()
        self.replan()

    def _save_preset(self):
        self._save_prefs()
        s = self.ctx.settings
        name, ok = QInputDialog.getText(self, "Save preset", "Name for these rules:", text=s.current_preset())
        name = name.strip()
        if not ok or not name:
            return
        if name in s.batch_presets and s.batch_presets[name] != s.rules_dict() and QMessageBox.question(
                self, "Save preset", f"Replace the preset \u201c{name}\u201d?") != QMessageBox.Yes:
            return
        s.batch_presets[name] = s.rules_dict()
        self._save_prefs()
        self._show_presets()
        self.ctx.toast(f"Preset saved: {name}")

    def _delete_preset(self):
        name = self.preset.currentData()
        if name and QMessageBox.question(self, "Delete preset", f"Delete the preset \u201c{name}\u201d? The rules on this "
                                         "page stay as they are.") == QMessageBox.Yes:
            self.ctx.settings.batch_presets.pop(name, None)
            self._save_prefs()
            self._show_presets()

    # ---------- pairing and sync ----------
    def _pair(self, files, episode):
        for f in files:
            if f in self.subs:
                self.manual[f] = episode
        self.replan()

    def _sync_items(self):
        items = []
        for e, (_spec, summ) in self.plans.items():
            if e in self.unchecked:
                continue
            subs = list(dict.fromkeys(x["path"] for x in summ["tracks"] if x["external"] and x["use"]
                                      and os.path.splitext(x["path"])[1].lower() in sync.SYNC_EXTS))
            if subs:
                items.append((self.episodes[e], subs))
        return items

    def check_sync(self):
        if not self.ctx.engine.ok:
            self.ctx.need_engine()
            return
        if not sync.alass_exe():
            if not sync.supported():
                QMessageBox.information(self, "Subtitle sync", "Install alass (alass-cli) so it is in the PATH, then try again.")
                return
            if QMessageBox.question(self, "Subtitle sync", "This needs alass, a free tool that lines subtitles up with a "
                                    "video. Download it now (about 25 MB, no admin rights)?") != QMessageBox.Yes:
                return
            AlassSetupDialog(self.ctx, self).exec()
            if not sync.alass_exe():
                return
        self.replan()
        items = self._sync_items()
        if not items:
            return
        dlg = SyncDialog(self.ctx, items, self)
        if dlg.exec():
            self.use_synced(dlg.results, dlg.chosen)

    def use_synced(self, results, chosen):
        for r in results:
            self.synced.pop((r["episode"], r["sub"]), None)
        for r in chosen:
            self.synced[(r["episode"], r["sub"])] = (r["file"], r["shift"])
        self.replan()
        self.ctx.toast(f"{len(chosen)} subtitle{'s' if len(chosen) != 1 else ''} will be muxed with corrected timing")

    def _toggle_more(self, on, save=True):
        self.more.setVisible(on)
        self.btn_more.setIcon(icon("chevron_down" if on else "chevron_right", C["muted"], 16))
        self._update_more_summary()
        if save:
            self.ctx.settings.batch_more_rules = bool(on)
            try:
                self.ctx.settings.save()
            except OSError:
                pass

    def _update_more_summary(self):
        """While "More rules" is closed, say which of them are active so nothing works behind your back."""
        if self.btn_more.isChecked():
            self.more_summary.setText("")
            return
        on = []
        for cb, text in ((self.drop_sdh, "remove SDH / CC / Signs"), (self.drop_img, "remove PGS"),
                         (self.one_per_lang, "one subtitle per language"), (self.drop_subs, "remove embedded subtitles")):
            if cb.isChecked():
                on.append(text)
        if not self.keep_und.isChecked():
            on.append("drop tracks without a language")
        if self.default_sub.currentData() != "smart":
            on.append("default subtitle: " + ("first preferred" if self.default_sub.currentData() == "first" else "none"))
        for combo, edit, what in ((self.audio_num_mode, self.audio_nums, "audio"), (self.sub_num_mode, self.sub_nums, "subtitle")):
            if combo.currentData() != "off" and edit.text().strip():
                on.append(f"{'keep only' if combo.currentData() == 'keep' else 'remove'} {what} tracks {edit.text().strip()}")
        if (self.ext_audio_delay.text() or "0").strip() not in ("0", "", "-0"):
            on.append(f"added audio {self.ext_audio_delay.text().strip()} ms")
        if not self.reorder.isChecked():
            on.append("original track order")
        self.more_summary.setText("active: " + ", ".join(on) if on else "added audio, default subtitle, clean-up, tracks by number")
        self.more_summary.setStyleSheet(f"color: {C['accent_hi'] if on else C['muted']};")

    NUM_MODES = [("off", "Use languages"), ("keep", "Keep only tracks"), ("drop", "Remove tracks")]

    def _num_row(self, mode, nums, kind):
        combo = QComboBox()
        for key, text in self.NUM_MODES:
            combo.addItem(text, key)
        combo.setCurrentIndex(max(0, combo.findData(mode)))
        edit = QLineEdit(nums)
        edit.setPlaceholderText("e.g. 1, 3 or 2-4")
        what = "audio" if kind == "audio" else "subtitle"
        tip = (f"Pick {what} tracks by number in every episode: 1 = first {what} track, 2 = second ...\n"
               f"The numbers are shown in the list below (e.g. '{'Audio' if kind == 'audio' else 'Subtitles'} 2').\n"
               f"When this is on, the language list only decides order and default for {what}.")
        combo.setToolTip(tip)
        edit.setToolTip(tip)
        combo.setMinimumWidth(150)

        def update():
            edit.setEnabled(combo.currentData() != "off")
        combo.currentIndexChanged.connect(update)
        update()
        return combo, edit

    @staticmethod
    def _lab(text, kind):
        lab = QLabel(text)
        lab.setStyleSheet(f"color: {C[kind]}; font-weight: 600;")
        return lab

    # ---------- loading ----------
    def _add_folder(self):
        d = pick_folder(self, self.ctx.settings, "Add folder")
        if d:
            self.add_paths(expand_paths([d], VIDEO_EXTS + EXTRA_EXTS))

    def add_paths(self, paths):
        if not paths:
            return
        if not self.ctx.engine.ok:
            self.ctx.need_engine()
            return
        mm = self.ctx.engine.tool("mkvmerge")
        fallback = self.ctx.settings.fallback_sub_charset or "cp1251"

        def read(path, is_sub):
            mf = identify(mm, path)
            if is_sub:       # detect the code page here, off the GUI thread; planning then finds it remembered
                detect_text_charset(path, fallback)
            return mf
        for p in paths:
            ext = os.path.splitext(p)[1].lower().lstrip(".")
            if ext == "sub" and os.path.exists(os.path.splitext(p)[0] + ".idx"):
                continue   # VobSub: mkvmerge reads the .idx, the .sub is its data file
            if p in self.episodes or p in self.subs:
                continue
            is_sub = ext in EXTRA_EXTS
            self._pending += 1
            run_async(lambda p=p, s=is_sub: read(p, s), lambda mf, err, p=p, s=is_sub: self._identified(p, mf, err, s))
        self._refresh()

    def _identified(self, path, mf, err, is_sub):
        self._pending -= 1
        if err:
            self.ctx.toast(f"Skipped {os.path.basename(path)}: {err}", error=True)
        elif is_sub:
            self.subs[path] = mf
        else:
            self.episodes[path] = mf
        if self._pending == 0:
            self.replan()
        else:
            self._refresh()

    def _remove(self):
        for it in self.tree.selectedItems():
            path = it.data(0, Qt.UserRole)
            if path in self.episodes:
                del self.episodes[path]
            elif path in self.subs:
                del self.subs[path]
        self.replan()

    def _clear(self):
        self.episodes, self.subs, self.plans = {}, {}, {}
        self.overrides.clear()
        self.manual.clear()
        self.synced.clear()
        self.unchecked.clear()
        self.replan()

    # ---------- planning ----------
    def rules(self):
        self._save_prefs()
        return Rules.from_settings(self.ctx.settings)

    def output_for(self, path):
        base = os.path.splitext(os.path.basename(path))[0] + ".mkv"
        if self.rb_custom.isChecked() and self.out_dir.text().strip():
            return os.path.join(self.out_dir.text().strip(), base)
        return os.path.join(os.path.dirname(path), "muxed", base)

    def _sorted_episodes(self):
        return sorted(self.episodes, key=lambda p: (episode_key(p) or (999, 999), os.path.basename(p).lower()))

    def replan(self):
        rules = self.rules()
        self._update_more_summary()
        self._show_presets()
        outputs = set()
        eps = self._sorted_episodes()
        matched, unmatched = match_subtitles(eps, sorted(self.subs), self.manual)
        self.plans = {}
        expanded = {self.tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(self.tree.topLevelItemCount())
                    if self.tree.topLevelItem(i).isExpanded()}
        first_time = self.tree.topLevelItemCount() == 0
        scroll = self.tree.verticalScrollBar().value()
        self.tree.blockSignals(True)
        self.tree.clear()
        bold = QFont(self.tree.font())
        bold.setBold(True)
        for e in eps:
            mf = self.episodes[e]
            ext = [(p, self.subs[p]) for p in matched.get(e, [])]
            out = self.output_for(e)        # two episodes with the same name must not share one output file
            root_, ext_, n_ = os.path.splitext(out)[0], os.path.splitext(out)[1], 2
            while os.path.normcase(out) in outputs:
                out, n_ = f"{root_} ({n_}){ext_}", n_ + 1
            outputs.add(os.path.normcase(out))
            spec, summ = plan_episode(mf, ext, rules, out, self.overrides.get(e),
                                      {p: self.synced[(e, p)] for p, _ in ext
                                       if (e, p) in self.synced and os.path.isfile(self.synced[(e, p)][0])})
            self.plans[e] = (spec, summ)
            it = QTreeWidgetItem(self.tree)
            it.setText(0, os.path.basename(e))
            it.setFont(0, bold)
            it.setToolTip(0, f"{e}\n-> {spec['output']}")
            it.setData(0, Qt.UserRole, e)
            it.setData(0, Qt.UserRole + 2, "episode")
            before_a = [t.language for t in mf.tracks if t.type == "audio"]
            before_s = [t.language + ("(f)" if t.forced else "") for t in mf.tracks if t.type == "subtitles"]
            it.setText(1, f"A: {' '.join(before_a) or '-'}   S: {' '.join(before_s) or '-'}")
            it.setText(2, f"A: {' '.join(summ['audio']) or '-'}   S: {' '.join(summ['subs']) or '-'}")
            it.setToolTip(1, "Audio and subtitle languages in the episode now")
            it.setToolTip(2, "After muxing, in the new order.  * = default   + = added file   (f) = forced")
            it.setForeground(2, QColor(C["accent_hi"]))
            notes = []
            if summ["dropped"]:
                notes.append(f"{summ['dropped']} track{'s' if summ['dropped'] != 1 else ''} removed")
            added_s = sum(1 for x in summ["tracks"] if x["external"] and x["use"] and x["track"].type == "subtitles")
            added_a = sum(1 for x in summ["tracks"] if x["external"] and x["use"] and x["track"].type == "audio")
            if added_a:
                notes.append(f"{added_a} audio added")
            if added_s:
                notes.append(f"{added_s} subtitle{'s' if added_s != 1 else ''} added")
            moved = sum(1 for x in summ["tracks"] if x["synced"] and x["use"])
            if moved:
                notes.append(f"{moved} synced")
            if any(x["manual"] for x in summ["tracks"]):
                notes.append("your changes")
            warn = list(summ["notes"])
            if not ext and self.subs:
                warn.append("no added file matched")
            it.setText(3, "; ".join(notes + warn))
            it.setToolTip(3, "\n".join(notes + warn))
            if warn:
                it.setForeground(3, QColor(C["warn"]))
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(0, Qt.Unchecked if e in self.unchecked else Qt.Checked)
            self._add_track_rows(it, summ["tracks"], e)
            it.setExpanded(e in expanded or (first_time and len(eps) <= 2))
        if unmatched:
            top = QTreeWidgetItem(self.tree)
            top.setText(0, f"Not matched ({len(unmatched)})")
            top.setText(1, "drag onto an episode or right-click")
            top.setForeground(0, QColor(C["warn"]))
            top.setForeground(1, QColor(C["muted"]))
            top.setFont(0, bold)
            for p in unmatched:
                ch = QTreeWidgetItem(top)
                ch.setText(0, os.path.basename(p))
                ch.setToolTip(0, p)
                ch.setData(0, Qt.UserRole, p)
                ch.setData(0, Qt.UserRole + 2, "added")
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.tree.verticalScrollBar().setValue(scroll)
        if unmatched:
            self.unmatched.setText(f"{len(unmatched)} added file{'s' if len(unmatched) != 1 else ''} did not match an "
                                   "episode and will not be muxed. See the end of the list.")
        else:
            self.unmatched.setText("")
        self._refresh()

    REASONS = {"language": "language not kept", "SDH": "SDH", "CC": "CC", "Signs": "Signs", "PGS/image": "PGS / image",
               "embedded subs off": "embedded subs removed", "by you": "by you",
               "track number": "track number"}
    # "duplicate eng" from the one-per-language rule is shown as is

    def _add_track_rows(self, parent, tracks, episode):
        strike = QFont(self.tree.font())
        strike.setStrikeOut(True)
        for x in tracks:
            t = x["track"]
            ch = QTreeWidgetItem(parent)
            det = t.details()
            tags = []
            if x["sdh"]:
                tags.append(x["sdh"])
            if x["image"]:
                tags.append("PGS/image")
            if x["external"]:
                ch.setText(0, f"+ {os.path.basename(x['path'])}")
                ch.setData(0, Qt.UserRole, x["path"])
                ch.setData(0, Qt.UserRole + 2, "added")
                ch.setToolTip(0, x["path"])
                ch.setText(1, f"not in the file (new {'audio' if t.type == 'audio' else 'subtitle'})")
                ch.setForeground(1, QColor(C["muted"]))
            else:
                label = TYPE_NAME.get(t.type, t.type) + (f" {x['type_pos']}" if x["type_pos"] else "")
                ch.setText(0, f"{label}   {t.codec}" + (f"  {det}" if det else ""))
                flags = [f for f, on in (("default", t.default), ("forced", t.forced)) if on] + tags
                ch.setText(1, t.language + (f"  \u201c{t.name}\u201d" if t.name else "") +
                           (f"  ({', '.join(flags)})" if flags else ""))
                ch.setToolTip(1, ch.text(1))
            ch.setForeground(0, QColor(C.get(t.type, C["other"])))
            ch.setData(0, Qt.UserRole + 1, (episode, x["key"]))
            ch.setFlags(ch.flags() | Qt.ItemIsUserCheckable)
            ch.setCheckState(0, Qt.Checked if x["use"] else Qt.Unchecked)
            ch.setToolTip(0, (x["path"] + "\n" if x["external"] else "") +
                          "Tick or untick to keep or remove this track. Right-click to do the same in all episodes.")
            if x["use"]:
                flags = [f for f, on in (("default", x["default"]), ("forced", x["forced"])) if on]
                if x["external"]:
                    flags += tags
                after = f"#{x['position']}  {x['language']}" + (f"  \u201c{x['name']}\u201d" if x["name"] else "")
                if flags:
                    after += f"  ({', '.join(flags)})"
                if x["external"]:
                    after += "  added"
                    if x["charset"]:
                        after += f", {x['charset']} -> UTF-8"
                    if x["synced"]:
                        after += f", timing {x['synced']}"
                    if x["delay"]:
                        after += f", {x['delay']:+d} ms"
                if x["manual"]:
                    after += "  (by you)"
                changed = (x["external"] or x["manual"] or x["default"] != t.default or x["language"] != t.language)
                ch.setText(2, after)
                ch.setToolTip(2, after)
                ch.setForeground(2, QColor(C["accent_hi"] if changed else C["text"]))
            else:
                why = self.REASONS.get(x["reason"], x["reason"])
                ch.setText(2, "removed" + (f"  ({why})" if why else ""))
                ch.setFont(2, strike)
                ch.setForeground(2, QColor(C["bad"]))
                ch.setForeground(1, QColor(C["muted"]))

    def _set_override(self, episode, key, keep):
        self.overrides.setdefault(episode, {})[key] = keep

    def _reset_overrides(self):
        self.overrides.clear()
        self.manual.clear()
        self.synced.clear()
        self.replan()

    def _menu(self, pos):
        item = self.tree.itemAt(pos)
        data = item.data(0, Qt.UserRole + 1) if item else None
        if item is not None and not data and item.data(0, Qt.UserRole + 2) == "added":
            m = QMenu(self)
            self._add_pair_menu(m, item, "")
            m.exec(self.tree.viewport().mapToGlobal(pos))
            return
        if not data:
            return
        episode, key = data
        x = next((t for t in self.plans[episode][1]["tracks"] if t["key"] == key), None)
        if not x:
            return
        m = QMenu(self)
        a_keep = m.addAction("Keep this track in all episodes (same language)")
        a_drop = m.addAction("Remove this track in all episodes (same language)")
        a_keep_n = a_drop_n = None
        if not x["external"] and x["type_pos"] and x["track"].type in ("audio", "subtitles"):
            label = f"{TYPE_NAME.get(x['track'].type)} {x['type_pos']}"
            m.addSeparator()
            a_keep_n = m.addAction(f"Keep {label} in all episodes (same track number)")
            a_drop_n = m.addAction(f"Remove {label} in all episodes (same track number)")
        if x["external"]:
            m.addSeparator()
            self._add_pair_menu(m, item, episode)
            if x["synced"]:
                m.addAction("Use the original timing").triggered.connect(
                    lambda: (self.synced.pop((episode, x["path"]), None), self.replan()))
        m.addSeparator()
        a_reset = m.addAction("Undo my ticks in this episode")
        act = m.exec(self.tree.viewport().mapToGlobal(pos))
        if act in (a_keep, a_drop):
            n = self._apply_everywhere(episode, x, act == a_keep)
            self.ctx.toast(f"Applied to {n} episode{'s' if n != 1 else ''}")
            self.replan()
        elif act is not None and act in (a_keep_n, a_drop_n):
            n = 0
            for ep, (_spec, summ) in self.plans.items():
                for t in summ["tracks"]:
                    if (not t["external"] and t["track"].type == x["track"].type
                            and t["type_pos"] == x["type_pos"]):
                        self._set_override(ep, t["key"], act == a_keep_n)
                        n += 1
            self.ctx.toast(f"Applied to {n} episode{'s' if n != 1 else ''}")
            self.replan()
        elif act == a_reset:
            self.overrides.pop(episode, None)
            self.replan()

    def _add_pair_menu(self, menu, item, episode):
        files = self.tree._files()
        path = item.data(0, Qt.UserRole)
        files = files if path in files else [path]
        sub = menu.addMenu("Add to episode" if not episode else "Move to episode")
        sub.setStyleSheet("QMenu { menu-scrollable: 1; }")
        for e in self._sorted_episodes():
            if e != episode:
                sub.addAction(os.path.basename(e)).triggered.connect(lambda _c=False, e=e: self._pair(files, e))
        if episode:
            menu.addAction("Don't add this file").triggered.connect(lambda: self._pair(files, ""))

    def _apply_everywhere(self, episode, x, keep):
        """Match the same track in other episodes: same type, language, added-or-not, and its position
        among tracks with that type and language (so 'the second English subtitle' maps to the second)."""
        def signature(tracks, target):
            same = [t for t in tracks if t["track"].type == target["track"].type
                    and t["language"] == target["language"] and t["external"] == target["external"]]
            return same.index(target) if target in same else -1

        src_tracks = self.plans[episode][1]["tracks"]
        nth = signature(src_tracks, x)
        n = 0
        for ep, (_spec, summ) in self.plans.items():
            same = [t for t in summ["tracks"] if t["track"].type == x["track"].type
                    and t["language"] == x["language"] and t["external"] == x["external"]]
            if 0 <= nth < len(same):
                self._set_override(ep, same[nth]["key"], keep)
                n += 1
        return n

    def _item_changed(self, item, col):
        data = item.data(0, Qt.UserRole + 1)
        if col == 0 and data:
            episode, key = data
            self._set_override(episode, key, item.checkState(0) == Qt.Checked)
            self._timer.start()
            return
        if col == 0 and item.parent() is None:
            path = item.data(0, Qt.UserRole)
            if item.checkState(0) == Qt.Checked:
                self.unchecked.discard(path)
            else:
                self.unchecked.add(path)
            self._refresh()

    def _browse_out(self):
        d = pick_folder(self, self.ctx.settings, "Output folder")
        if d:
            self.out_dir.setText(os.path.normpath(d))
            self.rb_custom.setChecked(True)
            self.replan()

    def _save_prefs(self):
        s = self.ctx.settings
        s.batch_audio_keep = self.audio_keep.text()
        s.batch_sub_keep = self.sub_keep.text()
        s.batch_keep_und = self.keep_und.isChecked()
        s.batch_drop_embedded_subs = self.drop_subs.isChecked()
        s.batch_ext_lang = self.ext_lang.code()
        s.batch_ext_name = self.ext_name.text()
        s.batch_default_sub = self.default_sub.currentData()
        s.batch_reorder = self.reorder.isChecked()
        s.batch_drop_sdh = self.drop_sdh.isChecked()
        s.batch_drop_image_subs = self.drop_img.isChecked()
        s.batch_one_sub_per_lang = self.one_per_lang.isChecked()
        s.batch_ext_audio_lang = self.ext_audio_lang.code()
        s.batch_ext_audio_name = self.ext_audio_name.text()
        s.batch_ext_audio_delay = self.ext_audio_delay.text() or "0"
        s.batch_audio_by_num = self.audio_num_mode.currentData()
        s.batch_audio_nums = self.audio_nums.text()
        s.batch_sub_by_num = self.sub_num_mode.currentData()
        s.batch_sub_nums = self.sub_nums.text()
        s.batch_out_mode = "custom" if self.rb_custom.isChecked() else "subfolder"
        s.batch_out_dir = self.out_dir.text()
        try:
            s.save()
        except OSError:
            pass

    # ---------- run ----------
    def start(self):
        if not self.ctx.engine.ok:
            self.ctx.need_engine()
            return
        if self.rb_custom.isChecked() and not self.out_dir.text().strip():
            QMessageBox.information(self, "Batch", "Choose an output folder.")
            return
        self._timer.stop()
        self.replan()
        todo = [e for e in self._sorted_episodes() if e not in self.unchecked]
        if not todo:
            QMessageBox.information(self, "Batch", "No episodes are ticked.")
            return
        sources = {os.path.normcase(os.path.abspath(p)) for p in list(self.episodes) + list(self.subs)}
        for e in todo:
            if os.path.normcase(os.path.abspath(self.plans[e][0]["output"])) in sources:
                QMessageBox.warning(self, "Batch", "An output file would overwrite a source file. "
                                                   "Choose another output folder.")
                return
        existing = [e for e in todo if os.path.exists(self.plans[e][0]["output"])]
        skip = set()
        if existing:
            box = QMessageBox(QMessageBox.Question, "Files exist",
                              f"{len(existing)} output file(s) already exist.", parent=self)
            b_over = box.addButton("Overwrite", QMessageBox.DestructiveRole)
            b_skip = box.addButton("Skip those", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() == b_skip:
                skip = set(existing)
            elif box.clickedButton() != b_over:
                return
        n = 0
        for e in todo:
            if e in skip:
                continue
            spec = self.plans[e][0]
            try:
                os.makedirs(os.path.dirname(spec["output"]), exist_ok=True)
            except OSError as ex:
                QMessageBox.warning(self, "Batch", f"Cannot create folder:\n{os.path.dirname(spec['output'])}\n\n{ex}")
                return
            mf = self.episodes[e]
            added = list(dict.fromkeys(x["path"] for x in self.plans[e][1]["tracks"] if x["external"] and x["use"]))
            added += [os.path.splitext(p)[0] + ".sub" for p in added if p.lower().endswith(".idx")]
            self.ctx.queue.add(Job("mux", os.path.basename(spec["output"]), build_mux_args(spec),
                                   output=spec["output"], outputs=[spec["output"]], inputs=mux_inputs(spec),
                                   expect=expected_result(spec, {e: mf}), originals=[e] + added))
            n += 1
        self.ctx.toast(f"Queued {n} episode{'s' if n != 1 else ''}")

    def _refresh(self):
        has = bool(self.episodes)
        self.tree.setVisible(has)
        self.hint.setVisible(not has)
        n = sum(1 for e in self.episodes if e not in self.unchecked)
        bits = []
        if self._pending:
            bits.append(f"reading {self._pending} file(s)...")
        if self.episodes or self.subs:
            bits.append(f"{len(self.episodes)} episodes, {len(self.subs)} added files")
        self.status.setText("  " + ", ".join(bits) if bits else "")
        self.summary.setText("Expand an episode to see every track: what it has now and what it gets after muxing."
                             if has else "")
        self.btn_sync.setEnabled(not self._pending and bool(self._sync_items()))
        self.btn_go.setEnabled(n > 0 and not self._pending)
        self.btn_go.setText(f"Mux {n} episode{'s' if n != 1 else ''}" if n else "Mux episodes")
