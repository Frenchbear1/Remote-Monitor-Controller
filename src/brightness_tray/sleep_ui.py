"""Sleep button behaviour (controller + blackout overlay) and the Sleep settings popup."""

from __future__ import annotations

import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import sleep_engine as engine
from .glass import GlassTitleBar, apply_backdrop, paint_glass
from .models import AppConfig, SleepSettings
from .themes import active_theme

MODE_LABELS: dict[str, str] = {
    "fake": "Fake sleep",
    "real": "Sleep",
    "hibernate": "Hibernate",
    "screen_off": "Screen off only",
}
MODE_DESCRIPTIONS: dict[str, str] = {
    "fake": "Looks asleep. Only the apps you keep (and Windows itself) keep running, Wi-Fi stays on.",
    "real": "Normal Windows sleep. Everything pauses, including browser extensions.",
    "hibernate": "Saves everything to disk and powers off. Zero battery drain.",
    "screen_off": "Blacks out the screen and keeps the PC awake. Apps are left alone.",
}
OTHERS_LABELS: dict[str, str] = {
    "pause": "Pause them (lowest power)",
    "throttle": "Slow them down (efficiency mode)",
    "leave": "Leave them running",
}

_TICK_MS = 100
_WAKE_GRACE_SEC = 1.2
_HOUSEKEEPING_SEC = 15.0


# --------------------------------------------------------------------------------------------
# Blackout overlay
# --------------------------------------------------------------------------------------------


class _Blackout(QWidget):
    def __init__(self, geometry, text: str) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setCursor(Qt.CursorShape.BlankCursor)
        self.setGeometry(geometry)
        self._text = text

    def set_text(self, text: str) -> None:
        self._text = text
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        del event
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0))
        if self._text:
            font = painter.font()
            font.setPointSizeF(13.0)
            painter.setFont(font)
            painter.setPen(QColor(95, 95, 105))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._text)
        painter.end()


# --------------------------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------------------------


class SleepController(QObject):
    """Runs the Sleep button: countdown, fake sleep session, wake detection, safety nets."""

    state_changed = Signal(bool)  # True while fake sleep / screen-off is active

    def __init__(
        self,
        window,
        get_config: Callable[[], AppConfig],
        state_path: Path,
        notify: Callable[[str, str], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.window = window
        self.get_config = get_config
        self.state_path = state_path
        self.notify = notify

        self._phase = "idle"  # idle | countdown | sleeping
        self._mode = "fake"
        self._session: engine.FakeSleepSession | None = None
        self._overlays: list[_Blackout] = []
        self._countdown_end = 0.0
        self._wake_armed_at = 0.0
        self._last_housekeeping = 0.0
        self._last_cover_check = 0.0
        self._last_cover_rebuild = 0.0
        self._move_candidate = None
        self._display_signature: tuple = ()
        self._start_cursor = (0, 0)
        self._dim_snapshot: dict[str, int] = {}
        self._settings = SleepSettings()

        self._timer = QTimer(self)
        self._timer.setInterval(_TICK_MS)
        self._timer.timeout.connect(self._tick)

        self._powered_off = False
        gui = QGuiApplication.instance()
        gui.screenAdded.connect(self._handle_screens_changed)
        gui.screenRemoved.connect(self._handle_screens_changed)
        gui.primaryScreenChanged.connect(self._handle_screens_changed)

        leftover = engine.FakeSleepSession.load_leftover(state_path)
        if leftover is not None:
            if (leftover.monitor_contrast or leftover.monitors_powered_off) and hasattr(
                window, "end_sleep_dim"
            ):
                window.end_sleep_dim(
                    {}, contrast=leftover.monitor_contrast, powered_off=leftover.monitors_powered_off
                )
            resumed = leftover.stop()
            if resumed:
                self.notify(
                    "Fake sleep undone",
                    f"Resumed {resumed} app(s) left paused from the last session.",
                )

    # ---- public API --------------------------------------------------------------------------

    @property
    def is_active(self) -> bool:
        return self._phase != "idle"

    def request(self, mode: str = "") -> None:
        if self._phase == "sleeping":
            self.wake("button")
            return
        if self._phase == "countdown":
            self._cancel_countdown()
            return
        self._settings = deepcopy(self.get_config().sleep)
        self._mode = mode if mode in MODE_LABELS else self._settings.default_mode
        if hasattr(self.window, "close_all_popups"):
            self.window.close_all_popups()

        self._display_signature = engine.display_signature()
        if self._settings.countdown_seconds > 0:
            self._phase = "countdown"
            self._countdown_end = time.monotonic() + self._settings.countdown_seconds
            self._show_overlays(self._countdown_text(), opacity=0.82)
            self._arm_input(grace=0.6)
            self._timer.start()
        else:
            self._enter()

    def wake(self, reason: str = "input") -> None:
        if self._phase != "sleeping":
            return
        self._log(f"woke: {reason}")
        self._timer.stop()
        resumed = 0
        minutes = 0
        if self._session is not None:
            minutes = int((time.time() - self._session.started_at) // 60)
            resumed = self._session.stop(blocking=reason == "quiet")
            self._session = None
        if self._dim_snapshot and hasattr(self.window, "end_sleep_dim"):
            self.window.end_sleep_dim(self._dim_snapshot)
        self._dim_snapshot = {}
        self._close_overlays()
        self._phase = "idle"
        self.state_changed.emit(False)
        if reason not in ("quiet", "real_sleep"):
            label = MODE_LABELS.get(self._mode, "Sleep")
            detail = f"Resumed {resumed} app(s)" if resumed else "Nothing was paused"
            self.notify("Awake", f"{label} ended after {minutes} min. {detail}.")

    def shutdown(self) -> None:
        if self._phase == "countdown":
            self._cancel_countdown()
        self.wake("quiet")

    # ---- countdown ---------------------------------------------------------------------------

    def _countdown_text(self) -> str:
        remaining = max(0, int(round(self._countdown_end - time.monotonic() + 0.49)))
        return (
            f"{MODE_LABELS[self._mode]} in {remaining}…\n\n"
            "Press any key, click, or move the mouse to cancel."
        )

    def _cancel_countdown(self) -> None:
        self._timer.stop()
        self._close_overlays()
        self._phase = "idle"

    # ---- entering sleep ----------------------------------------------------------------------

    def _enter(self) -> None:
        self._timer.stop()
        settings = self._settings
        mode = self._mode

        if mode in ("real", "hibernate"):
            self._close_overlays()
            self._phase = "idle"
            QTimer.singleShot(250, lambda: self._do_os_sleep(mode))
            return

        self._phase = "sleeping"
        self.state_changed.emit(True)
        self._display_signature = engine.display_signature()
        self._log(f"entered {mode}; displays {self._display_signature}")
        self._session = engine.FakeSleepSession(self.state_path)
        self._session.active = True
        self._powered_off = False
        panel_dimmed_by_window = False
        if settings.dim_displays and hasattr(self.window, "begin_sleep_dim"):
            # The laptop screen is dimmed to 0% *before* any monitor is switched off, so when
            # Windows falls back to it, it comes up dark instead of flashing at full brightness.
            self._dim_snapshot, self._powered_off = self.window.begin_sleep_dim(
                settings.power_off_externals,
                remember=self._session.remember_monitor,
                before=self._session.dim_panel,
            )
            panel_dimmed_by_window = True

        if mode == "fake":
            report = self._session.start(
                keep_names=settings.keep_apps,
                keep_children=settings.keep_child_processes,
                others_action=settings.others_action,
                trim=settings.trim_memory,
                eco_kept=settings.eco_kept_apps,
                power_saver=settings.power_saver_overlay,
                lid_stays_awake=settings.stay_awake_lid_closed,
                saved_brightness=self._dim_snapshot,
            )
        else:  # screen_off: keep awake + black screen, apps untouched
            report = self._session.start(
                keep_names=[],
                keep_children=False,
                others_action="leave",
                trim=False,
                eco_kept=False,
                power_saver=False,
                lid_stays_awake=settings.stay_awake_lid_closed,
                saved_brightness=self._dim_snapshot,
            )

        if settings.dim_displays and not panel_dimmed_by_window:
            # The built-in laptop screen often isn't in the monitor list; dim it through WMI.
            threading.Thread(target=self._session.dim_panel, daemon=True).start()
        if settings.hide_taskbar:
            self._session.hide_taskbar()
        self._session.apply_asus(
            keyboard_off=settings.keyboard_light_off,
            whisper_fans=settings.whisper_fans,
            fan_after=settings.fan_after_wake,
        )

        hint = ""
        if settings.show_wake_hint:
            kept = ", ".join(settings.keep_apps) if mode == "fake" and settings.keep_apps else ""
            lines = [MODE_LABELS[mode]]
            if mode == "fake":
                lines.append(f"Paused {report.paused} · kept {report.kept}" + (f" ({kept})" if kept else ""))
            lines.append("Press any key or click to wake.")
            hint = "\n".join(lines)

        if settings.black_screen:
            if self._overlays:
                for overlay in self._overlays:
                    overlay.setWindowOpacity(1.0)
                    overlay.set_text(hint)
            else:
                self._show_overlays(hint, opacity=1.0)
            if hint:
                QTimer.singleShot(4000, lambda: [o.set_text("") for o in self._overlays])
        else:
            self._close_overlays()

        self._arm_input(grace=_WAKE_GRACE_SEC)
        self._last_housekeeping = time.monotonic()
        self._timer.start()

    def _do_os_sleep(self, mode: str) -> None:
        ok = engine.hibernate() if mode == "hibernate" else engine.real_sleep()
        if not ok:
            self.notify(
                MODE_LABELS[mode],
                "Windows refused. Hibernate may be turned off (powercfg /hibernate on)."
                if mode == "hibernate"
                else "Windows refused to sleep right now.",
            )

    def _handle_screens_changed(self, *_args) -> None:
        """Displays changed without anyone touching the PC, e.g. the monitor powered off and
        Windows fell back to the laptop screen. Stay asleep and re-cover everything."""
        if self._phase != "sleeping" or self._session is None:
            return
        # Windows moves the cursor onto the remaining screen; that isn't the user waking it.
        self._arm_input(grace=3.0)
        # Displays settle over a second or two: re-cover almost immediately, then again once
        # Qt and Windows have finished rearranging things.
        QTimer.singleShot(50, self._recover_cover)
        QTimer.singleShot(600, self._recover_cover)
        QTimer.singleShot(2500, self._recover_cover)

    def _recover_cover(self, rearm: bool = True) -> None:
        if self._phase != "sleeping" or self._session is None:
            return
        settings = self._settings
        if settings.black_screen:
            self._show_overlays("", opacity=1.0)
        if settings.dim_displays:
            threading.Thread(target=self._session.dim_panel, daemon=True).start()
        if self._session.taskbar_hidden:
            engine.set_taskbars_visible(False)
        if self._session.keyboard_level:
            engine.set_keyboard_backlight(0)
        if rearm:
            self._arm_input(grace=1.5)

    def _overlays_match_screens(self) -> bool:
        screens = {screen.geometry().getRect() for screen in QGuiApplication.screens()}
        covered = {overlay.geometry().getRect() for overlay in self._overlays}
        return screens <= covered

    # ---- overlays ----------------------------------------------------------------------------

    def _show_overlays(self, text: str, opacity: float) -> None:
        self._close_overlays()
        for screen in QGuiApplication.screens():
            overlay = _Blackout(screen.geometry(), text)
            overlay.setWindowOpacity(opacity)
            overlay.show()
            overlay.raise_()
            overlay.activateWindow()
            engine.force_foreground(int(overlay.winId()))
            self._overlays.append(overlay)

    def _close_overlays(self) -> None:
        for overlay in self._overlays:
            overlay.close()
        self._overlays = []

    # ---- input + housekeeping ----------------------------------------------------------------

    def _arm_input(self, grace: float) -> None:
        engine.any_key_or_button_down()  # clear "pressed since last call" bits
        self._start_cursor = engine.cursor_position()
        self._move_candidate = None
        self._wake_armed_at = time.monotonic() + grace

    def _input_detected(self, use_mouse_move: bool, threshold: int) -> str | None:
        """Why the user is waking it ("key 0x20", "mouse moved"), or None.

        A single cursor jump that then sits still is Windows relocating the cursor (a monitor
        turned off or the screen layout changed), not a person. Real mouse use keeps moving, so
        movement only counts once the cursor moves again after first passing the threshold."""
        now = time.monotonic()
        if now < self._wake_armed_at:
            engine.any_key_or_button_down()
            self._start_cursor = engine.cursor_position()
            self._move_candidate = None
            return None
        key = engine.pressed_key()
        if key is not None:
            return f"key 0x{key:02X}"
        if not use_mouse_move:
            return None
        x, y = engine.cursor_position()
        if self._move_candidate is None:
            sx, sy = self._start_cursor
            if abs(x - sx) + abs(y - sy) >= threshold:
                self._move_candidate = ((x, y), now)
            return None
        (cx, cy), since = self._move_candidate
        if abs(x - cx) + abs(y - cy) >= 3:
            return "mouse moved"
        if now - since > 1.0:
            self._log(f"ignored a one-off cursor jump to {(x, y)}")
            self._start_cursor = (x, y)
            self._move_candidate = None
        return None

    def _log(self, message: str) -> None:
        """Short diary of what fake sleep did and why it ended (sleep_log.txt next to config)."""
        path = self.state_path.with_name("sleep_log.txt")
        try:
            if path.exists() and path.stat().st_size > 200_000:
                path.write_text(path.read_text(encoding="utf-8")[-100_000:], encoding="utf-8")
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}\n")
        except OSError:
            pass

    def _tick(self) -> None:
        settings = self._settings
        if self._phase == "countdown":
            if self._input_detected(True, 8) or engine.display_signature() != self._display_signature:
                self._cancel_countdown()
                return
            if time.monotonic() >= self._countdown_end:
                self._enter()
                return
            for overlay in self._overlays:
                overlay.set_text(self._countdown_text())
            return

        if self._phase != "sleeping":
            self._timer.stop()
            return

        # Display changes first: Windows switching screens also throws the cursor around.
        signature = engine.display_signature()
        if signature != self._display_signature:
            self._log(f"displays changed {self._display_signature} -> {signature}; staying asleep")
            self._display_signature = signature
            self._handle_screens_changed()
            return

        reason = self._input_detected(settings.wake_on_mouse_move, settings.mouse_move_threshold_px)
        if reason:
            self.wake(reason)
            return

        now = time.monotonic()
        if now - self._last_cover_check >= 1.0:
            # Explorer can pop the taskbar back (notifications, display changes); keep it hidden
            # and keep the blackout on top.
            self._last_cover_check = now
            if self._session is not None and self._session.taskbar_hidden:
                engine.set_taskbars_visible(False)
            if (
                settings.black_screen
                and now - self._last_cover_rebuild >= 10.0
                and not self._overlays_match_screens()
            ):
                # A screen slipped past the signals. Re-cover, but never delay waking here.
                self._last_cover_rebuild = now
                self._recover_cover(rearm=False)
                return
            for overlay in self._overlays:
                overlay.raise_()

        if now - self._last_housekeeping < _HOUSEKEEPING_SEC:
            return
        self._last_housekeeping = now
        self._housekeeping()

    def _housekeeping(self) -> None:
        settings = self._settings
        session = self._session
        if session is None:
            return

        if session.keyboard_level:
            engine.set_keyboard_backlight(0)  # MyASUS sometimes turns it back on
        if self._mode == "fake" and settings.pause_new_apps:
            session.catch_new_processes(
                settings.keep_apps,
                settings.keep_child_processes,
                settings.others_action,
                settings.trim_memory,
            )

        on_battery, percent = engine.battery_status()
        if (
            settings.battery_guard_percent > 0
            and on_battery
            and percent is not None
            and percent <= settings.battery_guard_percent
        ):
            self._fall_into_real_sleep()
            return

        if settings.real_sleep_after_minutes > 0:
            elapsed_min = (time.time() - session.started_at) / 60.0
            if elapsed_min >= settings.real_sleep_after_minutes:
                self._fall_into_real_sleep()

    def _fall_into_real_sleep(self) -> None:
        self.wake("real_sleep")
        QTimer.singleShot(500, lambda: self._do_os_sleep("real"))


# --------------------------------------------------------------------------------------------
# Settings popup
# --------------------------------------------------------------------------------------------


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("hint")
    label.setWordWrap(True)
    return label


def _spin(minimum: int, maximum: int, suffix: str, special: str = "") -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    spin.setSuffix(suffix)
    if special:
        spin.setSpecialValueText(special)
    spin.setFixedWidth(110)
    return spin


class SleepSettingsDialog(QDialog):
    def __init__(self, current_config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sleep Settings")
        self.setObjectName("sleepSettingsDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setMinimumWidth(600)

        self._source_config = deepcopy(current_config)
        self.updated_config: AppConfig | None = None
        sleep = self._source_config.sleep

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 14)
        root.setSpacing(8)
        self.title_bar = GlassTitleBar("Sleep", self.reject)
        root.addWidget(self.title_bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_row = QHBoxLayout()
        scroll_row.setContentsMargins(16, 0, 8, 0)
        scroll_row.addWidget(scroll)
        root.addLayout(scroll_row, stretch=1)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(6)
        scroll.setWidget(content)

        # -- Sleep button --------------------------------------------------------------------
        button_box = QGroupBox("Sleep button")
        grid = QGridLayout(button_box)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("Clicking it does"), 0, 0)
        self.mode_combo = QComboBox()
        for key, label in MODE_LABELS.items():
            self.mode_combo.addItem(label, key)
        grid.addWidget(self.mode_combo, 0, 1)
        grid.addWidget(QLabel("Countdown"), 0, 2)
        self.countdown_spin = _spin(0, 60, " s", "None")
        grid.addWidget(self.countdown_spin, 0, 3)
        self.mode_hint = _hint("")
        grid.addWidget(self.mode_hint, 1, 0, 1, 4)
        grid.addWidget(_hint("The ▾ arrow next to the moon always lets you pick a different mode."), 2, 0, 1, 4)
        grid.setColumnStretch(1, 1)
        layout.addWidget(button_box)

        # -- Apps to keep --------------------------------------------------------------------
        keep_box = QGroupBox("Fake sleep: keep these apps running")
        keep_layout = QVBoxLayout(keep_box)
        keep_layout.setSpacing(6)
        keep_layout.addWidget(
            _hint(
                "Tick your browser (for extensions) and anything else that must keep working. "
                "Windows' own processes (Explorer, audio, Wi-Fi, security) always keep running "
                "and aren't listed."
            )
        )
        self.apps_list = QListWidget()
        self.apps_list.setMinimumHeight(170)
        theme = active_theme()
        tint = "255,255,255" if theme.dark else "0,0,0"
        self.apps_list.setStyleSheet(
            f"QListWidget {{ background: rgba({tint},0.06); color: {theme.fg};"
            f" border: 1px solid rgba({tint},0.14); border-radius: 10px; padding: 4px; }}"
            f" QListWidget::item {{ padding: 3px 2px; border-radius: 6px; }}"
            f" QListWidget::item:selected {{ background: rgba({tint},0.12); color: {theme.fg}; }}"
        )
        keep_layout.addWidget(self.apps_list)
        add_row = QHBoxLayout()
        self.add_edit = QLineEdit()
        self.add_edit.setPlaceholderText("Add an app by name, e.g. chrome or Discord")
        add_row.addWidget(self.add_edit, stretch=1)
        self.add_button = QPushButton("Add")
        add_row.addWidget(self.add_button)
        self.refresh_button = QPushButton("Refresh list")
        add_row.addWidget(self.refresh_button)
        keep_layout.addLayout(add_row)
        self.children_check = QCheckBox("Also keep their helper processes (native hosts, updaters, crash handlers)")
        keep_layout.addWidget(self.children_check)
        self.eco_kept_check = QCheckBox("Run kept apps in efficiency mode (less CPU, less heat)")
        keep_layout.addWidget(self.eco_kept_check)
        layout.addWidget(keep_box)

        # -- Everything else -----------------------------------------------------------------
        others_box = QGroupBox("Fake sleep: every other app")
        others_grid = QGridLayout(others_box)
        others_grid.setVerticalSpacing(6)
        others_grid.addWidget(QLabel("What happens to them"), 0, 0)
        self.others_combo = QComboBox()
        for key, label in OTHERS_LABELS.items():
            self.others_combo.addItem(label, key)
        others_grid.addWidget(self.others_combo, 0, 1)
        self.pause_new_check = QCheckBox("Also catch apps that open while asleep")
        others_grid.addWidget(self.pause_new_check, 1, 0, 1, 2)
        self.trim_check = QCheckBox("Free up their memory (they reload it on wake)")
        others_grid.addWidget(self.trim_check, 2, 0, 1, 2)
        others_grid.setColumnStretch(1, 1)
        layout.addWidget(others_box)

        # -- Screen + power ------------------------------------------------------------------
        middle_row = QHBoxLayout()
        screen_box = QGroupBox("Screen")
        screen_layout = QVBoxLayout(screen_box)
        self.black_check = QCheckBox("Black out every screen")
        self.taskbar_check = QCheckBox("Hide the taskbar on every screen")
        self.dim_check = QCheckBox("Every display to minimum brightness")
        self.dim_check.setToolTip("Laptop screen and DDC/CI monitors go to 0%, restored on wake.")
        self.power_off_check = QCheckBox("Turn external monitors off (DDC/CI)")
        self.power_off_check.setToolTip(
            "Switches DDC/CI monitors off like their power button and back on when you wake. "
            "If the monitor disconnects and Windows falls back to the laptop screen, fake sleep "
            "blacks that out again and keeps sleeping. With the lid closed, also turn on "
            "'Stay awake when the lid is closed', or Windows will really sleep once no screen is "
            "left. If the monitor stays off after waking, press its power button."
        )
        self.hint_check = QCheckBox("Show a short status message")
        for widget in (
            self.black_check,
            self.taskbar_check,
            self.dim_check,
            self.power_off_check,
            self.hint_check,
        ):
            screen_layout.addWidget(widget)
        screen_layout.addStretch(1)
        middle_row.addWidget(screen_box)

        power_box = QGroupBox("Power")
        power_layout = QVBoxLayout(power_box)
        self.overlay_check = QCheckBox("Switch to best power efficiency")
        self.lid_check = QCheckBox("Stay awake when the lid is closed")
        self.lid_check.setToolTip(
            "Temporarily sets 'When I close the lid' to 'Do nothing', and puts it back on wake. "
            "Don't put the laptop in a bag like this: it stays on and can get hot."
        )
        for widget in (self.overlay_check, self.lid_check):
            power_layout.addWidget(widget)
        power_layout.addWidget(_hint("Lid option: don't bag it, it stays on."))
        power_layout.addStretch(1)
        middle_row.addWidget(power_box)
        layout.addLayout(middle_row)

        # -- ASUS ----------------------------------------------------------------------------
        asus_box = QGroupBox("ASUS laptop")
        asus_grid = QGridLayout(asus_box)
        asus_grid.setVerticalSpacing(6)
        self.keyboard_check = QCheckBox("Turn the keyboard backlight off")
        asus_grid.addWidget(self.keyboard_check, 0, 0, 1, 2)
        self.whisper_check = QCheckBox("Switch fans to Whisper mode")
        asus_grid.addWidget(self.whisper_check, 1, 0, 1, 2)
        asus_grid.addWidget(QLabel("After waking, fans go to"), 2, 0)
        self.fan_after_combo = QComboBox()
        for key, label in (
            ("restore", "Whatever it was before"),
            ("standard", "Standard"),
            ("performance", "Performance"),
            ("whisper", "Stay in Whisper"),
        ):
            self.fan_after_combo.addItem(label, key)
        asus_grid.addWidget(self.fan_after_combo, 2, 1)
        asus_grid.setColumnStretch(1, 1)
        if not engine.asus_available():
            asus_box.setEnabled(False)
            asus_grid.addWidget(_hint("No ASUS control driver found on this PC."), 3, 0, 1, 2)
        layout.addWidget(asus_box)

        # -- Wake + safety -------------------------------------------------------------------
        bottom_row = QHBoxLayout()
        wake_box = QGroupBox("Waking up")
        wake_grid = QGridLayout(wake_box)
        wake_grid.addWidget(_hint("Any key or mouse click always wakes it."), 0, 0, 1, 2)
        self.mouse_check = QCheckBox("Mouse movement wakes too")
        wake_grid.addWidget(self.mouse_check, 1, 0, 1, 2)
        wake_grid.addWidget(QLabel("Ignore movement under"), 2, 0)
        self.threshold_spin = _spin(1, 2000, " px")
        wake_grid.addWidget(self.threshold_spin, 2, 1)
        bottom_row.addWidget(wake_box)

        safety_box = QGroupBox("Safety nets")
        safety_grid = QGridLayout(safety_box)
        safety_grid.addWidget(QLabel("Real sleep after"), 0, 0)
        self.real_after_spin = _spin(0, 24 * 60, " min", "Never")
        safety_grid.addWidget(self.real_after_spin, 0, 1)
        safety_grid.addWidget(QLabel("Real sleep below battery"), 1, 0)
        self.battery_spin = _spin(0, 90, " %", "Off")
        safety_grid.addWidget(self.battery_spin, 1, 1)
        safety_grid.addWidget(_hint("Applies to fake sleep and screen-off."), 2, 0, 1, 2)
        bottom_row.addWidget(safety_box)
        layout.addLayout(bottom_row)
        layout.addStretch(1)

        # -- Footer --------------------------------------------------------------------------
        footer = QHBoxLayout()
        footer.setContentsMargins(16, 0, 16, 0)
        standby = "Modern Standby laptop" if not engine.supports_s3_sleep() else "Classic sleep PC"
        self.status_label = _hint(f"{standby}. Fake sleep keeps Wi-Fi on by never letting Windows sleep.")
        footer.addWidget(self.status_label, stretch=1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        save = QPushButton("Save")
        save.setObjectName("primary")
        save.clicked.connect(self._save_and_close)
        footer.addWidget(save)
        root.addLayout(footer)

        # -- wiring + values -----------------------------------------------------------------
        self.mode_combo.currentIndexChanged.connect(self._update_mode_hint)
        self.mouse_check.toggled.connect(self.threshold_spin.setEnabled)
        self.add_button.clicked.connect(self._add_by_name)
        self.add_edit.returnPressed.connect(self._add_by_name)
        self.refresh_button.clicked.connect(lambda _=False: self._populate_apps(self._checked_names()))

        self._set_combo(self.mode_combo, sleep.default_mode)
        self.countdown_spin.setValue(sleep.countdown_seconds)
        self.children_check.setChecked(sleep.keep_child_processes)
        self.eco_kept_check.setChecked(sleep.eco_kept_apps)
        self._set_combo(self.others_combo, sleep.others_action)
        self.pause_new_check.setChecked(sleep.pause_new_apps)
        self.trim_check.setChecked(sleep.trim_memory)
        self.black_check.setChecked(sleep.black_screen)
        self.taskbar_check.setChecked(sleep.hide_taskbar)
        self.dim_check.setChecked(sleep.dim_displays)
        self.power_off_check.setChecked(sleep.power_off_externals)
        self.hint_check.setChecked(sleep.show_wake_hint)
        self.keyboard_check.setChecked(sleep.keyboard_light_off)
        self.whisper_check.setChecked(sleep.whisper_fans)
        self._set_combo(self.fan_after_combo, sleep.fan_after_wake)
        self.whisper_check.toggled.connect(self.fan_after_combo.setEnabled)
        self.fan_after_combo.setEnabled(sleep.whisper_fans)
        self.overlay_check.setChecked(sleep.power_saver_overlay)
        self.lid_check.setChecked(sleep.stay_awake_lid_closed)
        self.mouse_check.setChecked(sleep.wake_on_mouse_move)
        self.threshold_spin.setValue(sleep.mouse_move_threshold_px)
        self.threshold_spin.setEnabled(sleep.wake_on_mouse_move)
        self.real_after_spin.setValue(sleep.real_sleep_after_minutes)
        self.battery_spin.setValue(sleep.battery_guard_percent)
        self._update_mode_hint()
        self._populate_apps(sleep.keep_apps)

    # ---- helpers -----------------------------------------------------------------------------

    @staticmethod
    def _set_combo(combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        combo.setCurrentIndex(max(0, index))

    def _update_mode_hint(self) -> None:
        self.mode_hint.setText(MODE_DESCRIPTIONS.get(self.mode_combo.currentData(), ""))

    def _checked_names(self) -> list[str]:
        names: list[str] = []
        for row in range(self.apps_list.count()):
            item = self.apps_list.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                names.append(str(item.data(Qt.ItemDataRole.UserRole)))
        return names

    def _populate_apps(self, checked: list[str]) -> None:
        wanted = {name.lower() for name in checked}
        self.apps_list.clear()
        seen: set[str] = set()
        try:
            apps = engine.running_apps()
        except OSError:
            apps = []
        for app in apps:
            seen.add(app.name.lower())
            plural = "es" if app.count != 1 else ""
            self._add_item(
                app.name,
                f"{app.name}   ·   {app.count} process{plural}, {app.memory_mb:.0f} MB",
                app.name.lower() in wanted,
            )
        for name in checked:
            if name.lower() not in seen:
                self._add_item(name, f"{name}   ·   not running", True, top=True)

    def _add_item(self, name: str, text: str, checked: bool, top: bool = False) -> None:
        item = QListWidgetItem(text)
        item.setData(Qt.ItemDataRole.UserRole, name)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        if top:
            self.apps_list.insertItem(0, item)
        else:
            self.apps_list.addItem(item)

    def _add_by_name(self) -> None:
        name = self.add_edit.text().strip().removesuffix(".exe").removesuffix(".EXE")
        if not name:
            return
        for row in range(self.apps_list.count()):
            item = self.apps_list.item(row)
            if str(item.data(Qt.ItemDataRole.UserRole)).lower() == name.lower():
                item.setCheckState(Qt.CheckState.Checked)
                self.apps_list.scrollToItem(item)
                self.add_edit.clear()
                return
        self._add_item(name, f"{name}   ·   not running", True, top=True)
        self.add_edit.clear()

    def _save_and_close(self) -> None:
        updated = deepcopy(self._source_config)
        sleep = updated.sleep
        sleep.default_mode = str(self.mode_combo.currentData())
        sleep.countdown_seconds = self.countdown_spin.value()
        sleep.keep_apps = self._checked_names()
        sleep.keep_child_processes = self.children_check.isChecked()
        sleep.eco_kept_apps = self.eco_kept_check.isChecked()
        sleep.others_action = str(self.others_combo.currentData())
        sleep.pause_new_apps = self.pause_new_check.isChecked()
        sleep.trim_memory = self.trim_check.isChecked()
        sleep.black_screen = self.black_check.isChecked()
        sleep.dim_displays = self.dim_check.isChecked()
        sleep.hide_taskbar = self.taskbar_check.isChecked()
        sleep.power_off_externals = self.power_off_check.isChecked()
        sleep.show_wake_hint = self.hint_check.isChecked()
        sleep.keyboard_light_off = self.keyboard_check.isChecked()
        sleep.whisper_fans = self.whisper_check.isChecked()
        sleep.fan_after_wake = str(self.fan_after_combo.currentData())
        sleep.power_saver_overlay = self.overlay_check.isChecked()
        sleep.stay_awake_lid_closed = self.lid_check.isChecked()
        sleep.wake_on_mouse_move = self.mouse_check.isChecked()
        sleep.mouse_move_threshold_px = self.threshold_spin.value()
        sleep.real_sleep_after_minutes = self.real_after_spin.value()
        sleep.battery_guard_percent = self.battery_spin.value()
        self.updated_config = updated
        self.accept()

    # ---- window chrome -----------------------------------------------------------------------

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_backdrop(self)
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            height = min(860, available.height() - 40)
            self.resize(max(self.width(), 640), height)
            self.move(
                available.right() - self.width() - 12,
                available.bottom() - self.height() - 12,
            )

    def paintEvent(self, event) -> None:  # type: ignore[override]
        del event
        painter = QPainter(self)
        paint_glass(self, painter)
        painter.end()
