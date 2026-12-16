"""Heimdall-Kommandozentrale mit PySide6 und Fluent-Design: reine Darstellung.

Die Logik liegt vollständig im `StateAdapter`. Lese- und Schreibzugriffe laufen im Thread-Pool,
Widgets werden nur im Qt-Hauptthread angefasst (Ergebnisse kommen per Signal zurück).
"""

import contextlib
import html
import io
import sys
import textwrap
from collections.abc import Callable, Sequence
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRectF, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QColor, QFont, QGuiApplication, QIcon, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QMenu,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

with contextlib.redirect_stdout(io.StringIO()):  # die Bibliothek wirbt beim Import auf stdout
    import qfluentwidgets as qf
from qfluentwidgets import FluentIcon as FIF

from heimdall import __version__, updater
from heimdall.gui import projects, theme
from heimdall.gui.state_adapter import DashboardSnapshot, Gauge, StateAdapter
from heimdall.models import RoutingMode
from heimdall.settings import Scope, SettingValue
from heimdall.state import format_tokens, local_label

REFRESH_MS = 2500
LOCKED = ("os error 5", "os error 32", "Access is denied", "Zugriff verweigert",
          "being used by another process")  # fmt: skip
MAX_ACTIVITY = 40
ROLE_TEXT = {"fast_model": "Logs", "coder_model": "Code", "review_model": "Review"}
MODEL_STATE = {"READY": ("bereit", "green"), "MISSING": ("fehlt", "yellow"),
               "OFFLINE": ("offline", "red")}  # fmt: skip
MODES: list[tuple[RoutingMode, str]] = [
    ("hybrid_auto", "Automatisch"),
    ("cloud_only", "Nur Cloud"),
    ("local_only", "Nur lokal"),
]
SOURCE_TEXT = {
    "Standard": "Standard",
    "global": "global (~/.heimdall)",
    "pyproject.toml": "pyproject.toml",
    "Projekt": "Projekt (.heimdall)",
}


def icon() -> QIcon:
    return QIcon(str(files("heimdall.gui").joinpath("heimdall.ico")))


# --- Hintergrund-Arbeit -------------------------------------------------------------------


class _Job(QRunnable):
    def __init__(self, runner: "Runner", job_id: int, fn: Callable[[], Any]) -> None:
        super().__init__()
        self._runner, self._id, self._fn = runner, job_id, fn

    def run(self) -> None:
        try:
            result, error = self._fn(), None
        except Exception as exc:
            result, error = None, exc
        self._runner.finished.emit(self._id, result, error)


class Runner(QObject):
    """Führt Funktionen im Thread-Pool aus; Rückrufe laufen im Hauptthread."""

    finished = Signal(int, object, object)

    def __init__(self) -> None:
        super().__init__()
        self._callbacks: dict[int, Callable[[Any, Exception | None], None]] = {}
        self._next = 0
        self.finished.connect(self._deliver)

    @property
    def pending(self) -> int:
        return len(self._callbacks)

    def submit(self, fn: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> None:
        self._next += 1
        self._callbacks[self._next] = done
        QThreadPool.globalInstance().start(_Job(self, self._next, fn))

    @Slot(int, object, object)
    def _deliver(self, job_id: int, result: Any, error: Exception | None) -> None:
        self._callbacks.pop(job_id)(result, error)


# --- Bausteine ----------------------------------------------------------------------------


def _wrap(label: Any) -> Any:
    label.setWordWrap(True)
    return label


class Card(qf.SimpleCardWidget):
    def __init__(self, title: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(20, 16, 20, 18)
        self.box.setSpacing(10)
        if title:
            self.title = qf.StrongBodyLabel(title, self)
            self.box.addWidget(self.title)

    def add(self, widget: QWidget) -> Any:
        self.box.addWidget(widget)
        return widget

    def text(self, text: str = "", caption: bool = True) -> Any:
        label = _wrap(qf.CaptionLabel(text) if caption else qf.BodyLabel(text))
        return self.add(label)

    def row(self, *widgets: QWidget, stretch: bool = False) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setSpacing(8)
        for widget in widgets:
            layout.addWidget(widget)
        if stretch:
            layout.addStretch(1)
        self.box.addLayout(layout)
        return layout


class GaugeCard(Card):
    """Ring mit Ampelfarbe; ohne Limit leer mit „–“ statt irreführender 0 %."""

    def __init__(self, title: str, ring: int = 112, compact: bool = False) -> None:
        super().__init__("" if compact else title)
        self.heading = title
        self.empty = False
        self.state_text = ""
        body = QHBoxLayout()
        body.setSpacing(18)
        self.ring = qf.ProgressRing(self)
        self.ring.setFixedSize(ring, ring)
        self.ring.setStrokeWidth(8 if ring > 80 else 6)
        self.ring.setTextVisible(True)
        body.addWidget(self.ring)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        texts.addStretch(1)
        self.state = qf.SubtitleLabel("–") if not compact else qf.StrongBodyLabel("–")
        self.detail = _wrap(qf.CaptionLabel())
        self.hint = _wrap(qf.CaptionLabel())
        for widget in (self.state, self.detail, self.hint):
            texts.addWidget(widget)
        texts.addStretch(1)
        body.addLayout(texts, 1)
        self.box.addLayout(body)

    def show_gauge(self, gauge: Gauge) -> None:
        self.empty = not gauge.has_limit
        color = QColor(theme.NEUTRAL if self.empty else theme.LEVEL[gauge.level])
        self.ring.setCustomBarColor(color, color)
        self.ring.setValue(0 if self.empty else round(gauge.percent))
        self.ring.setFormat("–" if self.empty else "%p %")
        if self.empty:
            self.state_text = "Keine Session" if gauge.title == "Kontext" else "Ohne Limit"
        else:
            self.state_text = theme.LEVEL_TEXT[gauge.level]
        prefix = f"{self.heading} · " if not hasattr(self, "title") else ""
        self.state.setText(prefix + self.state_text)
        detail, _sep, hint = gauge.text.partition(" · ")
        self.detail.setText(detail)
        self.hint.setText(hint)


class HourChart(QWidget):
    """Balken je Stunde der letzten fünf Stunden, die laufende hervorgehoben."""

    def __init__(self) -> None:
        super().__init__()
        self.values: list[int] = [0] * 5
        self.setMinimumHeight(170)

    def set_values(self, values: list[int]) -> None:
        self.values = values
        self.update()

    def paintEvent(self, _: Any) -> None:  # noqa: N802 (Qt-Name)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        dark = qf.isDarkTheme()
        text = QColor("#C9D1DB" if dark else "#3B4350")
        base = QColor("#4A6A93" if dark else "#9DB8DA")
        current = qf.themeColor()
        n = max(1, len(self.values))
        width, height = self.width(), self.height()
        top, bottom = 22, height - 22
        peak = max([*self.values, 1])
        slot = width / n
        for i, value in enumerate(self.values):
            bar_h = max(2.0, (bottom - top) * value / peak)
            x = i * slot + slot / 2 - 16
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(current if i == n - 1 else base)
            painter.drawRoundedRect(QRectF(x, bottom - bar_h, 32, bar_h), 4, 4)
            painter.setPen(text)
            painter.drawText(
                QRectF(i * slot, bottom - bar_h - 20, slot, 18),
                Qt.AlignmentFlag.AlignCenter,
                format_tokens(value),
            )
            caption = "jetzt" if i == n - 1 else f"vor {n - 1 - i} h"
            painter.drawText(
                QRectF(i * slot, bottom + 4, slot, 18), Qt.AlignmentFlag.AlignCenter, caption
            )
        painter.end()


class SettingRow(QWidget):
    def __init__(self, value: SettingValue) -> None:
        super().__init__()
        setting = value.setting
        self.key = setting.key
        self.original = value.text if value.source != "Standard" else ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        labels = QVBoxLayout()
        labels.setSpacing(0)
        labels.addWidget(qf.BodyLabel(setting.label))
        if setting.hint:
            labels.addWidget(qf.CaptionLabel(setting.hint))
        layout.addLayout(labels, 4)
        self.field = qf.LineEdit()
        self.field.setPlaceholderText(value.text or "Standard")
        self.field.setText(self.original)
        self.field.setClearButtonEnabled(True)
        layout.addWidget(self.field, 3)
        self.source = SOURCE_TEXT[value.source]
        layout.addWidget(qf.CaptionLabel(self.source), 2)

    @property
    def changed(self) -> bool:
        return bool(self.field.text().strip() != self.original)


class Page(qf.ScrollArea):
    """Scrollbare Seite mit Überschrift; `body` nimmt die Karten auf."""

    def __init__(self, key: str, heading: str) -> None:
        super().__init__()
        self.setObjectName(key)
        self.view = QWidget()
        self.view.setObjectName("view")
        self.body = QVBoxLayout(self.view)
        self.body.setContentsMargins(36, 28, 36, 28)
        self.body.setSpacing(16)
        self.body.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.heading = qf.TitleLabel(heading)
        self.body.addWidget(self.heading)
        self.setWidget(self.view)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("QScrollArea{border:none;background:transparent}"
                           "#view{background:transparent}")  # fmt: skip

    def card(self, title: str = "") -> Card:
        card = Card(title)
        self.body.addWidget(card)
        return card


class Dialog(qf.MessageBoxBase):
    """Nicht blockierender Fluent-Dialog mit optionalen Feldern, Häkchen und Auswahl."""

    def __init__(
        self,
        parent: QWidget,
        title: str,
        text: str,
        confirm: str,
        on_confirm: Callable[[list[str], list[bool]], None],
        *,
        fields: Sequence[str] = (),
        checks: Sequence[tuple[str, bool]] = (),
        choices: Sequence[tuple[str, Callable[[], None]]] = (),
        browse: bool = False,
    ) -> None:
        super().__init__(parent)
        self.viewLayout.addWidget(qf.SubtitleLabel(title))
        self.viewLayout.addWidget(_wrap(qf.BodyLabel(text)))
        for label, action in choices:
            button = qf.PushButton(FIF.FOLDER, textwrap.shorten(label, 60, placeholder="…"))
            button.clicked.connect(lambda _=False, a=action: (self.reject(), a()))
            self.viewLayout.addWidget(button)
        self.fields = [qf.LineEdit() for _ in fields]
        for field, hint in zip(self.fields, fields, strict=True):
            field.setPlaceholderText(hint)
            field.setClearButtonEnabled(True)
            self.viewLayout.addWidget(field)
        if browse and self.fields:
            pick = qf.PushButton(FIF.FOLDER_ADD, "Ordner auswählen …")
            pick.clicked.connect(self._browse)
            self.viewLayout.addWidget(pick)
        self.checks = [qf.CheckBox(label) for label, _ in checks]
        for box, (_, active) in zip(self.checks, checks, strict=True):
            box.setChecked(active)
            self.viewLayout.addWidget(box)
        self.yesButton.setText(confirm)
        self.cancelButton.setText("Abbrechen")
        self.widget.setMinimumWidth(460)
        self.accepted.connect(
            lambda: on_confirm(
                [f.text() for f in self.fields], [c.isChecked() for c in self.checks]
            )
        )

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Projektordner wählen")
        if folder:
            self.fields[0].setText(folder)


# --- Hauptfenster -------------------------------------------------------------------------


class HeimdallWindow(qf.FluentWindow):
    def __init__(
        self, adapter: StateAdapter, *, tray: bool = True, check_updates: bool = False
    ) -> None:
        super().__init__()
        self.adapter = adapter
        self.runner = Runner()
        self.snapshot: DashboardSnapshot | None = None
        self.busy = ""  # Name der laufenden Aktion
        self.dialog: Dialog | None = None
        self.activity: list[str] = []
        self.buttons: dict[str, Any] = {}
        self._project_only: list[Any] = []
        self._refreshing = False
        self._generation = 0
        self._settings_for: str | None = None
        self._quitting = False
        self._tray_hint_shown = False
        self._bar: Any = None
        self.setWindowIcon(icon())
        self.setWindowTitle("Heimdall")
        self.resize(1240, 860)
        self.setMinimumSize(980, 680)
        self._build_pages()
        self.monitor = Monitor(self)
        self.tray = self._build_tray() if tray and QSystemTrayIcon.isSystemTrayAvailable() else None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(REFRESH_MS)
        if self.adapter.root is None:
            QTimer.singleShot(300, self.open_project_dialog)
        self.refresh()
        self.update_info: updater.UpdateInfo | None = None
        self.update_bar: Any = None
        QTimer.singleShot(800, self._report_last_update)
        if check_updates:
            QTimer.singleShot(2500, lambda: self.do_check_update(quiet=True))

    # --- Aufbau -------------------------------------------------------------------------

    def _btn(self, page: str, label: str, fi: Any, slot: Callable[[], None], *,
             primary: bool = False, project: bool = False) -> Any:  # fmt: skip
        button = (qf.PrimaryPushButton if primary else qf.PushButton)(fi, label)
        button.clicked.connect(lambda _=False: slot())
        self.buttons[f"{page}:{label}"] = button
        if project:
            self._project_only.append(button)
        return button

    def _modes(self, page: str) -> Any:
        seg = qf.SegmentedWidget()
        for mode, label in MODES:
            seg.addItem(mode, label, onClick=lambda _=False, m=mode: self.do_mode(m))
        self.buttons[f"{page}:modes"] = seg
        return seg

    def _build_pages(self) -> None:
        self.pages: dict[str, Page] = {}
        self._overview()
        self._budget()
        self._local()
        self._phase()
        self._tools()
        self._activity_page()
        self._settings()
        spec = [
            ("overview", FIF.HOME, "Übersicht"),
            ("budget", FIF.PIE_SINGLE, "Budget"),
            ("local", FIF.ROBOT, "Lokal"),
            ("phase", FIF.FLAG, "Phase"),
            ("tools", FIF.DEVELOPER_TOOLS, "Werkzeuge"),
            ("activity", FIF.HISTORY, "Aktivität"),
        ]
        for key, fi, text in spec:
            self.addSubInterface(self.pages[key], fi, text)
        self.navigationInterface.addItem(
            "monitor", FIF.PIN, "Als Monitor andocken",
            onClick=lambda: self.set_compact(True), selectable=False,
            position=qf.NavigationItemPosition.BOTTOM,
        )  # fmt: skip
        self.addSubInterface(
            self.pages["settings"], FIF.SETTING, "Einstellungen", qf.NavigationItemPosition.BOTTOM
        )

    def _overview(self) -> None:
        page = self.pages["overview"] = Page("overview", "Heimdall")
        head = QHBoxLayout()
        names = QVBoxLayout()
        names.setSpacing(0)
        self.project_name = qf.TitleLabel("Heimdall")
        self.project_path = qf.CaptionLabel()
        names.addWidget(self.project_name)
        names.addWidget(self.project_path)
        head.addLayout(names, 1)
        self.mode_tag = qf.PillPushButton("–")
        self.mode_tag.setCheckable(False)
        self.level_tag = qf.PillPushButton("Lädt …")
        self.level_tag.setCheckable(False)
        head.addWidget(self.mode_tag)
        head.addWidget(self.level_tag)
        head.addWidget(self._btn("overview", "Projekt", FIF.FOLDER, self.open_project_dialog))
        page.heading.hide()
        page.body.insertLayout(0, head)

        self.banner = qf.InfoBar(
            qf.InfoBarIcon.INFORMATION, "Globaler Modus",
            "Budget, Kontext und Routing laufen. Gate, STATE.md, Blocker und Delegation gibt es "
            "erst nach dem Einrichten – dabei entstehen .heimdall/ und STATE.md im Ordner.",
            isClosable=False, duration=-1, parent=page.view,
        )  # fmt: skip
        self.banner.addWidget(self._btn("overview", "Einrichten", FIF.ADD, self.open_setup_dialog,
                                        primary=True))  # fmt: skip
        page.body.addWidget(self.banner)

        gauges = QHBoxLayout()
        gauges.setSpacing(16)
        self.gauges = {
            "five_hour": GaugeCard("5-Stunden-Fenster"),
            "weekly": GaugeCard("Woche"),
            "context": GaugeCard("Kontext"),
        }
        for card in self.gauges.values():
            gauges.addWidget(card)
        page.body.addLayout(gauges)

        cards = QHBoxLayout()
        cards.setSpacing(16)
        route = Card("Cloud oder lokal")
        route.add(self._modes("overview"))
        self.routing_labels = [route.text()]
        route.box.addStretch(1)
        route.row(self._btn("overview", "Lokal arbeiten", FIF.ROBOT,
                            lambda: self.go("local")), stretch=True)  # fmt: skip
        quality = Card("Phase und Qualität")
        self.phase_labels = [quality.text(caption=False)]
        self.plan_labels = [quality.text()]
        self.gate_labels = [quality.text()]
        self.blocker_labels = [quality.text()]
        quality.box.addStretch(1)
        quality.row(
            self._btn("overview", "Gate prüfen", FIF.ACCEPT, self.do_gate, project=True),
            self._btn("overview", "Details", FIF.CHEVRON_RIGHT, lambda: self.go("phase")),
            stretch=True,
        )
        session = Card("Session")
        self.burn_labels = [session.text()]
        self.agent_labels = [session.text()]
        session.box.addStretch(1)
        session.text("Die Übergabe fasst Phase, Stand und nächsten Schritt kompakt zusammen – "
                     "für eine neue Session mit kaltem Cache.")  # fmt: skip
        session.row(self._btn("overview", "Übergabe kopieren", FIF.COPY, self.do_rollover),
                    stretch=True)  # fmt: skip
        for card in (route, quality, session):
            card.setMinimumHeight(230)
            cards.addWidget(card)
        page.body.addLayout(cards)
        page.body.addStretch(1)

    def _budget(self) -> None:
        page = self.pages["budget"] = Page("budget", "Budget")
        chart = page.card("Verbrauch pro Stunde (letzte 5 Stunden)")
        self.burn_labels.append(chart.text())
        self.chart = chart.add(HourChart())
        usage = page.card("Mit /usage abgleichen")
        usage.text("Claude zeigt unter /usage den echten Verbrauch – auch aus Sessions, die "
                   "Heimdall nicht sieht (Web, Desktop). Prozent oder Tokens, z. B. 45% oder "
                   "1.2M. Leere Felder bleiben, wie sie sind.")  # fmt: skip
        self.used_5h, self.used_week = qf.LineEdit(), qf.LineEdit()
        self.used_5h.setPlaceholderText("5-Stunden-Fenster jetzt")
        self.used_week.setPlaceholderText("Woche jetzt")
        usage.row(
            self.used_5h, self.used_week,
            self._btn("budget", "Übernehmen", FIF.ACCEPT, self.do_calibrate, primary=True),
            self._btn("budget", "Abgleich entfernen", FIF.DELETE, self.do_clear_calibration),
        )  # fmt: skip
        limits = page.card("Limits und Ampel")
        limits.text("Gilt für alle Projekte, weil das Kontingent dasselbe ist. Leer = Standard.")
        self.setting_boxes: dict[str, QVBoxLayout] = {"Budget": QVBoxLayout()}
        limits.box.addLayout(self.setting_boxes["Budget"])
        limits.row(self._btn("budget", "Limits speichern", FIF.SAVE,
                             lambda: self.do_save_settings("Budget", "global"), primary=True),
                   stretch=True)  # fmt: skip

    def _local(self) -> None:
        page = self.pages["local"] = Page("local", "Lokal mit Ollama")
        route = page.card("Routing")
        route.add(self._modes("local"))
        self.routing_labels.append(route.text())
        route.text("Automatisch: bei gelber oder roter Ampel schlägt Heimdall vor, klar "
                   "umrissene Pakete lokal zu erledigen.")  # fmt: skip
        models = page.card("Modelle")
        self.roles_box = QVBoxLayout()
        models.box.addLayout(self.roles_box)
        self.savings_label = models.text()
        models.row(
            self._btn("local", "Fehlende Modelle laden", FIF.DOWNLOAD, self.do_pull),
            self._btn("local", "Erneut prüfen", FIF.SYNC, self.do_recheck_models),
            stretch=True,
        )
        task = page.card("Aufgabe lokal erledigen lassen")
        task.text("Das Coder-Modell ändert nur die genannten Dateien. Bleibt das Build-Gate rot, "
                  "wird alles zurückgesetzt. Ohne GPU dauert das mehrere Minuten.")  # fmt: skip
        self.task = task.add(qf.LineEdit())
        self.task.setPlaceholderText(
            "Aufgabe, z. B. „Funktion add korrigieren, test_calc muss grün werden“"
        )
        self.task_files = qf.LineEdit()
        self.task_files.setPlaceholderText(
            "Dateien, durch Komma getrennt (z. B. src/a.py, tests/test_a.py)"
        )
        task.row(self.task_files, self._btn("local", "Delegieren", FIF.SEND, self.do_delegate,
                                            primary=True, project=True))  # fmt: skip
        review = page.card("Lokales Vor-Review")
        review.text("Prüft den aktuellen Diff gegen die Akzeptanzkriterien der Phase. Nur ein "
                    "Vorfilter – Funde vor einem Fix selbst prüfen.")  # fmt: skip
        review.row(self._btn("local", "Review starten", FIF.SEARCH, self.do_review, project=True),
                   stretch=True)  # fmt: skip
        settings = page.card("Modell-Einstellungen")
        self.setting_boxes["Lokal"] = QVBoxLayout()
        settings.box.addLayout(self.setting_boxes["Lokal"])
        settings.row(self._btn("local", "Für alle Projekte speichern", FIF.SAVE,
                               lambda: self.do_save_settings("Lokal", "global"), primary=True),
                     stretch=True)  # fmt: skip

    def _phase(self) -> None:
        page = self.pages["phase"] = Page("phase", "Phase und Qualität")
        phase = page.card()
        self.phase_labels.append(phase.add(qf.SubtitleLabel()))
        self.plan_labels.append(phase.text())
        self.phase_name = qf.LineEdit()
        self.phase_name.setPlaceholderText("Neue Phase, z. B. „Phase 10 – Export“")
        phase.row(
            self.phase_name,
            self._btn("phase", "Phase setzen", FIF.FLAG, self.do_set_phase, project=True),
            self._btn("phase", "PLAN.md bestätigen", FIF.CERTIFICATE, self.do_confirm_plan,
                      project=True),
        )  # fmt: skip
        gate = page.card("Phase-Gate")
        self.gate_labels.append(gate.text(caption=False))
        gate.text("Erst Linter und Tests, dann – nur bei relevantem Diff – Freigabe fürs Review. "
                  "„Nur Build“ prüft ausschließlich Linter und Tests.")  # fmt: skip
        gate.row(
            self._btn("phase", "Gate prüfen", FIF.ACCEPT, self.do_gate, primary=True, project=True),
            self._btn("phase", "Nur Build", FIF.CODE, lambda: self.do_gate(True), project=True),
            self._btn("phase", "Lokales Review", FIF.SEARCH, self.do_review, project=True),
            stretch=True,
        )
        blockers = page.card("Blocker")
        self.blocker_labels.append(blockers.text())
        self.blockers_box = QVBoxLayout()
        blockers.box.addLayout(self.blockers_box)
        self.blocker_text = qf.LineEdit()
        self.blocker_text.setPlaceholderText("Blocker von Hand eintragen")
        blockers.row(
            self.blocker_text,
            self._btn("phase", "Eintragen", FIF.ADD, self.do_add_blocker, project=True),
            self._btn("phase", "LoopGuard zurücksetzen", FIF.SYNC, self.do_reset_loops),
        )
        steps = page.card("Letzte Schritte")
        self.steps_label = steps.text()
        self.step_text = qf.LineEdit()
        self.step_text.setPlaceholderText("Erledigten Schritt notieren")
        steps.row(
            self.step_text, self._btn("phase", "Notieren", FIF.EDIT, self.do_add_step, project=True)
        )

    def _tools(self) -> None:
        page = self.pages["tools"] = Page("tools", "Werkzeuge")
        handoff = page.card("Übergabe für eine neue Session")
        self.handoff_label = handoff.text()
        self.goal, self.next_step = qf.LineEdit(), qf.LineEdit()
        self.goal.setPlaceholderText("Ziel (optional)")
        self.next_step.setPlaceholderText("Nächster Schritt (optional)")
        handoff.add(self.goal)
        handoff.row(
            self.next_step,
            self._btn(
                "tools",
                "Erzeugen und kopieren",
                FIF.COPY,
                lambda: self.do_rollover(True),
                primary=True,
            ),
        )
        trim = page.card("Log kürzen")
        trim.text("Langes Log einfügen – Heimdall behält Kopf, Ende und die Fehlerstellen. Das "
                  "Ergebnis landet in der Zwischenablage.")  # fmt: skip
        self.log_text = trim.add(qf.PlainTextEdit())
        self.log_text.setPlaceholderText("Log hier einfügen")
        self.log_text.setFixedHeight(140)
        self.smart = qf.CheckBox("Mit Ollama verdichten")
        trim.row(self.smart, stretch=True).addWidget(
            self._btn("tools", "Kürzen und kopieren", FIF.CUT, self.do_trim)
        )
        check = page.card("Sub-Agent-Rückgabe prüfen")
        check.text("Prüft den Rückgabevertrag (STATUS, FILES, DELTA, BLOCKER) und liefert die "
                   "gekürzte Fassung.")  # fmt: skip
        self.handoff_text = check.add(qf.PlainTextEdit())
        self.handoff_text.setPlaceholderText("STATUS: done\nFILES: …\nDELTA: …")
        self.handoff_text.setFixedHeight(110)
        check.row(self._btn("tools", "Prüfen", FIF.ACCEPT, self.do_check_handoff), stretch=True)
        reports = page.card("Berichte")
        reports.row(
            self._btn("tools", "Auswertung (7 Tage)", FIF.PIE_SINGLE, self.do_evaluation,
                      primary=True),
            self._btn("tools", "Gesamtstatus", FIF.INFO, self.do_status),
            self._btn("tools", "Bilanz und Statistik", FIF.LIBRARY, self.do_stats),
            stretch=True,
        )  # fmt: skip

    def _activity_page(self) -> None:
        page = self.pages["activity"] = Page("activity", "Aktivität")
        card = page.card()
        card.row(qf.CaptionLabel("Ergebnisse aller Aktionen, das neueste oben."),
                 stretch=True).addWidget(
            self._btn("activity", "Leeren", FIF.DELETE, self.clear_activity))  # fmt: skip
        self.activity_view = card.add(qf.TextBrowser())
        self.activity_view.setMinimumHeight(520)

    def _settings(self) -> None:
        page = self.pages["settings"] = Page("settings", "Einstellungen")
        project = page.card("Projekt")
        self.settings_path = project.text()
        project.text("Eingerichtet: eigenes .heimdall/ mit Gate, STATE.md, Blockern und "
                     "Delegation. Globaler Modus: nur Budget, Kontext und Routing – nichts wird "
                     "im Ordner abgelegt.")  # fmt: skip
        self.setup_button = self._btn("settings", "Projekt einrichten", FIF.ADD,
                                      self.open_setup_dialog, primary=True)  # fmt: skip
        project.row(
            self._btn("settings", "Projekt wechseln", FIF.FOLDER, self.open_project_dialog),
            self.setup_button,
            self._btn("settings", "Config anlegen", FIF.DOCUMENT, self.open_init_dialog),
            stretch=True,
        )
        values = page.card("Werte")
        scope = qf.SegmentedWidget()
        scope.addItem("global", "Alle Projekte", onClick=lambda: self._set_scope("global"))
        scope.addItem("project", "Nur dieses Projekt", onClick=lambda: self._set_scope("project"))
        scope.setCurrentItem("global")
        self.scope_switch = scope
        self.settings_scope: Scope = "global"
        values.row(qf.BodyLabel("Speichern für"), scope, stretch=True)
        values.text(
            "Rechte Spalte: woher der wirksame Wert stammt (Standard < global < "
            "pyproject.toml < Projekt). Leeres Feld = Standard. Kommentare in der Datei "
            "bleiben erhalten, die alte Fassung liegt als config.toml.bak daneben."
        )
        self.setting_boxes[""] = QVBoxLayout()
        values.box.addLayout(self.setting_boxes[""])
        values.row(
            self._btn("settings", "Verwerfen", FIF.CANCEL, lambda: self.load_settings(force=True)),
            self._btn("settings", "Speichern", FIF.SAVE,
                      lambda: self.do_save_settings("", self.settings_scope), primary=True),
            stretch=True,
        )  # fmt: skip
        look = page.card("Darstellung")
        theme_switch = qf.SegmentedWidget()
        for key, label in (("auto", "Wie Windows"), ("dark", "Dunkel"), ("light", "Hell")):
            theme_switch.addItem(key, label, onClick=lambda _=False, k=key: self._set_theme(k))
        theme_switch.setCurrentItem(projects.theme())
        look.row(qf.BodyLabel("Farbschema"), theme_switch, stretch=True)
        updates = page.card("Updates")
        self.update_label = updates.text(f"Heimdall {__version__}", caption=False)
        updates.text("„Jetzt aktualisieren“ schließt Heimdall, holt den neuen Stand (git pull + "
                     "uv sync bzw. uv tool install) und startet von selbst neu. Geprüft wird nur "
                     "bei GitHub – es verlassen keine Projektdaten die Maschine.")  # fmt: skip
        self.auto_update = qf.CheckBox("Beim Start nach Updates suchen")
        self.auto_update.setChecked(projects.update_check())
        self.auto_update.toggled.connect(projects.set_update_check)
        self.update_button = self._btn("settings", "Jetzt aktualisieren", FIF.DOWNLOAD,
                                       self.confirm_update, primary=True)  # fmt: skip
        self.update_button.setEnabled(False)
        updates.row(
            self._btn("settings", "Nach Updates suchen", FIF.SYNC, self.do_check_update),
            self.update_button,
            self.auto_update,
            stretch=True,
        )
        integ = page.card("Integration")
        integ.row(
            self._btn("settings", "In Claude Desktop eintragen", FIF.APPLICATION, self.do_desktop),
            self._btn("settings", "Desktop-Verknüpfung", FIF.LINK, self.do_shortcut),
            self._btn("settings", "Diagnose", FIF.HEART, self.do_doctor),
            stretch=True,
        )

    def _build_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(icon(), self)
        tray.setToolTip("Heimdall")
        menu = QMenu()
        for text, slot in (
            ("Öffnen", self.show_full),
            ("Als Monitor", lambda: self.set_compact(True)),
            ("Gate prüfen", self.do_gate),
            ("Übergabe kopieren", self.do_rollover),
        ):
            action = QAction(text, menu)
            action.triggered.connect(lambda _=False, s=slot: s())
            menu.addAction(action)
        menu.addSeparator()
        quit_action = QAction("Beenden", menu)
        quit_action.triggered.connect(self.quit_app)
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: (
                self.show_full() if reason == QSystemTrayIcon.ActivationReason.Trigger else None
            )
        )
        tray.show()
        self._tray_menu = menu
        return tray

    # --- Navigation und Fenster ---------------------------------------------------------

    def go(self, key: str) -> None:
        self.switchTo(self.pages[key])
        if key in ("budget", "local", "settings"):
            self.load_settings()

    @property
    def page(self) -> str:
        return str(self.stackedWidget.currentWidget().objectName())

    def show_full(self) -> None:
        self.set_compact(False)

    def set_compact(self, compact: bool, *, save: bool = True) -> None:
        if compact:
            self.hide()
            self.monitor.dock()
        else:
            self.monitor.hide()
            self.showNormal()
            self.raise_()
            self.activateWindow()
        if save:
            projects.set_compact(compact)

    def closeEvent(self, event: Any) -> None:  # noqa: N802 (Qt-Name)
        if self.tray is not None and not self._quitting:
            event.ignore()  # weiter im Infobereich, damit Benachrichtigungen ankommen
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage("Heimdall läuft weiter",
                                      "Im Infobereich der Taskleiste – Beenden über das Menü.",
                                      icon(), 4000)  # fmt: skip
            return
        self.timer.stop()
        self._quitting = True
        self.monitor.close()
        super().closeEvent(event)
        QApplication.quit()  # ohne Infobereich endet die App mit dem Fenster

    def quit_app(self) -> None:
        self._quitting = True
        if self.tray is not None:
            self.tray.hide()
        self.close()
        QApplication.quit()

    def _set_theme(self, key: str) -> None:
        projects.set_theme(key)
        apply_theme(key)
        self.chart.update()

    def _set_scope(self, scope: Scope) -> None:
        if scope == "project" and not (self.snapshot and self.snapshot.managed):
            self.scope_switch.setCurrentItem("global")
            self.notify("Einstellungen", "Projektwerte gibt es erst nach dem Einrichten", False)
            return
        self.settings_scope = scope

    # --- Live-Daten ---------------------------------------------------------------------

    def refresh(self) -> None:
        if self._refreshing or self.adapter.root is None:
            return
        self._refreshing = True
        generation = self._generation
        self.runner.submit(self.adapter.snapshot, lambda s, e: self._apply(s, e, generation))

    def _apply(self, snap: DashboardSnapshot | None, error: Exception | None, gen: int) -> None:
        self._refreshing = False
        if error is not None or snap is None:
            return  # z. B. DB kurz gesperrt: der nächste Takt versucht es erneut
        if gen != self._generation:
            self.refresh()  # vor einer Aktion begonnen: veraltet
            return
        old, self.snapshot = self.snapshot, snap
        self._notify_changes(old, snap)
        name = Path(snap.project).name
        self.setWindowTitle(f"Heimdall – {name}")
        self.project_name.setText(name)
        self.project_path.setText(snap.project)
        self.mode_tag.setText("eingerichtet" if snap.managed else "globaler Modus")
        self.level_tag.setText(theme.BUDGET_TEXT[snap.effective_status])
        self.level_tag.setStyleSheet(_pill(theme.LEVEL[snap.effective_status]))
        self.banner.setVisible(not snap.managed)
        self.setup_button.setEnabled(not snap.managed)
        for button in self._project_only:
            button.setEnabled(snap.managed)
        for key, card in self.gauges.items():
            card.show_gauge(getattr(snap, key))
        self.monitor.show_snapshot(snap)
        agents = snap.max_agents
        agent = f"Sub-Agents parallel: höchstens {agents}" + (" – pausieren" if not agents else "")
        if snap.rollover_advised:
            agent += " · Rollover empfohlen"
        _set_all(self.burn_labels, snap.burn_rate)
        _set_all(self.agent_labels, agent)
        self.chart.set_values(snap.hours)
        _set_all(self.routing_labels, routing_text(snap))
        for key in ("overview", "local"):
            self.buttons[f"{key}:modes"].setCurrentItem(snap.routing_mode)
        self.savings_label.setText(
            f"Gespart: ~{format_tokens(snap.tokens_saved_trim)} Tokens durch gekürzte Logs, "
            f"~{format_tokens(snap.tokens_saved_local)} durch lokale Arbeit"
        )
        self.buttons["local:Fehlende Modelle laden"].setEnabled(snap.can_pull)
        _set_all(self.phase_labels, snap.phase if snap.phase != "–" else "Keine Phase gesetzt")
        _set_all(self.plan_labels, f"PLAN.md: {snap.plan_state}")
        _set_all(self.gate_labels, f"Letztes Gate: {snap.last_gate}")
        blockers = f"{len(snap.blockers)} offene Blocker" if snap.blockers else "Keine Blocker"
        _set_all(self.blocker_labels, f"{blockers} · {snap.loops_caught} Loops abgefangen")
        steps = [f"{local_label(s.ts)}  {s.text}" for s in reversed(snap.steps[-6:])]
        self.steps_label.setText("\n".join(steps) or "Noch keine Schritte notiert")
        self.handoff_label.setText(
            f"Schreibt {snap.handoff} und kopiert den Text in die Zwischenablage. Ohne Angaben "
            "kommen Ziel und nächster Schritt aus STATE.md."
        )
        self.settings_path.setText(
            f"{snap.project} – {'eingerichtet' if snap.managed else 'globaler Modus'}"
        )
        if old is None or old.roles != snap.roles:
            self._show_roles(snap)
        if old is None or old.blockers != snap.blockers:
            self._show_blockers(snap)
        if old is None or (old.project, old.managed) != (snap.project, snap.managed):
            if not snap.managed:
                self.scope_switch.setCurrentItem("global")
                self.settings_scope = "global"
            self.load_settings(force=True)

    def _notify_changes(self, old: DashboardSnapshot | None, snap: DashboardSnapshot) -> None:
        """Windows-Benachrichtigung bei schlechterer Ampel, Rollover-Hinweis und neuem Blocker."""
        if self.tray is None or old is None or old.project != snap.project:
            return
        rank = {"green": 0, "yellow": 1, "red": 2}
        if rank[snap.effective_status] > rank[old.effective_status]:
            self.tray.showMessage(theme.BUDGET_TEXT[snap.effective_status], snap.agents, icon())
        if snap.rollover_advised and not old.rollover_advised:
            self.tray.showMessage("Rollover empfohlen", snap.context.text, icon())
        new = {b.id for b in snap.blockers} - {b.id for b in old.blockers}
        for blocker in snap.blockers:
            if blocker.id in new:
                self.tray.showMessage("Neuer Blocker", blocker.text[:200], icon())

    def _show_roles(self, snap: DashboardSnapshot) -> None:
        _clear(self.roles_box)
        for role in snap.roles:
            text, level = MODEL_STATE[role.status]
            row = QHBoxLayout()
            dot = qf.BodyLabel("●")
            dot.setStyleSheet(f"color:{theme.LEVEL[level]}")
            row.addWidget(dot)
            row.addWidget(qf.BodyLabel(f"{ROLE_TEXT.get(role.role, role.role)}: {role.model}"), 1)
            row.addWidget(qf.CaptionLabel(text))
            self.roles_box.addLayout(row)

    def _show_blockers(self, snap: DashboardSnapshot) -> None:
        _clear(self.blockers_box)
        self.blocker_rows: list[tuple[int, Any]] = []
        for blocker in snap.blockers:
            row = QHBoxLayout()
            label = _wrap(qf.BodyLabel(f"#{blocker.id}  {textwrap.shorten(blocker.text, 160)}"))
            label.setStyleSheet(f"color:{theme.LEVEL['red']}")
            button = qf.PushButton(FIF.ACCEPT, "Behoben")
            button.clicked.connect(lambda _=False, b=blocker.id: self.do_resolve(b))
            row.addWidget(label, 1)
            row.addWidget(button)
            self.blockers_box.addLayout(row)
            self.blocker_rows.append((blocker.id, button))

    # --- Einstellungen ------------------------------------------------------------------

    def load_settings(self, *, force: bool = False) -> None:
        root = str(self.adapter.root)
        if self.adapter.root is None or (not force and self._settings_for == root):
            return
        self._settings_for = root
        self.runner.submit(self.adapter.settings_values, self._fill_settings)

    def _fill_settings(self, values: list[SettingValue] | None, error: Exception | None) -> None:
        if error is not None or values is None:
            self.log("Einstellungen", str(error), False)
            return
        managed = bool(self.snapshot and self.snapshot.managed)
        self.setting_rows: dict[str, list[SettingRow]] = {}
        for group, box in self.setting_boxes.items():
            _clear(box)
            rows: list[SettingRow] = []
            heading = ""
            for value in values:
                setting = value.setting
                if group and setting.group != group:
                    continue
                if not group and setting.project_only and not managed:
                    continue
                if not group and setting.group != heading:
                    heading = setting.group
                    box.addWidget(qf.StrongBodyLabel(heading))
                row = SettingRow(value)
                rows.append(row)
                box.addWidget(row)
            self.setting_rows[group] = rows

    def do_save_settings(self, group: str, scope: Scope) -> None:
        raw = {r.key: r.field.text() for r in self.setting_rows.get(group, []) if r.changed}
        if not raw:
            self.notify("Einstellungen", "Keine Änderung – erst Felder bearbeiten", True)
            return
        self.run_action("Einstellungen", lambda: self.adapter.save_settings(scope, raw),
                        lambda _: self.load_settings(force=True))  # fmt: skip

    # --- Aktionen -----------------------------------------------------------------------

    def run_action(
        self,
        title: str,
        action: Callable[[], str],
        on_success: Callable[[str], None] | None = None,
    ) -> None:
        """Genau eine Aktion zur Zeit im Hintergrund; Ergebnis als Meldung und im Protokoll."""
        if self.busy:
            self.notify(title, f"Bitte warten – „{self.busy}“ läuft noch", False)
            return
        self.busy = title
        self.setWindowTitle(f"{self.windowTitle()} – {title} läuft …")

        def done(text: str | None, error: Exception | None) -> None:
            self.busy = ""
            self._generation += 1
            ok = error is None
            message = (text or "") if ok else (str(error) or type(error).__name__)
            self.log(title, message, ok)
            if ok and on_success:
                on_success(message)
            self.refresh()

        self.runner.submit(action, done)

    def notify(self, title: str, text: str, ok: bool) -> None:
        first = text.strip().splitlines()[0] if text.strip() else ("fertig" if ok else "Fehler")
        bar = qf.InfoBar.success if ok else qf.InfoBar.error
        if not self.isVisible() and not self.monitor.isVisible():
            if self.tray is not None:  # im Infobereich: Meldung über Windows statt unsichtbar
                self.tray.showMessage(title, first[:200], icon())
            return
        target = self if self.isVisible() else self.monitor
        if self._bar is not None:  # nur die neueste Meldung zeigen, nicht stapeln
            with contextlib.suppress(RuntimeError):
                self._bar.close()
        self._bar = bar(
            title,
            textwrap.shorten(first, 140, placeholder=" …"),
            duration=3500 if ok else 8000,
            position=qf.InfoBarPosition.TOP_RIGHT,
            parent=target,
        )

    def log(self, title: str, text: str, ok: bool) -> None:
        self.notify(title, text, ok)
        mark = "OK" if ok else "FEHLER"
        color = theme.LEVEL["green" if ok else "red"]
        stamp = datetime.now().strftime("%H:%M:%S")
        body = html.escape(text.strip()).replace("\n", "<br>")
        self.activity.insert(
            0,
            f"<p><b style='color:{color}'>{mark}</b> <b>{stamp} {html.escape(title)}</b><br>"
            f"<span style='font-family:Consolas,monospace'>{body}</span></p>",
        )
        del self.activity[MAX_ACTIVITY:]
        self.activity_view.setHtml("".join(self.activity))

    def clear_activity(self) -> None:
        self.activity.clear()
        self.activity_view.clear()

    def _copy(self, what: str) -> Callable[[str], None]:
        def copied(text: str) -> None:
            QGuiApplication.clipboard().setText(text)
            self.notify(what, "In die Zwischenablage kopiert", True)

        return copied

    def _clear(self, *fields: Any) -> Callable[[str], None]:
        def clear(_: str) -> None:
            for field in fields:
                field.clear()

        return clear

    def do_mode(self, mode: RoutingMode) -> None:
        if self.snapshot is not None and mode != self.snapshot.routing_mode:
            self.run_action("Routing", lambda: self.adapter.set_mode(mode))

    def do_gate(self, build_only: bool = False) -> None:
        title = "Build-Gate" if build_only else "Gate"
        self.run_action(title, lambda: self.adapter.gate(build_only=build_only))

    def do_review(self) -> None:
        self.run_action("Lokales Review", self.adapter.review)

    def do_resolve(self, blocker_id: int) -> None:
        self.run_action("Blocker", lambda: self.adapter.resolve_blocker(blocker_id))

    def do_rollover(self, with_fields: bool = False) -> None:
        goal = self.goal.text() if with_fields else ""
        nxt = self.next_step.text() if with_fields else ""
        self.run_action(
            "Übergabe", lambda: self.adapter.rollover(goal, nxt), self._copy("Übergabe")
        )

    def do_doctor(self) -> None:
        self.run_action("Diagnose", self.adapter.doctor_and_update)

    # --- Updates ------------------------------------------------------------------------

    def do_check_update(self, quiet: bool = False) -> None:
        if quiet:  # Start-Prüfung: still im Hintergrund, nur bei Fund eine Meldung
            self.runner.submit(self.adapter.check_update, self._show_update)
            return
        found: list[updater.UpdateInfo] = []

        def check() -> str:
            found.append(self.adapter.check_update())
            hint = self.adapter.plugin_hint()  # Plugin-Kopie wird nicht mit aktualisiert
            return found[0].text + (f"\n{hint}" if hint else "")

        self.run_action("Updates", check, lambda _: self._show_update(found[0], None))

    def _show_update(self, info: updater.UpdateInfo | None, error: Exception | None) -> None:
        if error is not None or info is None:
            return
        self.update_info = info
        self.update_label.setText(info.text)
        self.update_button.setEnabled(info.available)
        if not info.available or self.update_bar is not None:
            return
        target = self if self.isVisible() else self.monitor
        bar = qf.InfoBar(qf.InfoBarIcon.INFORMATION, "Update verfügbar", info.text, duration=-1,
                         position=qf.InfoBarPosition.BOTTOM_RIGHT, parent=target)  # fmt: skip
        button = qf.PrimaryPushButton(FIF.DOWNLOAD, "Jetzt aktualisieren")
        button.clicked.connect(lambda _=False: self.confirm_update())
        bar.addWidget(button)
        bar.show()  # erst jetzt: die Breite muss den Knopf schon enthalten
        bar.closedSignal.connect(lambda: setattr(self, "update_bar", None))
        self.update_bar = bar
        if self.tray is not None:
            self.tray.showMessage("Heimdall-Update verfügbar", info.text, icon())

    def confirm_update(self) -> None:
        info = self.update_info
        if info is None or not info.available:
            self.notify("Updates", "Kein Update bekannt – erst „Nach Updates suchen“", False)
            return
        self.ask("Jetzt aktualisieren?",
                 f"{info.text}. Heimdall schließt sich, aktualisiert sich (etwa eine Minute) und "
                 "startet danach von selbst neu. Laufende Claude-Code-Sessions sind nicht "
                 "betroffen.", "Aktualisieren", lambda _f, _c: self._run_update(info))  # fmt: skip

    def _run_update(self, info: updater.UpdateInfo) -> None:
        try:
            self.adapter.start_update(info)
        except (OSError, ValueError) as exc:
            self.log("Update", str(exc), False)
            return
        self.quit_app()

    def _report_last_update(self) -> None:
        result = updater.take_result()
        if result is None:
            return
        ok = result.get("ok") is True
        log = str(result.get("log", ""))
        text = (f"Aktualisiert von {result.get('from')} auf {__version__}" if ok
                else "Update fehlgeschlagen – Details unter Aktivität")  # fmt: skip
        if not ok and any(m in log for m in LOCKED):
            text += (". Eine Datei war gesperrt: Claude Desktop (MCP-Server) und laufende "
                     "Heimdall-Fenster schließen, dann erneut aktualisieren")  # fmt: skip
        self.log("Update", f"{text}\n\n{log}", ok)
        if ok:
            self.runner.submit(self.adapter.plugin_hint, self._show_plugin_hint)

    def _show_plugin_hint(self, hint: str | None, error: Exception | None) -> None:
        if error is None and hint:
            self.log("Claude-Code-Plugin", hint, False)

    def do_calibrate(self) -> None:
        values = (self.used_5h.text(), self.used_week.text())
        self.run_action("Abgleich", lambda: self.adapter.set_budget(*values),
                        self._clear(self.used_5h, self.used_week))  # fmt: skip

    def do_clear_calibration(self) -> None:
        self.run_action("Abgleich", self.adapter.clear_budget)

    def do_delegate(self) -> None:
        values = (self.task.text(), self.task_files.text())
        self.run_action("Delegation", lambda: self.adapter.delegate(*values))

    def do_set_phase(self) -> None:
        name = self.phase_name.text()
        self.run_action("Phase", lambda: self.adapter.set_phase(name), self._clear(self.phase_name))

    def do_add_step(self) -> None:
        text = self.step_text.text()
        self.run_action("Schritt", lambda: self.adapter.add_step(text), self._clear(self.step_text))

    def do_add_blocker(self) -> None:
        text = self.blocker_text.text()
        self.run_action("Blocker", lambda: self.adapter.add_blocker(text),
                        self._clear(self.blocker_text))  # fmt: skip

    def do_reset_loops(self) -> None:
        self.run_action("LoopGuard", self.adapter.reset_loops)

    def do_confirm_plan(self) -> None:
        self.ask("PLAN.md bestätigen?",
                 "Der aktuelle Inhalt gilt danach als abgestimmter Plan (neuer Lock-Hash). "
                 "Nur bestätigen, wenn du die Änderungen gelesen hast.", "Bestätigen",
                 lambda _f, _c: self.run_action("Plan", self.adapter.confirm_plan))  # fmt: skip

    def do_trim(self) -> None:
        text, smart = self.log_text.toPlainText(), self.smart.isChecked()
        self.run_action("Log kürzen", lambda: self.adapter.trim(text, smart=smart),
                        self._copy("Gekürztes Log"))  # fmt: skip

    def do_check_handoff(self) -> None:
        text = self.handoff_text.toPlainText()
        self.run_action("Rückgabe prüfen", lambda: self.adapter.check_handoff(text))

    def do_evaluation(self) -> None:
        self.run_action("Auswertung", self.adapter.evaluation, lambda _: self.go("activity"))

    def do_status(self) -> None:
        self.run_action("Gesamtstatus", self.adapter.status_text, lambda _: self.go("activity"))

    def do_stats(self) -> None:
        self.run_action("Bilanz", self.adapter.stats, lambda _: self.go("activity"))

    def do_desktop(self) -> None:
        self.run_action("Claude Desktop", self.adapter.install_desktop)

    def do_shortcut(self) -> None:
        self.run_action("Verknüpfung", self.adapter.create_shortcut)

    def do_recheck_models(self) -> None:
        self.run_action("Modelle", self.adapter.recheck_models)

    def do_pull(self) -> None:
        if self.snapshot is None:
            return
        missing = sorted({r.model for r in self.snapshot.roles if r.status == "MISSING"})
        self.ask("Modelle herunterladen?",
                 f"{', '.join(missing)} – mehrere GB Download über Ollama.", "Herunterladen",
                 lambda _f, _c: self.run_action("Download", self.adapter.pull_models))  # fmt: skip

    # --- Dialoge ------------------------------------------------------------------------

    def ask(self, title: str, text: str, confirm: str,
            on_confirm: Callable[[list[str], list[bool]], None], **kw: Any) -> None:  # fmt: skip
        if self.busy:
            self.notify(title, f"Bitte warten – „{self.busy}“ läuft noch", False)
            return
        self.dialog = Dialog(self if self.isVisible() else self.monitor, title, text, confirm,
                             on_confirm, **kw)  # fmt: skip
        self.dialog.open()

    def open_setup_dialog(self) -> None:
        def setup(_: list[str], checks: list[bool]) -> None:
            rules, hooks = checks
            self.run_action("Einrichten",
                            lambda: self.adapter.setup_project(rules=rules,
                                                               hooks=hooks))  # fmt: skip

        path = self.snapshot.project if self.snapshot else "diesem Ordner"
        self.ask("Projekt einrichten",
                 f"Legt in {path} den Ordner .heimdall/ (in .gitignore) und STATE.md an. Danach "
                 "laufen hier Phase-Gate, Blocker, Delegation und Review.", "Einrichten", setup,
                 checks=[("Heimdall-Regeln in CLAUDE.md ergänzen", True),
                         ("Hooks ins Projekt schreiben (nur ohne globales Plugin)",
                          False)])  # fmt: skip

    def open_init_dialog(self) -> None:
        def write(global_: bool) -> None:
            self.run_action("Config", lambda: self.adapter.init_config(global_=global_),
                            lambda _: self.load_settings(force=True))  # fmt: skip

        choices = [("Global: ~/.heimdall/config.toml", lambda: write(True))]
        if self.snapshot and self.snapshot.managed:
            choices.append(("Nur dieses Projekt: .heimdall/config.toml", lambda: write(False)))
        self.ask("Kommentierte Config anlegen",
                 "Schreibt alle Optionen als Kommentar mit Standardwert und erkennt ein passendes "
                 "lokales Ollama-Modell. Eine vorhandene Datei bleibt erhalten.", "Schließen",
                 lambda _f, _c: None, choices=choices)  # fmt: skip

    def open_project_dialog(self) -> None:
        def switch(path: str) -> None:
            self.run_action("Projektwechsel", lambda: self.adapter.switch_project(path),
                            lambda _: self.load_settings(force=True))  # fmt: skip

        self.ask("Projekt wechseln",
                 "Bekanntes Projekt wählen oder einen Ordner angeben. Nicht eingerichtete Ordner "
                 "laufen im globalen Modus – dort wird nichts abgelegt.", "Öffnen",
                 lambda fields, _c: switch(fields[0]), fields=["Ordnerpfad"], browse=True,
                 choices=[(str(p), lambda p=p: switch(str(p)))
                          for p in self.adapter.other_projects()])  # fmt: skip


# --- Monitor ------------------------------------------------------------------------------


class Monitor(QWidget):
    """Schmales Fenster am rechten Bildschirmrand, bleibt über anderen Fenstern."""

    def __init__(self, main: HeimdallWindow) -> None:
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.main = main
        self.setWindowTitle("Heimdall – Monitor")
        self.setWindowIcon(icon())
        self.setFixedWidth(370)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        head = QHBoxLayout()
        self.name = qf.StrongBodyLabel("Heimdall")
        head.addWidget(self.name, 1)
        self.level = qf.PillPushButton("–")
        self.level.setCheckable(False)
        head.addWidget(self.level)
        expand = qf.TransparentToolButton(FIF.FULL_SCREEN)
        expand.setToolTip("Kommandozentrale öffnen")
        expand.clicked.connect(lambda _=False: main.set_compact(False))
        head.addWidget(expand)
        layout.addLayout(head)
        names = (("five_hour", "5 h"), ("weekly", "Woche"), ("context", "Kontext"))
        self.gauges = {k: GaugeCard(t, ring=72, compact=True) for k, t in names}
        for card in self.gauges.values():
            layout.addWidget(card)
        self.modes = qf.SegmentedWidget()
        for mode, label in MODES:
            self.modes.addItem(mode, label, onClick=lambda _=False, m=mode: main.do_mode(m))
        layout.addWidget(self.modes)
        self.phase = _wrap(qf.BodyLabel())
        self.gate = _wrap(qf.CaptionLabel())
        self.blockers = _wrap(qf.CaptionLabel())
        for widget in (self.phase, self.gate, self.blockers):
            layout.addWidget(widget)
        layout.addStretch(1)
        row = QHBoxLayout()
        self.gate_button = qf.PushButton(FIF.ACCEPT, "Gate")
        self.gate_button.clicked.connect(lambda _=False: main.do_gate())
        handoff = qf.PushButton(FIF.COPY, "Übergabe kopieren")
        handoff.clicked.connect(lambda _=False: main.do_rollover())
        row.addWidget(self.gate_button)
        row.addWidget(handoff)
        layout.addLayout(row)
        self.apply_theme()

    def closeEvent(self, event: Any) -> None:  # noqa: N802 (Qt-Name)
        if not self.main._quitting:  # Monitor schließen = zurück zur Kommandozentrale
            event.ignore()
            self.main.set_compact(False)
            return
        super().closeEvent(event)

    def apply_theme(self) -> None:
        self.setStyleSheet(f"Monitor{{background:{'#202020' if qf.isDarkTheme() else '#F3F3F3'}}}")

    def dock(self) -> None:
        screen = QGuiApplication.primaryScreen().availableGeometry()
        height = min(700, screen.height() - 24)
        self.resize(self.width(), height)
        self.move(screen.right() - self.width() - 12, screen.top() + 12)
        self.apply_theme()
        self.show()
        self.raise_()

    def show_snapshot(self, snap: DashboardSnapshot) -> None:
        self.name.setText(Path(snap.project).name)
        self.level.setText(theme.BUDGET_TEXT[snap.effective_status])
        self.level.setStyleSheet(_pill(theme.LEVEL[snap.effective_status]))
        for key, card in self.gauges.items():
            card.show_gauge(getattr(snap, key))
        self.modes.setCurrentItem(snap.routing_mode)
        self.phase.setText(snap.phase if snap.phase != "–" else "Keine Phase gesetzt")
        self.gate.setText(f"Letztes Gate: {snap.last_gate}")
        count = len(snap.blockers)
        self.blockers.setText(f"{count} offene Blocker" if count else "Keine Blocker")
        self.blockers.setStyleSheet(f"color:{theme.LEVEL['red']}" if count else "")
        self.gate_button.setEnabled(snap.managed)


# --- Hilfen -------------------------------------------------------------------------------


def routing_text(snap: DashboardSnapshot) -> str:
    target = "lokal" if snap.routing.target == "local" else "in der Cloud"
    text = f"Läuft {target} ({snap.routing.reason})"
    if snap.routing_mode == "local_only" and snap.routing.target != "local":
        text = f"Lokal gewählt, läuft aber in der Cloud: {snap.routing.reason}"
    if snap.cooldown_s:
        text += f" · Ollama-Pause noch {snap.cooldown_s} s"
    return text


def _pill(color: str) -> str:
    r, g, b = (int(color[i : i + 2], 16) for i in (1, 3, 5))  # Qt liest #RRGGBBAA falsch
    return (f"PillPushButton{{background:rgba({r},{g},{b},50);border:1px solid {color};"
            f"border-radius:13px;padding:2px 12px;font-weight:600}}")  # fmt: skip


def _set_all(labels: list[Any], text: str) -> None:
    for label in labels:
        label.setText(text)


def _clear(layout: Any) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item.widget() is not None:
            item.widget().deleteLater()
        elif item.layout() is not None:
            _clear(item.layout())


def apply_theme(key: str) -> None:
    qf.setTheme({"dark": qf.Theme.DARK, "light": qf.Theme.LIGHT}.get(key, qf.Theme.AUTO))


def create_app() -> QApplication:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    assert isinstance(app, QApplication)
    app.setApplicationName("Heimdall")
    app.setWindowIcon(icon())
    app.setQuitOnLastWindowClosed(False)  # Fenster schließen = weiter im Infobereich
    font = QFont("Segoe UI Variable Text" if sys.platform == "win32" else app.font().family())
    font.setPointSizeF(10)
    app.setFont(font)
    apply_theme(projects.theme())
    color = theme.ACCENT
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            from qframelesswindow.utils import getSystemAccentColor

            accent = getSystemAccentColor()
            color = accent.name() if accent.isValid() else color
    qf.setThemeColor(color)
    return app


def run_app(adapter: StateAdapter) -> None:
    app = create_app()
    window = HeimdallWindow(adapter, check_updates=projects.update_check())
    if projects.compact():
        window.set_compact(True, save=False)
    else:
        window.show()
    app.exec()
