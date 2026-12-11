# Remote Monitor Controller

A Windows tray app for controlling external monitors over DDC/CI (and your built-in display) from a frosted-glass popup. Brightness follows the sun, an ambient light sensor, or your hand on the slider.

## Highlights
- **Glass UI.** Translucent popup and settings windows with an optional Windows 11 acrylic blur, five themes (Midnight, Aurora, Graphite, Frost, Dune), glowing gradient sliders and smooth fade/slide animations.
- **Instant and responsive.** The popup opens immediately. Monitor detection and DDC/CI writes happen in the background, and rapid slider drags are coalesced so the hardware only receives the latest value.
- **Linked or per-monitor brightness.** One slider for every display, or one per monitor.
- **Auto Light.** Ambient light sensor with smoothing and step limits (linked: all displays, unlinked: the computer display).
- **Sunrise/sunset scheduling.** Drag points on a day graph, per-display curves, fixed-time or sun-relative anchors with offsets, gradual transitions and a one-click preset curve.
- **Picture controls.** Contrast, sharpness, RGB gain, black level and other VCP sliders your monitor reports.
- **Location.** Detected automatically from your IP, or enter latitude/longitude manually in Settings (manual coordinates are never overwritten).
- **Sleep button (moon icon).** Click for your default mode, or use the ▾ arrow / tray menu to pick one:
  - **Fake sleep** looks asleep (black screen, displays dimmed to 0%) but keeps Wi-Fi and the apps you choose running, e.g. a browser so its extensions keep working. Every other app in your session is paused (or slowed down, your choice) and resumed when you press a key or click.
  - **Sleep** / **Hibernate**: the normal Windows ones.
  - **Screen off only**: black screen and stay awake, apps untouched.

## Sleep settings
Open them from the ▾ arrow next to the moon, or the tray menu → Sleep → Sleep settings…
- Default mode for the button, and a cancelable countdown.
- Apps to keep running (picked from what's running, or typed by name), plus their helper processes. Windows' own processes (Explorer, audio, Wi-Fi, security) are never paused.
- What happens to every other app: pause (lowest power), efficiency mode, or leave alone; catch apps that open while asleep; free their memory.
- Screen blackout, hidden taskbar, every display to minimum brightness, status message. Optionally switch external monitors off over DDC/CI; if Windows then falls back to the laptop screen, that gets blacked out too. Some monitors need their power button pressed after waking.
- ASUS laptops: keyboard backlight off and fans to Whisper while asleep, restored on wake.
- Windows' best power efficiency mode while asleep. Optional "stay awake with the lid closed" (put back on wake; don't bag the laptop like this).
- Wake on key/click (always) and optionally mouse movement past a threshold.
- Safety nets: fall into real sleep after N minutes, or when the battery drops below N%.

Fake sleep writes what it changed to `sleep_state.json` next to the config before changing anything, so if the app crashes or is killed while fake sleeping, starting it again resumes every paused app and puts your power settings back. `sleep_log.txt` in the same folder records when fake sleep started, display changes, and what woke it.

## Requirements
- Windows 10/11 (the acrylic blur needs Windows 11 22H2 or newer; older systems use the built-in translucent glass instead)
- Python 3.10+
- For external monitors, enable DDC/CI in the monitor's on-screen menu

## Install
```powershell
git clone https://github.com/Frenchbear1/Remote-Monitor-Controller.git
cd Remote-Monitor-Controller
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run
```powershell
.venv\Scripts\Activate.ps1
python main.py
```

The app lives in the system tray. Click the tray icon to open the popup; right-click for refresh / apply schedule / quit.

## Build the executable
```powershell
pip install pyinstaller
pyinstaller Remote-Monitor-Controller.spec
```
The result is written to `dist\Remote-Monitor-Controller.exe`.

## Settings
- **Appearance:** pick a theme; changes preview live and are discarded if you cancel.
- **General:** launch at Windows startup, and toggle the frosted blur if it looks wrong on your system.
- **Picture controls:** open monitor-specific sliders detected through DDC/CI (use *Deep scan* to ask the monitor for its full capability list).
- **Scheduling:** enable the schedule, choose gradual transitions, set your location, then edit the curve.
  - Double-click the graph to add a point, drag points to change time and brightness.
  - Each point targets `Display 1`, `Display 2` or `Both`, anchored to `sunrise`, `sunset` or a specific time (with an offset).
  - The first two detected displays map to `Display 1` and `Display 2`.

## Notes
- Settings are stored in `%APPDATA%\BrightnessTrayScheduler\config.json` (the folder name is kept so existing settings carry over).
- Startup registration uses `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`.
- If a monitor stops responding, an inline message names the display; check that DDC/CI is enabled in its menu.
