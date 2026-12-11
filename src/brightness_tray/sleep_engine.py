"""Windows plumbing for the Sleep button: fake sleep, real sleep, hibernate.

Fake sleep pauses (suspends) every app in your desktop session except the ones you chose to keep,
leaves Windows' own background services alone, keeps the PC awake so Wi-Fi stays connected, and
can switch Windows to its most power-efficient mode. Everything it changes is written to a small
state file first, so a crash or a forced quit can always be undone the next time the app starts.

Only processes in the current user's session are touched. Services and system processes live in
session 0 or belong to SYSTEM, so a normal (non-admin) app cannot pause them anyway.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

IS_WINDOWS = sys.platform == "win32"

# Never paused: the Windows shell, input, audio, security and session plumbing. Pausing any of
# these makes the desktop hang or stops Windows from waking up cleanly.
ALWAYS_KEEP: frozenset[str] = frozenset(
    name.lower()
    for name in (
        "System", "Idle", "Registry", "smss", "csrss", "wininit", "winlogon", "services",
        "lsass", "LsaIso", "svchost", "dwm", "fontdrvhost", "sihost", "ctfmon", "explorer",
        "taskhostw", "RuntimeBroker", "dllhost", "conhost", "OpenConsole", "ShellHost",
        "ShellExperienceHost", "StartMenuExperienceHost", "SearchHost", "SearchApp",
        "SearchIndexer", "TextInputHost", "TabTip", "LockApp", "LogonUI", "consent",
        "ApplicationFrameHost", "SecurityHealthSystray", "SecurityHealthService",
        "DefenderSessionHelper", "MsMpEng", "smartscreen", "CHXSmartScreen", "UserOOBEBroker",
        "audiodg", "Taskmgr", "WUDFHost", "RtkAudUService64", "DAX3API",
        "CredentialUIBroker", "CredentialEnrollmentManager", "WmiPrvSE", "spoolsv",
        "AggregatorHost", "MoUsoCoreWorker", "backgroundTaskHost", "SystemSettingsBroker",
        "WindowsTerminal", "wlanext", "dasHost", "NisSrv", "MemCompression",
    )
)

# Windows "best power efficiency" power mode (the slider in Settings > System > Power).
BEST_EFFICIENCY_OVERLAY = "961cc777-2547-4f9d-8174-7d86181b8a7a"

PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SET_INFORMATION = 0x0200
PROCESS_SET_QUOTA = 0x0100
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _powrprof = ctypes.WinDLL("powrprof")

    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _kernel32.SetThreadExecutionState.restype = wintypes.DWORD
    _kernel32.SetThreadExecutionState.argtypes = (wintypes.DWORD,)
    _kernel32.GetPriorityClass.restype = wintypes.DWORD
    _kernel32.GetPriorityClass.argtypes = (wintypes.HANDLE,)
    _kernel32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _ntdll.NtSuspendProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtSuspendProcess.restype = ctypes.c_long
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.restype = ctypes.c_long
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    _user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    _user32.GetCursorPos.argtypes = (ctypes.c_void_p,)
    _user32.FindWindowExW.restype = wintypes.HWND
    _user32.FindWindowExW.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    _user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    _user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )
    _user32.EnumDisplayMonitors.argtypes = (wintypes.HDC, ctypes.c_void_p, _MONITORENUMPROC, wintypes.LPARAM)
    _kernel32.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.c_void_p)
    _kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
    _kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
    _kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.c_void_p,) * 4
    _kernel32.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD)
    _kernel32.K32EmptyWorkingSet.argtypes = (wintypes.HANDLE,)
    _kernel32.SetProcessInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _kernel32.GetSystemPowerStatus.argtypes = (ctypes.c_void_p,)
    _powrprof.CallNtPowerInformation.argtypes = (
        ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
    )
    _powrprof.CallNtPowerInformation.restype = ctypes.c_long
    _powrprof.SetSuspendState.argtypes = (wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN)
    _powrprof.SetSuspendState.restype = wintypes.BOOLEAN
    _kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    _powrprof.PowerGetActiveScheme.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _powrprof.PowerSetActiveScheme.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    for _fn in ("PowerReadACValueIndex", "PowerReadDCValueIndex"):
        getattr(_powrprof, _fn).argtypes = (ctypes.c_void_p,) * 5
    for _fn in ("PowerWriteACValueIndex", "PowerWriteDCValueIndex"):
        getattr(_powrprof, _fn).argtypes = (ctypes.c_void_p,) * 4 + (wintypes.DWORD,)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_text(cls, text: str) -> "_GUID":
        import uuid

        raw = uuid.UUID(text).bytes_le
        guid = cls()
        ctypes.memmove(ctypes.byref(guid), raw, 16)
        return guid

    def to_text(self) -> str:
        import uuid

        return str(uuid.UUID(bytes_le=ctypes.string_at(ctypes.addressof(self), 16)))


# --------------------------------------------------------------------------------------------
# Processes
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    parent_pid: int
    name: str  # without ".exe"
    session_id: int


def _open(pid: int, access: int):
    if not IS_WINDOWS:
        return None
    handle = _kernel32.OpenProcess(access, False, pid)
    return handle or None


def _close(handle) -> None:
    if handle:
        _kernel32.CloseHandle(handle)


def session_of(pid: int) -> int:
    if not IS_WINDOWS:
        return -1
    session = wintypes.DWORD()
    if _kernel32.ProcessIdToSessionId(pid, ctypes.byref(session)):
        return int(session.value)
    return -1


def list_processes() -> list[ProcessInfo]:
    if not IS_WINDOWS:
        return []
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return []
    processes: list[ProcessInfo] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            exe = entry.szExeFile
            name = exe[:-4] if exe.lower().endswith(".exe") else exe
            pid = int(entry.th32ProcessID)
            processes.append(
                ProcessInfo(
                    pid=pid,
                    parent_pid=int(entry.th32ParentProcessID),
                    name=name,
                    session_id=session_of(pid),
                )
            )
            ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _close(snapshot)
    return processes


def creation_time(pid: int) -> int:
    """Process start time (FILETIME ticks); used to tell a paused app from a reused PID."""
    handle = _open(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return 0
    try:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not _kernel32.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return 0
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        _close(handle)


def memory_mb(pid: int) -> float:
    handle = _open(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return 0.0
    try:
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if _kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize / (1024 * 1024)
        return 0.0
    finally:
        _close(handle)


def suspend_process(pid: int) -> bool:
    handle = _open(pid, PROCESS_SUSPEND_RESUME)
    if not handle:
        return False
    try:
        return _ntdll.NtSuspendProcess(handle) == 0
    finally:
        _close(handle)


def resume_process(pid: int) -> bool:
    handle = _open(pid, PROCESS_SUSPEND_RESUME)
    if not handle:
        return False
    try:
        return _ntdll.NtResumeProcess(handle) == 0
    finally:
        _close(handle)


def trim_memory(pid: int) -> bool:
    handle = _open(pid, PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_QUOTA)
    if not handle:
        return False
    try:
        return bool(_kernel32.K32EmptyWorkingSet(handle))
    finally:
        _close(handle)


def set_efficiency_mode(pid: int, enabled: bool) -> bool:
    """Windows 11 "Efficiency mode" (EcoQoS): lower clocks, lower priority scheduling."""
    handle = _open(pid, PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return False
    try:
        state = _PROCESS_POWER_THROTTLING_STATE(1, 1 if enabled else 0, 1 if enabled else 0)
        process_power_throttling = 4
        return bool(
            _kernel32.SetProcessInformation(
                handle, process_power_throttling, ctypes.byref(state), ctypes.sizeof(state)
            )
        )
    finally:
        _close(handle)


def get_priority(pid: int) -> int:
    handle = _open(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return 0
    try:
        return int(_kernel32.GetPriorityClass(handle))
    finally:
        _close(handle)


def set_priority(pid: int, priority_class: int) -> bool:
    if not priority_class:
        return False
    handle = _open(pid, PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return False
    try:
        return bool(_kernel32.SetPriorityClass(handle, priority_class))
    finally:
        _close(handle)


@dataclass
class ProcessPlan:
    keep: list[ProcessInfo] = field(default_factory=list)  # user-chosen apps (and their children)
    targets: list[ProcessInfo] = field(default_factory=list)  # everything that gets paused/throttled


def _ancestors(pid: int, by_pid: dict[int, ProcessInfo]) -> set[int]:
    seen: set[int] = set()
    current = by_pid.get(pid)
    while current is not None and current.pid not in seen:
        seen.add(current.pid)
        current = by_pid.get(current.parent_pid)
    return seen


def plan_processes(
    keep_names: Iterable[str],
    keep_children: bool = True,
    processes: list[ProcessInfo] | None = None,
) -> ProcessPlan:
    processes = processes if processes is not None else list_processes()
    own_pid = os.getpid()
    own_session = session_of(own_pid)
    by_pid = {proc.pid: proc for proc in processes}
    wanted = {name.strip().lower().removesuffix(".exe") for name in keep_names if name.strip()}

    protected = _ancestors(own_pid, by_pid) | {0, 4, own_pid}
    kept_pids = {proc.pid for proc in processes if proc.name.lower() in wanted}

    if keep_children and kept_pids:
        children: dict[int, list[int]] = {}
        for proc in processes:
            children.setdefault(proc.parent_pid, []).append(proc.pid)
        stack = list(kept_pids)
        while stack:
            parent = stack.pop()
            for child in children.get(parent, ()):
                if child not in kept_pids and child != parent:
                    kept_pids.add(child)
                    stack.append(child)

    plan = ProcessPlan()
    for proc in processes:
        if proc.session_id != own_session or proc.pid in protected:
            continue
        if proc.name.lower() in ALWAYS_KEEP:
            continue
        if proc.pid in kept_pids:
            plan.keep.append(proc)
        else:
            plan.targets.append(proc)
    return plan


@dataclass
class AppSummary:
    name: str
    count: int
    memory_mb: float


def running_apps() -> list[AppSummary]:
    """Apps the user could choose to keep awake, largest first (system processes hidden)."""
    plan = plan_processes(keep_names=(), keep_children=False)
    grouped: dict[str, AppSummary] = {}
    for proc in plan.targets:
        key = proc.name.lower()
        summary = grouped.get(key)
        if summary is None:
            summary = grouped[key] = AppSummary(proc.name, 0, 0.0)
        summary.count += 1
        summary.memory_mb += memory_mb(proc.pid)
    return sorted(grouped.values(), key=lambda item: item.memory_mb, reverse=True)


# --------------------------------------------------------------------------------------------
# Power
# --------------------------------------------------------------------------------------------


def keep_system_awake(enabled: bool) -> None:
    """Block automatic sleep and screen-off (screen-off *is* sleep on Modern Standby laptops)."""
    if not IS_WINDOWS:
        return
    if enabled:
        _kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
    else:
        _kernel32.SetThreadExecutionState(ES_CONTINUOUS)


def get_power_overlay() -> str | None:
    if not IS_WINDOWS:
        return None
    try:
        guid = _GUID()
        if _powrprof.PowerGetEffectiveOverlayScheme(ctypes.byref(guid)) != 0:
            return None
        return guid.to_text()
    except (AttributeError, OSError):
        return None


def set_power_overlay(guid_text: str) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return _powrprof.PowerSetActiveOverlayScheme(_GUID.from_text(guid_text)) == 0
    except (AttributeError, OSError, ValueError):
        return False


_SUB_BUTTONS = "4f971e89-eebd-4455-a8de-9e59040e7347"
_LID_ACTION = "5ca83367-6e45-459f-a27b-476b1d01c936"


def _active_scheme() -> _GUID | None:
    pointer = ctypes.c_void_p()
    if _powrprof.PowerGetActiveScheme(None, ctypes.byref(pointer)) != 0 or not pointer.value:
        return None
    try:
        guid = _GUID()
        ctypes.memmove(ctypes.byref(guid), pointer.value, 16)
        return guid
    finally:
        _kernel32.LocalFree(pointer)


def get_lid_action() -> tuple[int, int] | None:
    """(plugged-in, on-battery) lid close action: 0 nothing, 1 sleep, 2 hibernate, 3 shut down.

    Uses the power API directly because many laptops hide this setting from powercfg.
    """
    if not IS_WINDOWS:
        return None
    try:
        scheme = _active_scheme()
        if scheme is None:
            return None
        sub, setting = _GUID.from_text(_SUB_BUTTONS), _GUID.from_text(_LID_ACTION)
        ac, dc = wintypes.DWORD(), wintypes.DWORD()
        if _powrprof.PowerReadACValueIndex(None, ctypes.byref(scheme), ctypes.byref(sub), ctypes.byref(setting), ctypes.byref(ac)) != 0:
            return None
        if _powrprof.PowerReadDCValueIndex(None, ctypes.byref(scheme), ctypes.byref(sub), ctypes.byref(setting), ctypes.byref(dc)) != 0:
            return None
        return int(ac.value), int(dc.value)
    except (AttributeError, OSError):
        return None


def set_lid_action(plugged_in: int, on_battery: int) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        scheme = _active_scheme()
        if scheme is None:
            return False
        sub, setting = _GUID.from_text(_SUB_BUTTONS), _GUID.from_text(_LID_ACTION)
        ok = _powrprof.PowerWriteACValueIndex(None, ctypes.byref(scheme), ctypes.byref(sub), ctypes.byref(setting), plugged_in) == 0
        ok = _powrprof.PowerWriteDCValueIndex(None, ctypes.byref(scheme), ctypes.byref(sub), ctypes.byref(setting), on_battery) == 0 and ok
        _powrprof.PowerSetActiveScheme(None, ctypes.byref(scheme))
        return ok
    except (AttributeError, OSError):
        return False


def battery_status() -> tuple[bool, int | None]:
    """(on battery?, percent or None)."""
    if not IS_WINDOWS:
        return False, None
    status = _SYSTEM_POWER_STATUS()
    if not _kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return False, None
    on_battery = status.ACLineStatus == 0
    percent = None if status.BatteryLifePercent == 255 else int(status.BatteryLifePercent)
    return on_battery, percent


def supports_s3_sleep() -> bool:
    """True on classic-sleep PCs, False on Modern Standby (S0 low power idle) laptops."""
    if not IS_WINDOWS:
        return False
    buffer = (ctypes.c_ubyte * 128)()
    system_power_capabilities = 4
    status = _powrprof.CallNtPowerInformation(
        system_power_capabilities, None, 0, ctypes.byref(buffer), ctypes.sizeof(buffer)
    )
    if status != 0:
        return True
    system_s3, aoac = buffer[5], buffer[20]
    return bool(system_s3) and not bool(aoac)


def turn_monitors_off() -> None:
    if IS_WINDOWS:
        hwnd_broadcast, wm_syscommand, sc_monitorpower = 0xFFFF, 0x0112, 0xF170
        _user32.PostMessageW(hwnd_broadcast, wm_syscommand, sc_monitorpower, 2)


def real_sleep() -> bool:
    """Put Windows to sleep the normal way (apps freeze, Wi-Fi follows your Windows settings)."""
    if not IS_WINDOWS:
        return False
    if supports_s3_sleep():
        return bool(_powrprof.SetSuspendState(False, False, False))
    # Modern Standby has no "sleep now" API; turning the console display off is what the power
    # button does, and Windows drops into standby right after.
    keep_system_awake(False)
    turn_monitors_off()
    return True


def hibernate() -> bool:
    if not IS_WINDOWS:
        return False
    keep_system_awake(False)
    return bool(_powrprof.SetSuspendState(True, False, False))


# --------------------------------------------------------------------------------------------
# Screen: taskbars + built-in panel brightness
# --------------------------------------------------------------------------------------------

_TASKBAR_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd")


def _taskbar_windows() -> list[int]:
    if not IS_WINDOWS:
        return []
    handles: list[int] = []
    for class_name in _TASKBAR_CLASSES:
        hwnd = None
        while True:
            hwnd = _user32.FindWindowExW(None, hwnd, class_name, None)
            if not hwnd:
                break
            handles.append(hwnd)
    return handles


def set_taskbars_visible(visible: bool) -> None:
    """Hide/show the taskbar on every monitor (the overlay alone can't cover it)."""
    sw_hide, sw_show = 0, 5
    for hwnd in _taskbar_windows():
        _user32.ShowWindow(hwnd, sw_show if visible else sw_hide)


def display_signature() -> tuple:
    """Which displays are active right now (their desktop rectangles), straight from Windows.

    Cheap enough to poll; changes the instant Windows switches screens, before Qt notices."""
    if not IS_WINDOWS:
        return ()
    rects: list[tuple[int, int, int, int]] = []

    def collect(_monitor, _hdc, rect_pointer, _data) -> bool:
        rect = rect_pointer.contents
        rects.append((rect.left, rect.top, rect.right, rect.bottom))
        return True

    _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(collect), 0)
    return tuple(sorted(rects))


def force_foreground(hwnd: int) -> None:
    if IS_WINDOWS and hwnd:
        _user32.SetForegroundWindow(hwnd)


def _run_powershell(script: str) -> str:
    import subprocess

    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=20,
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )
    return result.stdout.strip()


def _wmi_panel(action: str, value: int = 0) -> int | None:
    """Fast path: talk to WMI over COM (pywin32) instead of starting PowerShell."""
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return None
    def work() -> int | None:
        # All COM objects live in this frame, so they're released before CoUninitialize.
        wmi = win32com.client.GetObject(r"winmgmts:\\.\root\WMI")
        if action == "get":
            for monitor in wmi.InstancesOf("WmiMonitorBrightness"):
                return int(monitor.CurrentBrightness)
            return None
        for methods in wmi.InstancesOf("WmiMonitorBrightnessMethods"):
            methods.WmiSetBrightness(0, value)
            return value
        return None

    pythoncom.CoInitialize()
    try:
        return work()
    except Exception:  # noqa: BLE001 - fall back to PowerShell
        return None
    finally:
        import gc

        gc.collect()
        pythoncom.CoUninitialize()


def get_panel_brightness() -> int | None:
    """Built-in laptop screen brightness (WMI), or None if there is no such panel."""
    if not IS_WINDOWS:
        return None
    fast = _wmi_panel("get")
    if fast is not None:
        return fast
    try:
        output = _run_powershell(
            "(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness "
            "-ErrorAction SilentlyContinue | Select-Object -First 1).CurrentBrightness"
        )
        return int(output) if output.isdigit() else None
    except (OSError, ValueError, Exception):  # noqa: BLE001 - best effort
        return None


def set_panel_brightness(value: int) -> bool:
    if not IS_WINDOWS:
        return False
    value = max(0, min(100, int(value)))
    if _wmi_panel("set", value) is not None:
        return True
    try:
        _run_powershell(
            "Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods "
            "-ErrorAction SilentlyContinue | Invoke-CimMethod -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=[uint32]0; Brightness=[byte]{value}}} | Out-Null"
        )
        return True
    except Exception:  # noqa: BLE001 - best effort
        return False


# --------------------------------------------------------------------------------------------
# ASUS laptops: keyboard backlight + fan mode (ATK ACPI driver, same one MyASUS uses)
# --------------------------------------------------------------------------------------------

_ATK_IOCTL = 0x0022240C
_ATK_DSTS = 0x53545344  # "DSTS": read a device
_ATK_DEVS = 0x53564544  # "DEVS": write a device
_ATK_PRESENT = 0x00010000
ASUS_KBD_BACKLIGHT = 0x00050021
ASUS_FAN_MODE = 0x00110019  # Zenbook/Vivobook fan profile
ASUS_THERMAL_POLICY = 0x00120075  # ROG/TUF equivalent
FAN_MODES: dict[str, int] = {"standard": 0, "performance": 1, "whisper": 2}

_atk_handle = None


def _atk():
    global _atk_handle
    if not IS_WINDOWS:
        return None
    if _atk_handle is None:
        _kernel32.CreateFileW.restype = wintypes.HANDLE
        _kernel32.CreateFileW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        _kernel32.DeviceIoControl.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        )
        handle = _kernel32.CreateFileW(r"\\.\ATKACPI", 0xC0000000, 3, None, 3, 0x80, None)
        _atk_handle = handle if handle and handle != INVALID_HANDLE_VALUE else 0
    return _atk_handle or None


def _atk_call(method: int, device: int, value: int = 0) -> int | None:
    import struct

    handle = _atk()
    if not handle:
        return None
    args = struct.pack("<II", device, value & 0xFFFFFFFF)
    request = struct.pack("<II", method, len(args)) + args
    in_buffer = ctypes.create_string_buffer(request, len(request))
    out_buffer = ctypes.create_string_buffer(16)
    returned = wintypes.DWORD()
    if not _kernel32.DeviceIoControl(
        handle, _ATK_IOCTL, in_buffer, len(request), out_buffer, 16, ctypes.byref(returned), None
    ):
        return None
    return struct.unpack("<I", out_buffer.raw[:4])[0]


def asus_available() -> bool:
    return _atk() is not None


def get_keyboard_backlight() -> int | None:
    """Current backlight level (0 = off), or None if this laptop has no ASUS backlight."""
    status = _atk_call(_ATK_DSTS, ASUS_KBD_BACKLIGHT)
    if status is None or not status & _ATK_PRESENT:
        return None
    return status & 0x7F


def set_keyboard_backlight(level: int) -> bool:
    return _atk_call(_ATK_DEVS, ASUS_KBD_BACKLIGHT, 0x80 | max(0, min(3, level))) is not None


def set_fan_mode(mode: int) -> bool:
    """0 Standard, 1 Performance, 2 Whisper."""
    for device in (ASUS_FAN_MODE, ASUS_THERMAL_POLICY):
        status = _atk_call(_ATK_DSTS, device)
        if status is not None and status & _ATK_PRESENT:
            return _atk_call(_ATK_DEVS, device, mode) is not None
    return False


def get_fan_mode() -> int | None:
    """Current fan mode from the hardware (0 Standard, 1 Performance, 2 Whisper), if readable."""
    for device in (ASUS_FAN_MODE, ASUS_THERMAL_POLICY):
        status = _atk_call(_ATK_DSTS, device)
        if status is not None and status & _ATK_PRESENT:
            mode = status & 0xFF
            return mode if mode in FAN_MODES.values() else None
    return None


def myasus_fan_mode() -> int | None:
    """The fan mode MyASUS last set (the hardware can't report it), if MyASUS is installed."""
    if not IS_WINDOWS:
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\ASUS\ASUS System Control Interface\AsusOptimization\ASUS Keyboard Hotkeys",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "QuietFan")
    except OSError:
        return None
    return int(value) if int(value) in FAN_MODES.values() else None


# --------------------------------------------------------------------------------------------
# Input (for waking up)
# --------------------------------------------------------------------------------------------


def cursor_position() -> tuple[int, int]:
    if not IS_WINDOWS:
        return 0, 0
    point = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def pressed_key() -> int | None:
    """Virtual-key code of a keyboard key or mouse button pressed now (or since the last
    check), or None. Every key is polled so the "since last check" flags are cleared."""
    if not IS_WINDOWS:
        return None
    hit: int | None = None
    for vk in range(0x01, 0xFF):
        if vk == 0x07:
            continue
        if _user32.GetAsyncKeyState(vk) & 0x8001 and hit is None:
            hit = vk
    return hit


def any_key_or_button_down() -> bool:
    return pressed_key() is not None


# --------------------------------------------------------------------------------------------
# Fake sleep session (with crash-safe undo)
# --------------------------------------------------------------------------------------------


@dataclass
class _Touched:
    pid: int
    created: int
    name: str
    old_priority: int = 0


@dataclass
class SessionReport:
    paused: int = 0
    throttled: int = 0
    failed: int = 0
    kept: int = 0


class FakeSleepSession:
    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.paused: list[_Touched] = []
        self.throttled: list[_Touched] = []  # efficiency mode + lower priority
        self.previous_overlay: str | None = None
        self.previous_lid: tuple[int, int] | None = None
        self.saved_brightness: dict[str, int] = {}
        self.taskbar_hidden = False
        self.panel_brightness: int | None = None
        self.keyboard_level: int | None = None
        self.fan_mode_after: int | None = None
        self.monitor_contrast: dict[str, int] = {}
        self.monitors_powered_off = False
        self.started_at = time.time()
        self.active = False
        self.report = SessionReport()

    # ---- persistence -------------------------------------------------------------------------

    def _save(self) -> None:
        payload = {
            "started_at": self.started_at,
            "paused": [vars(item) for item in self.paused],
            "throttled": [vars(item) for item in self.throttled],
            "previous_overlay": self.previous_overlay,
            "previous_lid": list(self.previous_lid) if self.previous_lid else None,
            "saved_brightness": self.saved_brightness,
            "taskbar_hidden": self.taskbar_hidden,
            "panel_brightness": self.panel_brightness,
            "keyboard_level": self.keyboard_level,
            "fan_mode_after": self.fan_mode_after,
            "monitor_contrast": self.monitor_contrast,
            "monitors_powered_off": self.monitors_powered_off,
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.state_path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload), encoding="utf-8")
            temp.replace(self.state_path)
        except OSError:
            pass

    @classmethod
    def load_leftover(cls, state_path: Path) -> "FakeSleepSession | None":
        """A session left behind by a crash or forced quit, ready to be undone with stop()."""
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        session = cls(state_path)
        session.active = True
        session.started_at = float(data.get("started_at", time.time()))
        session.paused = [_Touched(**item) for item in data.get("paused", [])]
        session.throttled = [_Touched(**item) for item in data.get("throttled", [])]
        session.previous_overlay = data.get("previous_overlay")
        lid = data.get("previous_lid")
        session.previous_lid = (int(lid[0]), int(lid[1])) if lid else None
        session.saved_brightness = {str(k): int(v) for k, v in (data.get("saved_brightness") or {}).items()}
        session.taskbar_hidden = bool(data.get("taskbar_hidden", False))
        panel = data.get("panel_brightness")
        session.panel_brightness = int(panel) if panel is not None else None
        keyboard = data.get("keyboard_level")
        session.keyboard_level = int(keyboard) if keyboard is not None else None
        fan = data.get("fan_mode_after")
        session.fan_mode_after = int(fan) if fan is not None else None
        session.monitor_contrast = {
            str(k): int(v) for k, v in (data.get("monitor_contrast") or {}).items()
        }
        session.monitors_powered_off = bool(data.get("monitors_powered_off", False))
        return session

    def remember_monitor(self, key: str, value) -> None:
        """Called (from a worker thread) before a monitor's contrast/power is changed."""
        if key == "power_off":
            self.monitors_powered_off = True
        else:
            self.monitor_contrast[key] = int(value)
        if self.active:
            self._save()

    def apply_asus(self, keyboard_off: bool, whisper_fans: bool, fan_after: str) -> None:
        """Keyboard light off and fans to Whisper, remembering what to put back on wake."""
        if keyboard_off:
            level = get_keyboard_backlight()
            if level:
                self.keyboard_level = level
                self._save()
                set_keyboard_backlight(0)
        if whisper_fans and asus_available():
            if fan_after == "restore":
                after = get_fan_mode()
                if after is None:
                    after = myasus_fan_mode()
                self.fan_mode_after = after if after is not None else FAN_MODES["standard"]
            else:
                self.fan_mode_after = FAN_MODES.get(fan_after, FAN_MODES["standard"])
            self._save()
            if not set_fan_mode(FAN_MODES["whisper"]):
                self.fan_mode_after = None

    def hide_taskbar(self) -> None:
        self.taskbar_hidden = True
        self._save()
        set_taskbars_visible(False)

    def dim_panel(self) -> None:
        """Blocking (~1 s): remember the built-in screen's brightness, then set it to 0."""
        current = get_panel_brightness()
        if current is None or not self.active:
            return
        if self.panel_brightness is None:  # keep the true original if dimmed a second time
            self.panel_brightness = current
            self._save()
        original = self.panel_brightness
        set_panel_brightness(0)
        if not self.active:  # woke up while we were dimming
            set_panel_brightness(original)

    # ---- start / update / stop ---------------------------------------------------------------

    def start(
        self,
        keep_names: list[str],
        keep_children: bool,
        others_action: str,
        trim: bool,
        eco_kept: bool,
        power_saver: bool,
        lid_stays_awake: bool,
        saved_brightness: dict[str, int] | None = None,
    ) -> SessionReport:
        self.active = True
        self.started_at = time.time()
        self.saved_brightness = dict(saved_brightness or {})
        self._save()  # write early so even a crash mid-start can be undone

        keep_system_awake(True)
        if power_saver:
            self.previous_overlay = get_power_overlay()
            set_power_overlay(BEST_EFFICIENCY_OVERLAY)
        if lid_stays_awake:
            self.previous_lid = get_lid_action()
            if self.previous_lid is not None:
                set_lid_action(0, 0)
        self._save()

        plan = plan_processes(keep_names, keep_children)
        self.report.kept = len(plan.keep)
        if eco_kept:
            for proc in plan.keep:
                self._throttle(proc)
        self._handle_targets(plan.targets, others_action, trim)
        self._save()
        return self.report

    def catch_new_processes(self, keep_names: list[str], keep_children: bool, others_action: str, trim: bool) -> int:
        """Pause/throttle apps that started after fake sleep began. Returns how many."""
        handled = {item.pid for item in self.paused} | {item.pid for item in self.throttled}
        plan = plan_processes(keep_names, keep_children)
        fresh = [proc for proc in plan.targets if proc.pid not in handled]
        before = self.report.paused + self.report.throttled
        self._handle_targets(fresh, others_action, trim)
        if fresh:
            self._save()
        return self.report.paused + self.report.throttled - before

    def _handle_targets(self, targets: list[ProcessInfo], others_action: str, trim: bool) -> None:
        if others_action == "leave":
            return
        for proc in targets:
            if others_action == "throttle":
                self._throttle(proc)
                if trim:
                    trim_memory(proc.pid)
                continue
            created = creation_time(proc.pid)
            # Record first, then pause: a crash in between only costs a harmless extra resume.
            item = _Touched(proc.pid, created, proc.name)
            self.paused.append(item)
            if suspend_process(proc.pid):
                self.report.paused += 1
                if trim:
                    trim_memory(proc.pid)
            else:
                self.paused.remove(item)
                self.report.failed += 1

    def _throttle(self, proc: ProcessInfo) -> None:
        old_priority = get_priority(proc.pid)
        item = _Touched(proc.pid, creation_time(proc.pid), proc.name, old_priority)
        eco_ok = set_efficiency_mode(proc.pid, True)
        priority_ok = set_priority(proc.pid, BELOW_NORMAL_PRIORITY_CLASS)
        if eco_ok or priority_ok:
            self.throttled.append(item)
            self.report.throttled += 1

    def stop(self, blocking: bool = False) -> int:
        """Undo everything. Safe to call more than once. Returns how many apps were resumed.

        ``blocking`` waits for the built-in screen's brightness to be restored (use it when the
        app is about to exit, so the restore isn't cut off)."""
        resumed = 0
        for item in self.paused:
            if creation_time(item.pid) == item.created and resume_process(item.pid):
                resumed += 1
        for item in self.throttled:
            if creation_time(item.pid) != item.created:
                continue
            set_efficiency_mode(item.pid, False)
            if item.old_priority:
                set_priority(item.pid, item.old_priority)
        if self.previous_overlay:
            set_power_overlay(self.previous_overlay)
        if self.previous_lid is not None:
            set_lid_action(*self.previous_lid)
        if self.taskbar_hidden:
            set_taskbars_visible(True)
        if self.keyboard_level:
            set_keyboard_backlight(self.keyboard_level)
        if self.fan_mode_after is not None:
            set_fan_mode(self.fan_mode_after)
        self.keyboard_level = None
        self.fan_mode_after = None
        if self.panel_brightness is not None:
            import threading

            level = self.panel_brightness
            if blocking:
                set_panel_brightness(level)
            else:
                threading.Thread(target=set_panel_brightness, args=(level,), daemon=True).start()
        keep_system_awake(False)
        self.taskbar_hidden = False
        self.panel_brightness = None

        self.paused.clear()
        self.throttled.clear()
        self.previous_overlay = None
        self.previous_lid = None
        self.active = False
        try:
            self.state_path.unlink(missing_ok=True)
        except OSError:
            pass
        return resumed
