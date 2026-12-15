"""KivyMD-Kommandozentrale: reine Darstellung, Logik liegt im `StateAdapter`.

Alle Lese- und Schreibzugriffe laufen in Hintergrund-Threads; Widgets werden nur im
Kivy-Hauptthread angefasst.
"""

import os
import threading
from collections.abc import Callable
from importlib.resources import files
from typing import Any

os.environ.setdefault("KIVY_NO_ARGS", "1")  # sonst wertet Kivy die Heimdall-Argumente aus
os.environ.setdefault("KIVY_LOG_MODE", "PYTHON")

from kivy.clock import Clock, mainthread
from kivy.core.clipboard import Clipboard
from kivy.core.window import Window
from kivy.lang import Builder
from kivy.metrics import dp
from kivy.properties import BooleanProperty, ColorProperty, NumericProperty, StringProperty
from kivymd.app import MDApp
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.button import MDButton, MDButtonText
from kivymd.uix.card import MDCard
from kivymd.uix.dialog import (
    MDDialog,
    MDDialogButtonContainer,
    MDDialogContentContainer,
    MDDialogHeadlineText,
    MDDialogSupportingText,
)
from kivymd.uix.label import MDLabel
from kivymd.uix.textfield import MDTextField, MDTextFieldHintText

from heimdall.gui.state_adapter import DashboardSnapshot, Gauge, StateAdapter
from heimdall.models import Blocker, RoutingMode
from heimdall.state import LEVEL_LABEL, format_tokens

REFRESH_S = 2.5
COLORS = {"green": "#2E9E5B", "yellow": "#C98A00", "red": "#D6453D"}
MODES: dict[RoutingMode, str] = {
    "hybrid_auto": "Hybrid Auto",
    "cloud_only": "Cloud Only",
    "local_only": "Local Only",
}


def _glyphs(text: str) -> str:
    """Die mitgelieferte Roboto-Schrift kennt keine Pfeile."""
    return text.replace("→", "->")


def _text(text: str) -> MDLabel:
    return MDLabel(text=_glyphs(text), adaptive_height=True, font_style="Body", role="medium")


class Panel(MDCard):
    pass


class GaugeView(MDBoxLayout):
    caption = StringProperty()
    text = StringProperty()
    percent = NumericProperty(0)
    color = ColorProperty(COLORS["green"])

    def show(self, gauge: Gauge) -> None:
        self.caption = f"{gauge.title} – {LEVEL_LABEL[gauge.level]}"
        self.text = _glyphs(gauge.text)
        self.percent = gauge.percent
        self.color = COLORS[gauge.level]


class CommandButton(MDButton):
    label = StringProperty()
    always = BooleanProperty(False)  # auch während einer laufenden Aktion bedienbar


class Dashboard(MDBoxLayout):
    pass


class HeimdallApp(MDApp):
    busy = BooleanProperty(False)

    def __init__(self, adapter: StateAdapter, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.adapter = adapter
        self.snapshot: DashboardSnapshot | None = None
        self._refreshing = False
        self._generation = 0  # verwirft Snapshots, die vor einer Aktion begonnen haben
        self._blockers: list[Blocker] | None = None
        self._mode_buttons: dict[RoutingMode, CommandButton] = {}
        self._dialog: Any = None

    # --- Aufbau ---------------------------------------------------------------------------

    def build(self) -> Any:
        self.title = "Heimdall"
        self.theme_cls.theme_style = "Dark"
        self.theme_cls.primary_palette = "Steelblue"
        Window.size = (1180, 800)
        Builder.load_string(files("heimdall.gui").joinpath("dashboard.kv").read_text("utf-8"))
        root = Dashboard()
        for mode, label in MODES.items():
            button = CommandButton(label=label)
            button.bind(on_release=lambda _, m=mode: self.do_mode(m))
            self._mode_buttons[mode] = button
            root.ids.modes.add_widget(button)
        return root

    def on_start(self) -> None:
        self.refresh()
        Clock.schedule_interval(lambda _: self.refresh(), REFRESH_S)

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
            self.root.ids.status.text = message

    @mainthread
    def _show(self, snap: DashboardSnapshot, generation: int) -> None:
        self._refreshing = False
        if generation != self._generation:
            self.refresh()
            return
        if self.root.ids.status.text.startswith("Aktualisierung fehlgeschlagen"):
            self.root.ids.status.text = "Bereit"
        self.snapshot = snap
        ids = self.root.ids
        ids.project.text = snap.project
        ids.ampel.text = f"Ampel: {LEVEL_LABEL[snap.effective_status]}"
        ids.ampel.theme_text_color = "Custom"
        ids.ampel.text_color = COLORS[snap.effective_status]

        ids.five_hour.show(snap.five_hour)
        ids.weekly.show(snap.weekly)
        ids.context.show(snap.context)
        ids.burn.text = snap.burn_rate
        ids.agents.text = snap.agents + (" · Rollover empfohlen" if snap.rollover_advised else "")

        for mode, button in self._mode_buttons.items():
            button.style = "filled" if mode == snap.routing_mode else "outlined"
        ids.routing.text = _glyphs(f"Ziel: {snap.routing.target} – {snap.routing.reason}")
        ids.roles.text = "\n".join(f"{r.status}  {r.role}: {r.model}" for r in snap.roles)
        ids.cooldown.text = (
            f"Ollama-Cooldown: noch {snap.cooldown_s} s" if snap.cooldown_s else "Kein Cooldown"
        )
        ids.pull.opacity = 1 if snap.can_pull else 0.4

        ids.phase.text = f"{snap.phase}\nPLAN.md: {snap.plan_state}"
        ids.stack.text = "\n".join(f"• {item}" for item in snap.stack) or "Kein Stack in PLAN.md"
        ids.last_gate.text = f"Letztes Gate: {snap.last_gate}"
        self._show_blockers(snap.blockers)

        ids.savings.text = (
            f"Eingespart: ~{format_tokens(snap.tokens_saved_trim)} Tokens durch Log-Verdichtung, "
            f"~{format_tokens(snap.tokens_saved_local)} lokal statt Cloud"
        )
        ids.loops.text = f"Abgefangene Loops: {snap.loops_caught}"

    def _show_blockers(self, blockers: list[Blocker]) -> None:
        if blockers == self._blockers:
            return
        self._blockers = blockers
        box = self.root.ids.blockers
        box.clear_widgets()
        if not blockers:
            box.add_widget(_text("Keine offenen Blocker"))
        for blocker in blockers:
            row = MDBoxLayout(adaptive_height=True, spacing=dp(8))
            row.add_widget(_text(f"#{blocker.id} {blocker.text}"))
            button = CommandButton(label="Behoben")
            button.bind(on_release=lambda _, i=blocker.id: self.do_resolve(i))
            row.add_widget(button)
            box.add_widget(row)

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
        self.root.ids.status.text = f"{title} läuft …"
        self.root.ids.output.text = ""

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
        self.root.ids.status.text = f"{title}: {'fertig' if ok else 'Fehler'}"
        self.root.ids.output.text = _glyphs(text)
        if ok and on_success:
            on_success(text)
        self.refresh()

    @mainthread
    def _progress(self, line: str) -> None:
        self.root.ids.output.text = line

    def do_mode(self, mode: RoutingMode) -> None:
        self.run_action("Routing-Modus", lambda: self.adapter.set_mode(mode))

    def do_gate(self) -> None:
        self.run_action("Gate", self.adapter.gate)

    def do_review(self) -> None:
        self.run_action("Lokales Diff-Review", self.adapter.review)

    def do_resolve(self, blocker_id: int) -> None:
        self.run_action("Blocker", lambda: self.adapter.resolve_blocker(blocker_id))

    def do_rollover(self) -> None:
        def copied(text: str) -> None:
            Clipboard.copy(text)
            self.root.ids.status.text = "Rollover: Handoff in die Zwischenablage kopiert"

        self.run_action("Rollover", self.adapter.rollover, copied)

    def do_pull(self) -> None:
        if self.snapshot is None or not self.snapshot.can_pull:
            self.root.ids.status.text = "Keine fehlenden Modelle erkannt"
            return
        missing = sorted({r.model for r in self.snapshot.roles if r.status == "MISSING"})
        self._open_dialog(
            "Modelle herunterladen?",
            f"{', '.join(missing)} – mehrere GB Download über Ollama.",
            [],
            "Herunterladen",
            lambda _: self.run_action("Pull", lambda: self.adapter.pull_models(self._progress)),
        )

    def do_doctor(self) -> None:
        def shown(text: str) -> None:
            self.root.ids.doctor.text = _glyphs(text)

        self.run_action("Doctor & Update", self.adapter.doctor_and_update, shown)

    # --- Dialoge --------------------------------------------------------------------------

    def open_budget_dialog(self) -> None:
        self._open_dialog(
            "Budget kalibrieren",
            "Gesamtverbrauch jetzt, z. B. 45% oder 1.2M. Leere Felder bleiben unverändert.",
            ["5-Stunden-Fenster", "Woche"],
            "Übernehmen",
            lambda v: self.run_action("Kalibrierung", lambda: self.adapter.set_budget(*v)),
        )

    def open_project_dialog(self) -> None:
        def switched(_: str) -> None:
            self.root.ids.doctor.text = ""

        self._open_dialog(
            "Projekt wechseln",
            "Absoluter Pfad zu einem mit `heimdall install` eingerichteten Projekt.",
            ["Projektpfad"],
            "Wechseln",
            lambda v: self.run_action(
                "Projektwechsel", lambda: self.adapter.switch_project(v[0]), switched
            ),
        )

    def _open_dialog(
        self,
        title: str,
        text: str,
        hints: list[str],
        confirm: str,
        on_confirm: Callable[[list[str]], None],
    ) -> None:
        if self.busy:
            return
        fields = [MDTextField(MDTextFieldHintText(text=hint), mode="outlined") for hint in hints]
        cancel = MDButton(MDButtonText(text="Abbrechen"), style="text")
        accept = MDButton(MDButtonText(text=confirm), style="filled")
        parts: list[Any] = [MDDialogHeadlineText(text=title), MDDialogSupportingText(text=text)]
        if fields:
            content = MDDialogContentContainer(*fields, orientation="vertical", spacing=dp(12))
            parts.append(content)
        buttons = MDDialogButtonContainer(MDBoxLayout(), cancel, accept, spacing=dp(8))
        dialog = MDDialog(*parts, buttons)

        def accepted(*_: Any) -> None:
            dialog.dismiss()
            on_confirm([field.text for field in fields])

        cancel.bind(on_release=lambda *_: dialog.dismiss())
        accept.bind(on_release=accepted)
        self._dialog = dialog
        dialog.open()


def run_app(adapter: StateAdapter) -> None:
    HeimdallApp(adapter).run()
