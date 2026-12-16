"""Kommandozentrale und angedockter Monitor: reine Darstellung, Logik liegt im `StateAdapter`.

Alle Lese- und Schreibzugriffe laufen in Hintergrund-Threads; Widgets werden nur im
Kivy-Hauptthread angefasst. Beide Ansichten lesen dieselben App-Properties.
"""

import os
import sys
import textwrap
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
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
from kivy.uix.label import Label
from kivy.uix.modalview import ModalView
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget
from kivy.utils import escape_markup
from kivymd.app import MDApp

from heimdall import __version__
from heimdall.gui import projects, theme
from heimdall.gui.state_adapter import DashboardSnapshot, Gauge, StateAdapter
from heimdall.models import RoutingMode
from heimdall.settings import Scope, SettingValue
from heimdall.state import format_tokens, local_label

REFRESH_S = 2.5
FULL_SIZE = (1280, 820)
MINI_SIZE = (360, 640)
TITLE_BAR = 40
MAX_ACTIVITY = 30
LEVEL_TEXT = {"green": "Im Rahmen", "yellow": "Haushalten", "red": "Am Limit"}
BUDGET_TEXT = {"green": "Budget im Rahmen", "yellow": "Budget knapp", "red": "Budget am Limit"}
ROLE_TEXT = {"fast_model": "Logs", "coder_model": "Code", "review_model": "Review"}
MODEL_STATE = {
    "READY": ("check-circle", "bereit", "green"),
    "MISSING": ("download-circle", "fehlt", "yellow"),
    "OFFLINE": ("power-plug-off", "offline", "red"),
}
SOURCE_TEXT = {
    "Standard": "Standard",
    "global": "global (~/.heimdall)",
    "pyproject.toml": "pyproject.toml",
    "Projekt": "Projekt (.heimdall)",
}
# Einstellungsgruppen je Container-ID; "" = alle auf der Einstellungsseite
SETTING_BOXES = {"Budget": ("budget", "budget_settings"), "Lokal": ("local", "local_settings")}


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
    danger = BooleanProperty(False)
    blocked = BooleanProperty(False)
    concealed = BooleanProperty(False)


class Seg(HoverButton):
    label = StringProperty()
    selected = BooleanProperty(False)


class ModeBtn(Seg):
    mode = StringProperty()

    def on_release(self) -> None:
        MDApp.get_running_app().do_mode(self.mode)


class NavBtn(HoverButton):
    icon = StringProperty()
    label = StringProperty()
    page = StringProperty()
    badge = StringProperty()

    def on_release(self) -> None:
        MDApp.get_running_app().go(self.page)


class Check(HoverButton):
    label = StringProperty()
    active = BooleanProperty(False)

    def on_release(self) -> None:
        self.active = not self.active


class Ring(Widget):
    target = NumericProperty(0)
    percent = NumericProperty(0)  # animiert auf `target` zu
    color = ColorProperty(theme.LEVEL["green"])
    stroke = NumericProperty(9)
    empty = BooleanProperty(False)  # kein Limit: gestrichelt, ohne Prozent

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
    empty = BooleanProperty(False)

    def on_gauge(self, _: Any, gauge: Gauge | None) -> None:
        if gauge is None:
            return
        self.title = gauge.title
        self.percent = gauge.percent
        self.empty = not gauge.has_limit
        self.color = theme.DIM if self.empty else theme.LEVEL[gauge.level]
        self.state_text = "Ohne Limit" if self.empty else LEVEL_TEXT[gauge.level]
        if gauge.title == "Kontext" and self.empty:
            self.state_text = "Keine Session"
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


class SettingRow(BoxLayout):
    key = StringProperty()
    label = StringProperty()
    hint = StringProperty()
    placeholder = StringProperty()
    source = StringProperty()
    original = StringProperty()

    def fill(self, value: SettingValue) -> None:
        setting = value.setting
        self.key, self.label, self.hint = setting.key, setting.label, setting.hint
        self.placeholder = "Standard"
        self.source = SOURCE_TEXT[value.source]
        self.original = value.text if value.source != "Standard" else ""
        self.ids.field.hint_text = value.text or "Standard"
        self.ids.field.text = self.original

    @property
    def changed(self) -> bool:
        return bool(self.ids.field.text.strip() != self.original)


class Field(TextInput):
    pass


class Tag(Label):
    tint = ColorProperty(theme.DIM)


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
        checks: Sequence[tuple[str, bool]] = (),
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
        self._checks = [Check(label=label, active=active) for label, active in checks]
        for check in self._checks:
            self.ids.content.add_widget(check)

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
        values = [field.text for field in self._fields]
        values += ["1" if check.active else "" for check in self._checks]
        self._on_confirm(values)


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
    page = StringProperty("overview")
    version = StringProperty(__version__)
    window_width = NumericProperty(FULL_SIZE[0])
    project_name = StringProperty("Heimdall")
    project_path = StringProperty()
    managed = BooleanProperty(True)
    show_setup = BooleanProperty(False)
    level_text = StringProperty("Lädt …")
    level_color = ColorProperty(theme.DIM)
    five_hour = ObjectProperty(None, allownone=True)
    weekly = ObjectProperty(None, allownone=True)
    context = ObjectProperty(None, allownone=True)
    burn = StringProperty()
    agents_text = StringProperty()
    rollover_advised = BooleanProperty(False)
    mode = StringProperty()
    routing = StringProperty()
    savings = StringProperty()
    can_pull = BooleanProperty(False)
    phase = StringProperty()
    plan_text = StringProperty()
    last_gate = StringProperty()
    gate_icon = StringProperty("circle-outline")
    gate_color = ColorProperty(theme.DIM)
    blocker_text = StringProperty()
    blocker_count = NumericProperty(0)
    has_blockers = BooleanProperty(False)
    steps_text = StringProperty()
    handoff_path = StringProperty(".heimdall/handoff.md")
    settings_scope = StringProperty("global")
    status = StringProperty("Bereit")
    status_icon = StringProperty("information-outline")
    status_color = ColorProperty(theme.DIM)
    activity = StringProperty()
    show_log = BooleanProperty(False)

    def __init__(self, adapter: StateAdapter, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.adapter = adapter
        self.snapshot: DashboardSnapshot | None = None
        self._refreshing = False
        self._generation = 0  # verwirft Snapshots, die vor einer Aktion begonnen haben
        self._sheet: Sheet | None = None
        self._entries: list[str] = []
        self._settings_for: str | None = None  # Projekt, für das die Felder geladen sind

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
            self.screen("budget").ids.hours.add_widget(column)
        return BoxLayout()

    def screen(self, name: str) -> Any:
        return self.full.ids.pages.get_screen(name)

    def on_start(self) -> None:
        self.set_compact(projects.compact(), save=False)
        if self.adapter.root is None:
            Clock.schedule_once(lambda _: self.open_project_dialog())
        self.refresh()
        Clock.schedule_interval(lambda _: self.refresh(), REFRESH_S)

    def go(self, page: str) -> None:
        self.page = page

    def set_compact(self, compact: bool, *, save: bool = True) -> None:
        """Wechselt zwischen Kommandozentrale und schmalem Monitor am rechten Bildschirmrand."""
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
        if self._refreshing or self.adapter.root is None:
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
        self.managed, self.show_setup = snap.managed, not snap.managed
        if not snap.managed:
            self.settings_scope = "global"
        self.level_text = BUDGET_TEXT[snap.effective_status]
        self.level_color = theme.LEVEL[snap.effective_status]
        self.five_hour, self.weekly, self.context = snap.five_hour, snap.weekly, snap.context
        self.burn = snap.burn_rate
        agents = snap.max_agents
        self.agents_text = f"Sub-Agents parallel: höchstens {agents}" + (
            " – jetzt pausieren" if agents == 0 else ""
        )
        self.rollover_advised = snap.rollover_advised
        if snap.rollover_advised:
            self.agents_text += " · Rollover empfohlen"
        self._show_hours(snap.hours)

        self.mode = snap.routing_mode
        target = "lokal" if snap.routing.target == "local" else "in der Cloud"
        self.routing = f"Läuft {target} ({snap.routing.reason})"
        if snap.routing_mode == "local_only" and snap.routing.target != "local":
            self.routing = f"Lokal gewählt, läuft aber in der Cloud: {snap.routing.reason}"
        if snap.cooldown_s:
            self.routing += f" · Ollama-Pause noch {snap.cooldown_s} s"
        self.savings = (
            f"Gespart: ~{format_tokens(snap.tokens_saved_trim)} Tokens durch gekürzte Logs, "
            f"~{format_tokens(snap.tokens_saved_local)} durch lokale Arbeit"
        )
        self.can_pull = snap.can_pull

        self.phase = snap.phase if snap.phase != "–" else "Keine Phase gesetzt"
        self.plan_text = f"PLAN.md: {snap.plan_state}"
        self.last_gate = f"Letztes Gate: {snap.last_gate}"
        if snap.last_gate.startswith("noch"):
            self.gate_icon, self.gate_color = "circle-outline", theme.DIM
        elif snap.last_gate.startswith("BUILD_FAILED"):
            self.gate_icon, self.gate_color = "close-circle", theme.LEVEL["red"]
        else:
            self.gate_icon, self.gate_color = "check-circle", theme.LEVEL["green"]
        self.blocker_count = len(snap.blockers)
        self.has_blockers = bool(snap.blockers)
        blockers = f"{len(snap.blockers)} offene Blocker" if snap.blockers else "Keine Blocker"
        self.blocker_text = f"{blockers} · {snap.loops_caught} Loops abgefangen"
        steps = [f"{local_label(s.ts)}  {s.text}" for s in reversed(snap.steps[-6:])]
        self.steps_text = "\n".join(steps) or "Noch keine Schritte notiert"
        self.handoff_path = snap.handoff
        if old is None or old.roles != snap.roles:
            self._show_roles(snap)
        if old is None or old.blockers != snap.blockers:
            self._show_blockers(snap)
        if old is None or old.project != snap.project or old.managed != snap.managed:
            self.load_settings(force=True)

    def _show_hours(self, hours: list[int]) -> None:
        peak = max([*hours, 1])
        last = len(self.hours) - 1
        for i, (column, tokens) in enumerate(zip(self.hours, hours, strict=False)):
            column.value_text = format_tokens(tokens)
            column.share = tokens / peak
            column.current = i == last
            column.caption = "jetzt" if i == last else f"vor {last - i} h"

    def _show_roles(self, snap: DashboardSnapshot) -> None:
        box = self.screen("local").ids.roles
        box.clear_widgets()
        for role in snap.roles:
            icon, text, level = MODEL_STATE[role.status]
            name = ROLE_TEXT.get(role.role, role.role)
            row = RoleRow(icon=icon, text=f"{name}: {role.model}", state_text=text)
            row.color = theme.LEVEL[level]
            box.add_widget(row)

    def _show_blockers(self, snap: DashboardSnapshot) -> None:
        box = self.screen("phase").ids.blockers
        _drop_hover(box)
        box.clear_widgets()
        for blocker in snap.blockers:
            text = textwrap.shorten(blocker.text, 160, placeholder=" …")
            box.add_widget(BlockerRow(text=f"#{blocker.id}  {text}", blocker_id=blocker.id))

    # --- Einstellungen --------------------------------------------------------------------

    def load_settings(self, *, force: bool = False) -> None:
        """Füllt die Formulare; ohne `force` nur, wenn sie zu einem anderen Projekt gehören."""
        root = str(self.adapter.root)
        if self.adapter.root is None or (not force and self._settings_for == root):
            return
        self._settings_for = root

        def work() -> None:
            try:
                values = self.adapter.settings_values()
            except Exception as exc:
                self._log("Einstellungen", str(exc), ok=False)
                return
            self._fill_settings(values)

        threading.Thread(target=work, daemon=True).start()

    @mainthread
    def _fill_settings(self, values: list[SettingValue]) -> None:
        targets: list[tuple[Any, str | None]] = [(self.screen("settings").ids.all_settings, None)]
        targets += [
            (self.screen(page).ids[box], group) for group, (page, box) in SETTING_BOXES.items()
        ]
        for box, group in targets:
            box.clear_widgets()
            heading = ""
            for value in values:
                if group is not None and value.setting.group != group:
                    continue
                if group is None and not self.managed and value.setting.project_only:
                    continue
                if group is None and value.setting.group != heading:
                    heading = value.setting.group
                    box.add_widget(Factory.Title(text=heading, padding=(0, dp(10), 0, dp(2))))
                row = SettingRow()
                row.fill(value)
                box.add_widget(row)

    def _setting_rows(self, group: str) -> list[SettingRow]:
        if group:
            page, box = SETTING_BOXES[group]
            container = self.screen(page).ids[box]
        else:
            container = self.screen("settings").ids.all_settings
        return [row for row in container.children if isinstance(row, SettingRow)]

    def do_save_settings(self, group: str, scope: Scope) -> None:
        raw = {row.key: row.ids.field.text for row in self._setting_rows(group) if row.changed}
        if not raw:
            self._log(
                "Einstellungen", "Keine Änderung – Felder bearbeiten, dann speichern", ok=True
            )
            return
        self.run_action(
            "Einstellungen",
            lambda: self.adapter.save_settings(scope, raw),
            lambda _: self.load_settings(force=True),
        )

    # --- Aktionen -------------------------------------------------------------------------

    def run_action(
        self,
        title: str,
        action: Callable[[], str],
        on_success: Callable[[str], None] | None = None,
    ) -> None:
        """Führt genau eine Aktion zur Zeit im Hintergrund aus und protokolliert das Ergebnis."""
        if self.busy:
            return
        self.busy = True
        self.status = f"{title} läuft …"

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
        self._log(title, text, ok)
        if ok and on_success:
            on_success(text)
        self.refresh()

    @mainthread
    def _log(self, title: str, text: str, ok: bool) -> None:
        first = text.strip().splitlines()[0] if text.strip() else ("fertig" if ok else "Fehler")
        self.status = f"{title}: {first}"
        self.status_icon = "check-circle-outline" if ok else "alert-circle-outline"
        self.status_color = theme.LEVEL["green"] if ok else theme.LEVEL["red"]
        mark = "[color=35C27B]OK[/color]" if ok else "[color=F0645A]FEHLER[/color]"
        stamp = datetime.now().strftime("%H:%M:%S")
        body = escape_markup(text.strip())
        entry = f"{mark} [b][color=EEF2F7]{stamp}  {escape_markup(title)}[/color][/b]"
        self._entries.insert(0, entry + (f"\n{body}" if body else ""))
        del self._entries[MAX_ACTIVITY:]
        self.activity = "\n\n".join(self._entries)
        if "\n" in text.strip() or not ok:
            self.show_log = True  # mehrzeilige Ergebnisse und Fehler sofort zeigen

    @mainthread
    def _progress(self, line: str) -> None:
        self.status = line

    def clear_output(self) -> None:
        self._entries.clear()
        self.activity, self.status = "", "Bereit"
        self.status_icon, self.status_color = "information-outline", theme.DIM

    def _clear(self, *fields: Any) -> Callable[[str], None]:
        def clear(_: str) -> None:
            for field in fields:
                field.text = ""

        return clear

    def _copy(self, what: str) -> Callable[[str], None]:
        def copied(text: str) -> None:
            try:
                Clipboard.copy(text)
            except Exception:  # Linux ohne xclip/xsel: Text steht trotzdem im Protokoll
                self.status = f"{what} erzeugt (Zwischenablage nicht verfügbar)"
                return
            self.status = f"{what} in die Zwischenablage kopiert"

        return copied

    def do_mode(self, mode: RoutingMode) -> None:
        if mode != self.mode:
            self.run_action("Routing", lambda: self.adapter.set_mode(mode))

    def do_gate(self, build_only: bool = False) -> None:
        title = "Build-Gate" if build_only else "Gate"
        self.run_action(title, lambda: self.adapter.gate(build_only=build_only))

    def do_review(self) -> None:
        self.run_action("Lokales Review", self.adapter.review)

    def do_resolve(self, blocker_id: float) -> None:
        self.run_action("Blocker", lambda: self.adapter.resolve_blocker(int(blocker_id)))

    def do_rollover(self, goal: Any = None, next_step: Any = None) -> None:
        texts = (goal.text if goal else "", next_step.text if next_step else "")
        self.run_action("Übergabe", lambda: self.adapter.rollover(*texts), self._copy("Übergabe"))

    def do_doctor(self) -> None:
        self.run_action("Diagnose", self.adapter.doctor_and_update)

    def do_calibrate(self, used_5h: Any, used_week: Any) -> None:
        values = (used_5h.text, used_week.text)
        self.run_action(
            "Abgleich", lambda: self.adapter.set_budget(*values), self._clear(used_5h, used_week)
        )

    def do_clear_calibration(self) -> None:
        self.run_action("Abgleich", self.adapter.clear_budget)

    def do_delegate(self, task: Any, task_files: Any) -> None:
        values = (task.text, task_files.text)
        self.run_action("Delegation", lambda: self.adapter.delegate(*values))

    def do_set_phase(self, field: Any) -> None:
        name = field.text
        self.run_action("Phase", lambda: self.adapter.set_phase(name), self._clear(field))

    def do_add_step(self, field: Any) -> None:
        text = field.text
        self.run_action("Schritt", lambda: self.adapter.add_step(text), self._clear(field))

    def do_add_blocker(self, field: Any) -> None:
        text = field.text
        self.run_action("Blocker", lambda: self.adapter.add_blocker(text), self._clear(field))

    def do_reset_loops(self) -> None:
        self.run_action("LoopGuard", self.adapter.reset_loops)

    def do_confirm_plan(self) -> None:
        self._open(
            "PLAN.md bestätigen?",
            "Der aktuelle Inhalt gilt danach als abgestimmter Plan (neuer Lock-Hash). "
            "Nur bestätigen, wenn du die Änderungen gelesen hast.",
            [],
            "Bestätigen",
            lambda _: self.run_action("Plan", self.adapter.confirm_plan),
        )

    def do_trim(self, field: Any, smart: bool) -> None:
        text = field.text
        self.run_action(
            "Log kürzen", lambda: self.adapter.trim(text, smart=smart), self._copy("Gekürztes Log")
        )

    def do_check_handoff(self, field: Any) -> None:
        text = field.text
        self.run_action("Rückgabe prüfen", lambda: self.adapter.check_handoff(text))

    def do_status(self) -> None:
        self.run_action("Gesamtstatus", self.adapter.status_text)

    def do_evaluation(self) -> None:
        self.run_action("Auswertung", self.adapter.evaluation)

    def do_stats(self) -> None:
        self.run_action("Bilanz", self.adapter.stats)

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
        self._open(
            "Modelle herunterladen?",
            f"{', '.join(missing)} – mehrere GB Download über Ollama.",
            [],
            "Herunterladen",
            lambda _: self.run_action("Download", lambda: self.adapter.pull_models(self._progress)),
        )

    # --- Dialoge --------------------------------------------------------------------------

    def open_setup_dialog(self) -> None:
        def setup(values: list[str]) -> None:
            rules, hooks = bool(values[0]), bool(values[1])
            self.run_action(
                "Einrichten", lambda: self.adapter.setup_project(rules=rules, hooks=hooks)
            )

        self._open(
            "Projekt einrichten",
            f"Legt in {self.project_path} den Ordner .heimdall/ (in .gitignore) und STATE.md an. "
            "Danach laufen hier Phase-Gate, Blocker, Delegation und Review.",
            [],
            "Einrichten",
            setup,
            checks=[
                ("Heimdall-Regeln in CLAUDE.md ergänzen", True),
                ("Hooks ins Projekt schreiben (nur ohne globales Plugin)", False),
            ],
        )

    def open_init_dialog(self) -> None:
        def write(global_: bool) -> None:
            self.run_action(
                "Config", lambda: self.adapter.init_config(global_=global_), self._reload
            )

        choices = [("Global: ~/.heimdall/config.toml", partial(write, True))]
        if self.managed:
            choices.append(("Nur dieses Projekt: .heimdall/config.toml", partial(write, False)))
        self._open(
            "Kommentierte Config anlegen",
            "Schreibt alle Optionen als Kommentar mit Standardwert und erkennt ein passendes "
            "lokales Ollama-Modell. Eine vorhandene Datei bleibt erhalten; nur das Modell wird "
            "bei Bedarf angepasst.",
            [],
            "Abbrechen",
            lambda _: None,
            choices,
        )

    def _reload(self, _: str) -> None:
        self.load_settings(force=True)

    def open_project_dialog(self) -> None:
        def switch(path: str) -> None:
            self.run_action(
                "Projektwechsel", lambda: self.adapter.switch_project(path), self._reload
            )

        self._open(
            "Projekt wechseln",
            "Bekanntes Projekt wählen oder einen Ordnerpfad eingeben. Nicht eingerichtete "
            "Ordner laufen im globalen Modus – dort wird nichts abgelegt.",
            ["Ordnerpfad"],
            "Öffnen",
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
        checks: Sequence[tuple[str, bool]] = (),
    ) -> None:
        if self.busy:
            return
        self._sheet = Sheet(
            hints, on_confirm, choices, checks, title=title, text=text, confirm=confirm
        )
        self._sheet.open()


def run_app(adapter: StateAdapter) -> None:
    HeimdallApp(adapter).run()
