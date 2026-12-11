from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


AnchorType = Literal["sunrise", "sunset", "time"]
RuleTarget = Literal["display1", "display2", "both"]


def clamp_brightness(value: int | float) -> int:
    return max(0, min(100, int(round(value))))


@dataclass
class ScheduleRule:
    anchor: AnchorType
    offset_minutes: int
    brightness: int
    target: RuleTarget = "both"
    specific_time: str | None = None


def default_schedule_rules() -> list[ScheduleRule]:
    return [
        ScheduleRule(anchor="sunrise", offset_minutes=-60, brightness=50, target="both"),
        ScheduleRule(anchor="sunrise", offset_minutes=-30, brightness=75, target="both"),
        ScheduleRule(anchor="sunrise", offset_minutes=0, brightness=100, target="both"),
        ScheduleRule(anchor="sunset", offset_minutes=0, brightness=100, target="both"),
        ScheduleRule(anchor="sunset", offset_minutes=30, brightness=75, target="both"),
        ScheduleRule(anchor="sunset", offset_minutes=60, brightness=50, target="both"),
    ]


@dataclass
class ScheduleSettings:
    enabled: bool = False
    gradual: bool = True
    auto_location: bool = True
    latitude: float | None = None
    longitude: float | None = None
    rules: list[ScheduleRule] = field(default_factory=default_schedule_rules)


SleepMode = Literal["fake", "real", "hibernate", "screen_off"]
OthersAction = Literal["pause", "throttle", "leave"]

SLEEP_MODES: tuple[str, ...] = ("fake", "real", "hibernate", "screen_off")
OTHERS_ACTIONS: tuple[str, ...] = ("pause", "throttle", "leave")


@dataclass
class SleepSettings:
    # What the Sleep button does on a plain click.
    default_mode: SleepMode = "fake"
    countdown_seconds: int = 3

    # Fake sleep: which apps keep running (process names without .exe).
    keep_apps: list[str] = field(default_factory=lambda: ["vivaldi"])
    keep_child_processes: bool = True
    others_action: OthersAction = "pause"
    pause_new_apps: bool = True
    trim_memory: bool = True
    eco_kept_apps: bool = True

    # Screen.
    black_screen: bool = True
    hide_taskbar: bool = True
    dim_displays: bool = True
    power_off_externals: bool = False
    show_wake_hint: bool = True

    # ASUS laptops.
    keyboard_light_off: bool = True
    whisper_fans: bool = True
    fan_after_wake: str = "restore"  # restore | standard | performance | whisper

    # Power.
    power_saver_overlay: bool = True
    stay_awake_lid_closed: bool = False

    # Waking up.
    wake_on_mouse_move: bool = True
    mouse_move_threshold_px: int = 40

    # Safety nets (0 = off).
    real_sleep_after_minutes: int = 0
    battery_guard_percent: int = 15


@dataclass
class AppConfig:
    version: int = 1
    theme: str = "dark"
    link_mode: bool = True
    ambient_auto_enabled: bool = False
    last_global_brightness: int = 100
    monitor_levels: dict[str, int] = field(default_factory=dict)
    startup_enabled: bool = True
    blur_enabled: bool = True
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    sleep: SleepSettings = field(default_factory=SleepSettings)
