"""Dashboard und angedockter Monitor: reine Darstellung, Logik liegt im `StateAdapter`.

Alle Lese- und Schreibzugriffe laufen in Hintergrund-Threads; Widgets werden nur im
Kivy-Hauptthread angefasst. Beide Ansichten lesen dieselben App-Properties.
"""

import os
import sys
import textwrap
import threading
from collections.abc import Callable, Sequence
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import Any

os.environ.setdefault("KIVY_NO_ARGS", "1")  # sonst wertet Kivy die Heimdall-Argumente aus
os.environ.setdefault("KIVY_LOG_MODE", "PYTHON")

from kivy.animation import Animation
from kivy.clock import Clock, mainthread
from kivy.core.clipboard import Clipboard
from kivy.core.text import LabelBase
from kivy.core.window import Window
from kivy.factory import Factory
from kivy.lang import Builder
from kivy.metrics import dp
from kivy.properties import (
    BooleanProperty,
    ColorProperty,
    NumericProperty,
    ObjectProperty,
    StringProperty,
)
from kivy.uix.behaviors import ButtonBehavior
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.modalview import ModalView
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget
from kivymd.app import MDApp

from heimdall.gui import projects, theme
from heimdall.gui.state_adapter import DashboardSnapshot, Gauge, StateAdapter
from heimdall.models import RoutingMode
from heimdall.state import format_tokens

REFRESH_S = 2.5
FULL_SIZE = (1240, 800)
MINI_SIZE = (360, 640)
TITLE_BAR = 40
LEVEL_TEXT = {"green": "Im Rahmen", "yellow": "Haushalten", "red": "Am Limit"}
BUDGET_TEXT = {"green": "Budget im Rahmen", "yellow": "Budget knapp", "red": "Budget am Limit"}
ROLE_TEXT = {"fast_model": "Logs", "coder_model": "Code", "review_model": "Review"}
MODEL_STATE = {
    "READY": ("check-circle", "bereit", "green"),
    "MISSING": ("download-circle", "fehlt", "yellow"),
    "OFFLINE": ("power-plug-off", "offline", "red"),
}


def _shorten(path: str, limit: int = 55) -> str:
    return path if len(path) <= limit else f"…{path[1 - limit :]}"


class HoverButton(ButtonBehavior, BoxLayout):
    hovered = BooleanProperty(False)

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        Window.fbind("mouse_pos", self._hover)

    def release_hover(self) -> None:
        """Vor dem Entfernen aufrufen: sonst hält Window den Knopf am Leben."""
        Window.funbind("mouse_pos", self._hover)

    def _hover(self, _: Any, pos: tuple[float, float]) -> None:
        self.hovered = (
            self.get_root_window() is not None
            and not self.disabled
            and self.collide_point(*self.to_widget(*pos))
        )


class Btn(HoverButton):
    icon = StringProperty()
    label = StringProperty()
    primary = BooleanProperty(False)
    blocked = BooleanProperty(False)
    concealed = BooleanProperty(False)


class ModeBtn(HoverButton):
    label = StringProperty()
    mode = StringProperty()

    def on_release(self) -> None:
        MDApp.get_running_app().do_mode(self.mode)


class Ring(Widget):
    target = NumericProperty(0)
    percent = NumericProperty(0)  # animiert auf `target` zu
    color = ColorProperty(theme.LEVEL["green"])
    stroke = NumericProperty(9)

    def on_target(self, _: Any, value: float) -> None:
        Animation.cancel_all(self, "percent")
        Animation(percent=value, duration=0.6, transition="out_cubic").start(self)


class GaugeBase(BoxLayout):
    gauge = ObjectProperty(None, allownone=True)
    title = StringProperty()
    percent = NumericProperty(0)
    color = ColorProperty(theme.LEVEL["green"])
    state_text = StringProperty()
    detail = StringProperty()
    hint = StringProperty()

    def on_gauge(self, _: Any, gauge: Gauge | None) -> None:
        if gauge is None:
            return
        self.title = gauge.title
        self.percent = gauge.percent
        self.color = theme.LEVEL[gauge.level]
        self.state_text = LEVEL_TEXT[gauge.level]
        self.detail, _sep, self.hint = gauge.text.partition(" · ")


class GaugeRow(GaugeBase):
    pass


class HourColumn(BoxLayout):
    value_text = StringProperty()
    caption = StringProperty()
    share = NumericProperty(0)
    current = BooleanProperty(False)


class RoleRow(BoxLayout):
    icon = StringProperty("blank")
    text = StringProperty()
    state_text = StringProperty()
    color = ColorProperty(theme.DIM)


class BlockerRow(BoxLayout):
    text = StringProperty()
    blocker_id = NumericProperty(0)


class Field(TextInput):
    pass


def _drop_hover(widget: Any) -> None:
    for child in widget.walk():
        if isinstance(child, HoverButton):
            child.release_hover()


class Sheet(ModalView):
    title = StringProperty()
    text = StringProperty()
    confirm = StringProperty()

    def __init__(
        self,
        hints: Sequence[str],
        on_confirm: Callable[[list[str]], None],
        choices: Sequence[tuple[str, Callable[[], None]]] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._on_confirm = on_confirm
        for label, action in choices:
            button = Btn(icon="folder-outline", label=_shorten(label))
            button.bind(on_release=partial(self._choose, action))
            self.ids.content.add_widget(button)
        self._fields = [Field(hint_text=hint) for hint in hints]
        for field in self._fields:
            field.bind(on_text_validate=lambda _: self.accept())
            self.ids.content.add_widget(field)

    def on_open(self) -> None:
        if self._fields:
            self._fields[0].focus = True

    def on_dismiss(self) -> None:
        _drop_hover(self)

    def _choose(self, action: Callable[[], None], *_: Any) -> None:
        self.dismiss()
        action()

    def accept(self) -> None:
        self.dismiss()
        self._on_confirm([field.text for field in self._fields])


def _work_area() -> tuple[int, int, int, int] | None:
    """Nutzbare Bildschirmfläche ohne Taskleiste (links, oben, rechts, unten)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    rect = wintypes.RECT()
    if not ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


class HeimdallApp(MDApp):
    busy = BooleanProperty(False)
    compact = BooleanProperty(False)
    window_width = NumericProperty(FULL_SIZE[0])
    project_name = StringProperty("Heimdall")
    project_path = StringProperty()
    level_text = StringProperty("Lädt …")
    level_color = ColorProperty(theme.DIM)
    five_hour = ObjectProperty(None, allownone=True)
    weekly = ObjectProperty(None, allownone=True)
    context = ObjectProperty(None, allownone=True)
    burn = StringProperty()
    mode = StringProperty()
    routing = StringProperty()
    savings = StringProperty()
    can_pull = BooleanProperty(False)
    phase = StringProperty()
    last_gate = StringProperty()
    gate_icon = StringProperty("circle-outline")
    gate_color = ColorProperty(theme.DIM)
    blocker_text = StringProperty()
    has_blockers = BooleanProperty(False)
    status = StringProperty("Bereit")
    output = StringProperty()

    def __init__(self, adapter: StateAdapter, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.adapter = adapter
        self.snapshot: DashboardSnapshot | None = None
        self._refreshing = False
        self._generation = 0  # verwirft Snapshots, die vor einer Aktion begonnen haben
        self._sheet: Sheet | None = None

    # --- Aufbau ---------------------------------------------------------------------------

    def build(self) -> Any:
        self.title = "Heimdall"
        self.icon = str(files("heimdall.gui").joinpath("heimdall.ico"))
        self.theme_cls.theme_style = "Dark"
        if font := theme.system_font():
            LabelBase.register("HeimdallUI", fn_regular=font[0], fn_bold=font[1])
            theme.FONT = "HeimdallUI"
        Window.clearcolor = theme.BG
        Window.bind(width=self.setter("window_width"))
        Builder.load_string(files("heimdall.gui").joinpath("dashboard.kv").read_text("utf-8"))
        self.full, self.mini = Factory.FullView(), Factory.MiniView()
        self.hours = [HourColumn() for _ in range(5)]
        for column in self.hours:
            self.full.ids.hours.add_widget(column)
        return BoxLayout()

    def on_start(self) -> None:
        self.set_compact(projects.compact(), save=False)
        if self.adapter.root is None:
            Clock.schedule_once(lambda _: self.open_project_dialog())
        self.refresh()
        Clock.schedule_interval(lambda _: self.refresh(), REFRESH_S)

    def set_compact(self, compact: bool, *, save: bool = True) -> None:
        """Wechselt zwischen Dashboard und schmalem Monitor am rechten Bildschirmrand."""
        self.compact = compact
        self.root.clear_widgets()
        self.root.add_widget(self.mini if compact else self.full)
        width, height = (dp(v) for v in (MINI_SIZE if compact else FULL_SIZE))
        area = _work_area()
        if area:
            left, top, right, bottom = area
            width = min(width, right - left)
            height = min(height, bottom - top - TITLE_BAR)
        Window.size = (width, height)
        Window.always_on_top = compact
        if area:
            spare = right - left - width
            Window.left = round(left + (spare - dp(12) if compact else spare / 2))
            spare = bottom - top - height
            Window.top = round(top + (TITLE_BAR if compact else max(TITLE_BAR, spare / 2)))
        if save:
            projects.set_compact(compact)

    # --- Live-Daten -----------------------------------------------------------------------

    def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        threading.Thread(target=self._load, args=(self._generation,), daemon=True).start()

    def _load(self, generation: int) -> None:
        try:
            self._show(self.adapter.snapshot(), generation)
        except Exception as exc:  # z. B. DB kurz gesperrt: nächster Takt versucht es erneut
            self._show_refresh_error(f"Aktualisierung fehlgeschlagen: {exc}")

    @mainthread
    def _show_refresh_error(self, message: str) -> None:
        self._refreshing = False
        if not self.busy:
            self.status = message

    @mainthread
    def _show(self, snap: DashboardSnapshot, generation: int) -> None:
        self._refreshing = False
        if generation != self._generation:
            self.refresh()
            return
        if self.status.startswith("Aktualisierung fehlgeschlagen"):
            self.status = "Bereit"
        old, self.snapshot = self.snapshot, snap
        self.project_name, self.project_path = Path(snap.project).name, snap.project
        self.level_text = BUDGET_TEXT[snap.effective_status]
        self.level_color = theme.LEVEL[snap.effective_status]
        self.five_hour, self.weekly, self.context = snap.five_hour, snap.weekly, snap.context
        advice = " · Rollover empfohlen" if snap.rollover_advised else ""
        self.burn = f"{snap.burn_rate} · Agenten parallel: {snap.max_agents}{advice}"
        self._show_hours(snap.hours)

        self.mode = snap.routing_mode
        target = "lokal" if snap.routing.target == "local" else "in der Cloud"
        self.routing = f"Läuft {target} ({snap.routing.reason})"
        if snap.cooldown_s:
            self.routing += f" · Ollama-Pause noch {snap.cooldown_s} s"
        self.savings = (
            f"Gespart: ~{format_tokens(snap.tokens_saved_trim)} Tokens durch gekürzte Logs, "
            f"~{format_tokens(snap.tokens_saved_local)} durch lokale Arbeit"
        )
        self.can_pull = snap.can_pull

        self.phase = snap.phase
        self.last_gate = f"Letztes Gate: {snap.last_gate}"
        if snap.last_gate.startswith("noch"):
            self.gate_icon, self.gate_color = "circle-outline", theme.DIM
        elif snap.last_gate.startswith("BUILD_FAILED"):
            self.gate_icon, self.gate_color = "close-circle", theme.LEVEL["red"]
        else:
            self.gate_icon, self.gate_color = "check-circle", theme.LEVEL["green"]
        self.has_blockers = bool(snap.blockers)
        blockers = f"{len(snap.blockers)} offene Blocker" if snap.blockers else "Keine Blocker"
        self.blocker_text = f"{blockers} · {snap.loops_caught} Loops abgefangen"
        if old is None or old.roles != snap.roles:
            self._show_roles(snap)
        if old is None or (old.blockers, old.loops_caught) != (snap.blockers, snap.loops_caught):
            self._show_blockers(snap)

    def _show_hours(self, hours: list[int]) -> None:
        peak = max([*hours, 1])
        last = len(self.hours) - 1
        for i, (column, tokens) in enumerate(zip(self.hours, hours, strict=False)):
            column.value_text = format_tokens(tokens)
            column.share = tokens / peak
            column.current = i == last
            column.caption = "jetzt" if i == last else f"vor {last - i} h"

    def _show_roles(self, snap: DashboardSnapshot) -> None:
        box = self.full.ids.roles
        box.clear_widgets()
        for role in snap.roles:
            icon, text, level = MODEL_STATE[role.status]
            name = ROLE_TEXT.get(role.role, role.role)
            row = RoleRow(icon=icon, text=f"{name}: {role.model}", state_text=text)
            row.color = theme.LEVEL[level]
            box.add_widget(row)

    def _show_blockers(self, snap: DashboardSnapshot) -> None:
        box = self.full.ids.blockers
        _drop_hover(box)
        box.clear_widgets()
        for blocker in snap.blockers:
            text = textwrap.shorten(blocker.text, 110, placeholder=" …")
            box.add_widget(BlockerRow(text=text, blocker_id=blocker.id))
        if not snap.blockers:
            box.add_widget(Factory.Dim(text=self.blocker_text))

    # --- Aktionen -------------------------------------------------------------------------

    def run_action(
        self,
        title: str,
        action: Callable[[], str],
        on_success: Callable[[str], None] | None = None,
    ) -> None:
        """Führt genau eine Aktion zur Zeit im Hintergrund aus und zeigt Ergebnis oder Fehler."""
        if self.busy:
            return
        self.busy = True
        self.status = f"{title} läuft …"
        self.output = ""

        def work() -> None:
            try:
                text, ok = action(), True
            except Exception as exc:
                text, ok = str(exc) or type(exc).__name__, False
            self._finish(title, text, ok, on_success)

        threading.Thread(target=work, daemon=True).start()

    @mainthread
    def _finish(
        self, title: str, text: str, ok: bool, on_success: Callable[[str], None] | None
    ) -> None:
        self.busy = False
        self._generation += 1
        self.status = f"{title}: {'fertig' if ok else 'Fehler'}"
        if self.compact and text:  # der Monitor hat keinen Ausgabebereich
            self.status += f" – {text.splitlines()[0]}"
        self.output = text
        if ok and on_success:
            on_success(text)
        self.refresh()

    @mainthread
    def _progress(self, line: str) -> None:
        self.output = line

    def clear_output(self) -> None:
        self.output, self.status = "", "Bereit"

    def do_mode(self, mode: RoutingMode) -> None:
        if mode != self.mode:
            self.run_action("Routing", lambda: self.adapter.set_mode(mode))

    def do_gate(self) -> None:
        self.run_action("Gate", self.adapter.gate)

    def do_review(self) -> None:
        self.run_action("Lokales Review", self.adapter.review)

    def do_resolve(self, blocker_id: float) -> None:
        self.run_action("Blocker", lambda: self.adapter.resolve_blocker(int(blocker_id)))

    def do_rollover(self) -> None:
        def copied(text: str) -> None:
            Clipboard.copy(text)
            self.status = "Übergabe in die Zwischenablage kopiert"

        self.run_action("Übergabe", self.adapter.rollover, copied)

    def do_doctor(self) -> None:
        self.run_action("Diagnose", self.adapter.doctor_and_update)

    def do_pull(self) -> None:
        if self.snapshot is None:
            return
        missing = sorted({r.model for r in self.snapshot.roles if r.status == "MISSING"})
        self._open(
            "Modelle herunterladen?",
            f"{', '.join(missing)} – mehrere GB Download über Ollama.",
            [],
            "Herunterladen",
            lambda _: self.run_action("Download", lambda: self.adapter.pull_models(self._progress)),
        )

    # --- Dialoge --------------------------------------------------------------------------

    def open_budget_dialog(self) -> None:
        self._open(
            "Budget kalibrieren",
            "Gesamtverbrauch jetzt, z. B. 45% oder 1.2M. Leere Felder bleiben unverändert.",
            ["5-Stunden-Fenster", "Woche"],
            "Übernehmen",
            lambda v: self.run_action("Kalibrierung", lambda: self.adapter.set_budget(*v)),
        )

    def open_delegate_dialog(self) -> None:
        self._open(
            "Aufgabe lokal delegieren",
            "Ollama ändert nur die genannten Dateien. Bleibt das Build-Gate rot, wird alles "
            "zurückgesetzt. Dauert ohne GPU mehrere Minuten.",
            ["Aufgabe", "Dateien, durch Komma getrennt (z. B. src/a.py, src/b.py)"],
            "Starten",
            lambda v: self.run_action("Delegation", lambda: self.adapter.delegate(*v)),
        )

    def open_project_dialog(self) -> None:
        def switch(path: str) -> None:
            self.run_action("Projektwechsel", lambda: self.adapter.switch_project(path))

        self._open(
            "Projekt wechseln",
            "Bekanntes Projekt wählen oder den Pfad eines mit „heimdall install“ "
            "eingerichteten Projekts eingeben.",
            ["Projektpfad"],
            "Wechseln",
            lambda v: switch(v[0]),
            [(str(path), partial(switch, str(path))) for path in self.adapter.other_projects()],
        )

    def _open(
        self,
        title: str,
        text: str,
        hints: list[str],
        confirm: str,
        on_confirm: Callable[[list[str]], None],
        choices: Sequence[tuple[str, Callable[[], None]]] = (),
    ) -> None:
        if self.busy:
            return
        self._sheet = Sheet(hints, on_confirm, choices, title=title, text=text, confirm=confirm)
        self._sheet.open()


def run_app(adapter: StateAdapter) -> None:
    HeimdallApp(adapter).run()
