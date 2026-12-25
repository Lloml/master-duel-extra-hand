"""Game launch, discovery, and graceful/forced close management for Yu-Gi-Oh! Master Duel on Windows.

Pure Python 3.12 stdlib implementation using Win32 APIs (ctypes + winreg) and optional
integration with MasterDuelReader / MasterDuelActuator for readiness checks and Title-screen entry.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from .actuator import Win32Controller
from .i18n import tr

if TYPE_CHECKING:
    from .actuator import MasterDuelActuator
    from .reader import MasterDuelReader
    from .ui_tree import UISnapshot

IS_WINDOWS = sys.platform == "win32"

STEAM_APP_ID = "1449850"
STEAM_RUN_URI = f"steam://rungameid/{STEAM_APP_ID}"
GAME_PROCESS_NAME = "masterduel.exe"
STEAM_PROCESS_NAME = "steam.exe"
GAME_DIR_CANDIDATES: Tuple[str, ...] = (
    "Yu-Gi-Oh!  Master Duel",  # Official Steam folder name has TWO spaces
    "Yu-Gi-Oh! Master Duel",   # Fallback single-space variant
)

_FALLBACK_STEAM_DIRS: Tuple[str, ...] = (
    r"C:\Program Files (x86)\Steam",
    r"C:\Program Files\Steam",
)

# Keywords identifying Title / Boot / Splash screens (case-insensitive substring match)
_TITLE_VIEW_KEYWORDS: Tuple[str, ...] = (
    "title",
    "boot",
    "start",
    "splash",
    "logo",
)

# Transient post-title loading screens where we should wait (without clicking) until Home/Dialog appears
_LOADING_VIEW_KEYWORDS: Tuple[str, ...] = (
    "gameentry",
    "entrysequence",
    "prehome",
)

# Buttons on the Title screen that open side menus / settings / transfer instead of entering the game
_TITLE_AVOID_BUTTON_KEYWORDS: Tuple[str, ...] = (
    "menu",
    "sub",
    "setting",
    "config",
    "transfer",
    "cache",
    "link",
    "notice",
    "info",
    "back",
    "close",
    "exit",
    "quit",
    "support",
    "inquiry",
    "language",
    "设置",
    "菜单",
    "引继",
    "清除",
    "缓存",
    "公告",
    "帮助",
    "语言",
)

_TITLE_PREFER_BUTTON_KEYWORDS: Tuple[str, ...] = (
    "start",
    "title",
    "touch",
    "enter",
    "begin",
    "play",
    "开始",
    "进入",
    "点击",
)

if IS_WINDOWS:
    import winreg
    from ctypes import wintypes

    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _PROCESS_TERMINATE = 0x0001
    _WM_CLOSE = 0x0010

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL

    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL

    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL


@dataclass
class LaunchResult:
    ok: bool
    already_running: bool
    pid: Optional[int]
    message: str
    top_view: str = ""
    steps: List[str] = field(default_factory=list)
    elapsed_sec: float = 0.0
    paths: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "already_running": self.already_running,
            "pid": self.pid,
            "message": self.message,
            "top_view": self.top_view,
            "steps": self.steps,
            "elapsed_sec": round(self.elapsed_sec, 2),
            "paths": self.paths,
        }


@dataclass
class CloseResult:
    ok: bool
    was_running: bool
    closed_pids: List[int] = field(default_factory=list)
    forced: bool = False
    message: str = ""
    steps: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "was_running": self.was_running,
            "closed_pids": self.closed_pids,
            "forced": self.forced,
            "message": self.message,
            "steps": self.steps,
        }


# ---------------------------------------------------------------------------
# Internal helpers: process enumeration, window enumeration, registry & VDF
# ---------------------------------------------------------------------------


def _popen_no_window_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def _normalize_win_path(raw: str | Path) -> str:
    s = str(raw).strip().strip('"')
    if not s:
        return ""
    return os.path.normpath(s)


def _read_reg_str(root: Any, subkey: str, value_name: str) -> str:
    if not IS_WINDOWS:
        return ""
    try:
        with winreg.OpenKey(root, subkey) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            if isinstance(val, str) and val.strip():
                return _normalize_win_path(val)
    except OSError:
        return ""
    return ""


def _parse_libraryfolders_vdf(vdf_path: Path) -> List[str]:
    """Extract all Steam library root directories from steamapps/libraryfolders.vdf."""
    if not vdf_path.is_file():
        return []
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    roots: List[str] = []
    seen: set[str] = set()
    for match in re.finditer(r'"path"\s+"([^"]+)"', text, flags=re.IGNORECASE):
        raw = match.group(1).replace("\\\\", "\\")
        norm = _normalize_win_path(raw)
        key = norm.lower()
        if norm and key not in seen:
            seen.add(key)
            roots.append(norm)
    return roots


def _read_appmanifest_installdir(steamapps_dir: Path, app_id: str = STEAM_APP_ID) -> str:
    manifest = steamapps_dir / f"appmanifest_{app_id}.acf"
    if not manifest.is_file():
        return ""
    try:
        text = manifest.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    m = re.search(r'"installdir"\s+"([^"]+)"', text, flags=re.IGNORECASE)
    return m.group(1).strip() if m else ""


def discover_game_paths(exe_path: Optional[str | Path] = None) -> Dict[str, str]:
    """Discover Steam installation, library folders, and masterduel.exe path on Windows.

    Args:
        exe_path: Optional explicit path to masterduel.exe (overrides automatic discovery).

    Returns:
        Dictionary containing discovered paths (empty string for any path not found):
        - ``steam_app_id``: Steam App ID ("1449850")
        - ``steam_uri``: Steam launch URI ("steam://rungameid/1449850")
        - ``steam_dir``: Steam installation directory
        - ``steam_exe``: Full path to steam.exe
        - ``libraryfolders_vdf``: Path to Steam's libraryfolders.vdf
        - ``game_dir``: Master Duel installation directory
        - ``masterduel_exe``: Full path to masterduel.exe
    """
    result: Dict[str, str] = {
        "steam_app_id": STEAM_APP_ID,
        "steam_uri": STEAM_RUN_URI,
        "steam_dir": "",
        "steam_exe": "",
        "libraryfolders_vdf": "",
        "game_dir": "",
        "masterduel_exe": "",
    }

    steam_dir_candidates: List[str] = []
    steam_exe_candidates: List[str] = []

    if IS_WINDOWS:
        hkcu_path = _read_reg_str(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath")
        hkcu_exe = _read_reg_str(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamExe")
        hklm_wow = _read_reg_str(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"
        )
        hklm_std = _read_reg_str(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"
        )
        if hkcu_exe:
            steam_exe_candidates.append(hkcu_exe)
            steam_dir_candidates.append(str(Path(hkcu_exe).parent))
        for d in (hkcu_path, hklm_wow, hklm_std):
            if d:
                steam_dir_candidates.append(d)

    steam_dir_candidates.extend(_FALLBACK_STEAM_DIRS)

    # Deduplicate steam_dir candidates while preserving priority order
    dedup_steam_dirs: List[str] = []
    seen_dirs: set[str] = set()
    for d in steam_dir_candidates:
        norm = _normalize_win_path(d)
        if norm and norm.lower() not in seen_dirs:
            seen_dirs.add(norm.lower())
            dedup_steam_dirs.append(norm)

    for d in dedup_steam_dirs:
        p = Path(d)
        if p.is_dir():
            result["steam_dir"] = str(p)
            cand_exe = p / STEAM_PROCESS_NAME
            if cand_exe.is_file():
                steam_exe_candidates.append(str(cand_exe))
            break

    for exe in steam_exe_candidates:
        norm_exe = _normalize_win_path(exe)
        if norm_exe and Path(norm_exe).is_file():
            result["steam_exe"] = norm_exe
            if not result["steam_dir"]:
                result["steam_dir"] = str(Path(norm_exe).parent)
            break

    # Collect Steam library roots
    library_roots: List[str] = []
    seen_libs: set[str] = set()

    def _add_lib(path_str: str) -> None:
        norm = _normalize_win_path(path_str)
        if norm and norm.lower() not in seen_libs:
            seen_libs.add(norm.lower())
            library_roots.append(norm)

    if result["steam_dir"]:
        _add_lib(result["steam_dir"])
        vdf = Path(result["steam_dir"]) / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            result["libraryfolders_vdf"] = str(vdf)
            for root in _parse_libraryfolders_vdf(vdf):
                _add_lib(root)

    for d in dedup_steam_dirs:
        _add_lib(d)

    # Handle explicit exe_path override first
    if exe_path is not None and str(exe_path).strip():
        override = Path(_normalize_win_path(exe_path))
        result["masterduel_exe"] = str(override)
        result["game_dir"] = str(override.parent)
        return result

    # Search library roots for Master Duel
    for lib_root in library_roots:
        steamapps = Path(lib_root) / "steamapps"
        common = steamapps / "common"

        # Build candidate directory names: known two-space & single-space names + ACF manifest
        dir_names: List[str] = list(GAME_DIR_CANDIDATES)
        acf_dir = _read_appmanifest_installdir(steamapps, STEAM_APP_ID)
        if acf_dir and acf_dir not in dir_names:
            dir_names.append(acf_dir)

        for folder_name in dir_names:
            game_dir = common / folder_name
            exe_cand = game_dir / GAME_PROCESS_NAME
            if exe_cand.is_file():
                result["game_dir"] = str(game_dir)
                result["masterduel_exe"] = str(exe_cand)
                return result

    return result


def _pids_via_toolhelp(name: str) -> Optional[List[int]]:
    if not IS_WINDOWS:
        return None
    target = name.strip().lower()
    if not target:
        return []
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return None
    pids: List[int] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == target:
                pids.append(int(entry.th32ProcessID))
            ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snap)
    return sorted(set(pids))


def _pids_via_tasklist(name: str) -> List[int]:
    target = name.strip()
    if not target:
        return []
    cmd = (
        ["tasklist", "/FI", f"IMAGENAME eq {target}", "/FO", "CSV", "/NH"]
        if IS_WINDOWS
        else ["tasklist.exe", "/FI", f"IMAGENAME eq {target}", "/FO", "CSV", "/NH"]
    )
    cwd = None if IS_WINDOWS else "/mnt/c"
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            cwd=cwd,
            **_popen_no_window_kwargs(),
        )
    except Exception:
        return []
    raw = proc.stdout.decode("utf-8", errors="ignore")
    pids: List[int] = []
    target_l = target.lower()
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r'^"([^"]+)","(\d+)"', line)
        if m and m.group(1).strip().lower() == target_l:
            pids.append(int(m.group(2)))
    return sorted(set(pids))


def is_process_running(name: str = GAME_PROCESS_NAME) -> List[int]:
    """Return sorted list of running PIDs whose executable name matches ``name`` (case-insensitive)."""
    pids = _pids_via_toolhelp(name)
    if pids is not None:
        return pids
    return _pids_via_tasklist(name)


def _find_visible_windows(pid: int) -> List[int]:
    """Return all visible top-level HWNDs belonging to ``pid``."""
    if not IS_WINDOWS:
        return []
    hwnds: List[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd: int, _lparam: int) -> bool:
        wpid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid and _user32.IsWindowVisible(hwnd):
            hwnds.append(int(hwnd))
        return True

    _user32.EnumWindows(_cb, 0)
    return hwnds


def _select_primary_pid(pids: Sequence[int], win: Win32Controller) -> int:
    """Prefer the PID that already owns a visible Master Duel window; otherwise the first PID."""
    for pid in pids:
        if win.find_window(pid):
            return pid
    return pids[0]


def _is_title_view(view_name: str) -> bool:
    v = (view_name or "").strip().lower()
    if not v or v == "unknown":
        return False
    if "home" in v or "dialog" in v or "duel" in v:
        return False
    return any(k in v for k in _TITLE_VIEW_KEYWORDS)


def _read_ui_safe(
    reader: MasterDuelReader,
    pid: int,
    win: Win32Controller,
) -> Optional["UISnapshot"]:
    """Attempt to read UISnapshot with current window viewport; return None on transient startup errors."""
    try:
        ok, _ = reader.ensure_connected(pid)
        if not ok:
            return None
        viewport = (3200.0, 1800.0)
        if IS_WINDOWS:
            hwnd = win.find_window(pid)
            if hwnd:
                _, _, cw, ch = win.get_client_geometry(hwnd)
                if cw > 0 and ch > 0:
                    viewport = (float(cw), float(ch))
        return reader.read_ui_snapshot(pid=pid, viewport=viewport, include_duel_field=False)
    except Exception:
        return None


def _has_ready_view_stack(snap: Optional["UISnapshot"]) -> bool:
    if snap is None or not snap.connected:
        return False
    return bool(snap.content_stack or snap.dialog_stack or snap.in_duel)


def _pick_title_start_button(snap: "UISnapshot", cw: int, ch: int) -> Any:
    """Pick a safe start/enter button on the Title screen, avoiding corner menus/settings."""
    candidates: List[Tuple[int, Any]] = []
    for btn in snap.buttons:
        if btn.btn_ref is None:
            continue
        hay = f"{btn.match_label} {' '.join(btn.texts)} {btn.go_path} {btn.group}".lower()
        if any(bad in hay for bad in _TITLE_AVOID_BUTTON_KEYWORDS):
            continue
        score = 0
        if any(good in hay for good in _TITLE_PREFER_BUTTON_KEYWORDS):
            score += 10
        if cw > 0 and ch > 0:
            if (0.20 * cw <= btn.x <= 0.80 * cw) and (0.12 * ch <= btn.y <= 0.85 * ch):
                score += 5
        if score > 0:
            candidates.append((score, btn))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _skip_title_screen(
    reader: MasterDuelReader,
    actuator: MasterDuelActuator,
    pid: int,
    deadline: float,
    steps: List[str],
) -> Tuple[str, bool, str]:
    """Click past Title/Boot screens until HomeViewController or a dialog/login popup appears.

    Does NOT dismiss dialog popups (e.g. login rewards, notices, system dialogs).
    Returns ``(latest_top_view, exited_title, note)``.
    """
    win = actuator.win
    latest_top = ""
    last_click_ts = 0.0
    clicked_any = False

    while time.monotonic() < deadline:
        snap = _read_ui_safe(reader, pid, win)
        if snap is not None and snap.connected:
            latest_top = snap.top_view
            # Stop immediately if any dialog/login popup appeared (do NOT dismiss it)
            if snap.dialog_stack:
                steps.append(f"title_reached_dialog({snap.top_view})")
                return latest_top, True, tr("launch.entered_dialog", top_view=snap.top_view)
            if snap.in_duel:
                steps.append("title_reached_duel")
                return latest_top, True, tr("launch.entered_duel")
            low_top = (snap.top_view or "").lower()
            is_loading_transition = any(k in low_top for k in _LOADING_VIEW_KEYWORDS)
            if snap.content_stack and not _is_title_view(snap.top_view) and not is_loading_transition:
                steps.append(f"title_entered({snap.top_view})")
                return latest_top, True, tr("launch.title_passed", top_view=snap.top_view)
            if is_loading_transition:
                time.sleep(0.5)
                continue

            if _is_title_view(snap.top_view):
                now = time.monotonic()
                # Avoid spamming clicks while Title -> Home transition / server login is loading
                cooldown = (4.0 if not snap.buttons else 2.5) if clicked_any else 0.0
                if now - last_click_ts >= cooldown:
                    hwnd = win.find_window(pid)
                    if hwnd:
                        ox, oy, cw, ch = win.get_client_geometry(hwnd)
                        start_btn = _pick_title_start_button(snap, cw, ch)
                        if start_btn is not None and start_btn.btn_ref is not None:
                            ok_click, _ = actuator._click_button(
                                hwnd,
                                start_btn.btn_ref,
                                f"Title({start_btn.label})",
                                steps,
                                strict_hover=False,
                                post_wait=0.8,
                            )
                            if ok_click:
                                clicked_any = True
                                last_click_ts = time.monotonic()
                                continue
                        # Fallback: click near client center to advance Title screen
                        if cw > 0 and ch > 0:
                            cx = ox + cw // 2
                            cy = oy + int(ch * 0.55)
                            win.ensure_foreground(hwnd)
                            win.move_to(cx, cy)
                            time.sleep(0.08)
                            win.left_click()
                            steps.append(f"click[TitleCenter]@{cx},{cy}")
                            clicked_any = True
                            last_click_ts = time.monotonic()
                            time.sleep(0.8)
                            continue
        time.sleep(0.5)

    return latest_top, False, tr("launch.title_timeout", latest_top=latest_top or 'Unknown')


# ---------------------------------------------------------------------------
# Public API: launch_game & close_game
# ---------------------------------------------------------------------------


def launch_game(
    reader: Optional[MasterDuelReader] = None,
    actuator: Optional[MasterDuelActuator] = None,
    wait_ready: bool = True,
    skip_title: bool = True,
    timeout_sec: float = 90.0,
    use_steam_uri: bool = True,
    exe_path: Optional[str | Path] = None,
) -> LaunchResult:
    """Launch Yu-Gi-Oh! Master Duel on Windows and optionally wait for UI readiness & skip Title.

    Args:
        reader: Optional ``MasterDuelReader`` for attaching and polling IL2CPP UI viewStack.
        actuator: Optional ``MasterDuelActuator`` for skipping ``TitleViewController``.
        wait_ready: Wait until process, visible window, and (if reader given) viewStack are ready.
        skip_title: If True and ``actuator`` is provided, click past Title/Boot screens to Home/popup.
        timeout_sec: Overall timeout budget in seconds.
        use_steam_uri: Prefer ``steam://rungameid/1449850`` (recommended for Steam auth).
        exe_path: Optional explicit ``masterduel.exe`` path override.
    """
    t0 = time.monotonic()
    deadline = t0 + max(5.0, float(timeout_sec))
    steps: List[str] = []
    paths = discover_game_paths(exe_path=exe_path)
    win = actuator.win if actuator is not None else Win32Controller()

    if reader is None and actuator is not None:
        reader = actuator.reader

    # 1. Check if masterduel.exe is already running
    existing_pids = is_process_running(GAME_PROCESS_NAME)
    if existing_pids:
        pid = _select_primary_pid(existing_pids, win)
        steps.append(f"already_running(pid={pid})")
        top_view = ""
        note = ""

        if reader is not None:
            snap = _read_ui_safe(reader, pid, win)
            if wait_ready and not _has_ready_view_stack(snap):
                while time.monotonic() < deadline:
                    snap = _read_ui_safe(reader, pid, win)
                    if _has_ready_view_stack(snap):
                        break
                    time.sleep(0.5)
            if snap is not None and snap.connected:
                top_view = snap.top_view
                steps.append(f"attached(top_view={top_view})")

            if (
                skip_title
                and actuator is not None
                and snap is not None
                and snap.connected
                and not snap.dialog_stack
                and _is_title_view(snap.top_view)
            ):
                top_view, _, note = _skip_title_screen(reader, actuator, pid, deadline, steps)

        msg = tr("launch.already_running", pid=pid)
        if top_view:
            msg += tr("launch.current_view", top_view=top_view)
        if note:
            msg += tr("launch.note", note=note)
        return LaunchResult(
            ok=True,
            already_running=True,
            pid=pid,
            message=msg,
            top_view=top_view,
            steps=steps,
            elapsed_sec=time.monotonic() - t0,
            paths=paths,
        )

    if not IS_WINDOWS:
        return LaunchResult(
            ok=False,
            already_running=False,
            pid=None,
            message=tr("launch.windows_only"),
            steps=steps,
            elapsed_sec=time.monotonic() - t0,
            paths=paths,
        )

    # 2. Ensure Steam is running (Master Duel requires Steam client authentication)
    steam_pids = is_process_running(STEAM_PROCESS_NAME)
    if not steam_pids:
        steam_exe = paths.get("steam_exe", "")
        if steam_exe and Path(steam_exe).is_file():
            try:
                subprocess.Popen(
                    [steam_exe, "-silent"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_popen_no_window_kwargs(),
                )
                steps.append(f"start_steam({steam_exe} -silent)")
                steam_deadline = min(deadline, time.monotonic() + 12.0)
                while time.monotonic() < steam_deadline:
                    if is_process_running(STEAM_PROCESS_NAME):
                        steps.append("steam_process_detected")
                        # Give Steam IPC a brief moment to initialize before URI launch
                        time.sleep(3.0)
                        break
                    time.sleep(0.5)
            except Exception as exc:
                steps.append(f"start_steam_failed({exc})")
        else:
            steps.append("steam_not_running_and_exe_not_found")
    else:
        steps.append(f"steam_running(pid={steam_pids[0]})")

    # 3. Launch Master Duel via Steam URI (preferred) or direct executable fallback
    launched = False
    launch_err = ""
    if use_steam_uri:
        try:
            os.startfile(STEAM_RUN_URI)
            steps.append(f"launch_uri({STEAM_RUN_URI})")
            launched = True
        except Exception as exc:
            launch_err = str(exc)
            steps.append(f"launch_uri_failed({exc})")

    if not launched:
        md_exe = paths.get("masterduel_exe", "")
        if md_exe and Path(md_exe).is_file():
            try:
                game_dir = paths.get("game_dir") or str(Path(md_exe).parent)
                subprocess.Popen(
                    [md_exe],
                    cwd=game_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                steps.append(f"launch_exe({md_exe})")
                launched = True
            except Exception as exc:
                launch_err = str(exc)
                steps.append(f"launch_exe_failed({exc})")
        else:
            return LaunchResult(
                ok=False,
                already_running=False,
                pid=None,
                message=(
                    tr("launch.steam_failed_no_exe", launch_err=launch_err)
                    if use_steam_uri
                    else tr("launch.no_exe")
                ),
                steps=steps,
                elapsed_sec=time.monotonic() - t0,
                paths=paths,
            )

    if not launched:
        return LaunchResult(
            ok=False,
            already_running=False,
            pid=None,
            message=tr("launch.failed", launch_err=launch_err),
            steps=steps,
            elapsed_sec=time.monotonic() - t0,
            paths=paths,
        )

    if not wait_ready:
        return LaunchResult(
            ok=True,
            already_running=False,
            pid=None,
            message=tr("launch.requested"),
            steps=steps,
            elapsed_sec=time.monotonic() - t0,
            paths=paths,
        )

    # 4. Poll until masterduel.exe process appears
    pid: Optional[int] = None
    while time.monotonic() < deadline:
        pids = is_process_running(GAME_PROCESS_NAME)
        if pids:
            pid = _select_primary_pid(pids, win)
            steps.append(f"process_detected(pid={pid})")
            break
        time.sleep(0.5)

    if pid is None:
        return LaunchResult(
            ok=False,
            already_running=False,
            pid=None,
            message=tr("launch.process_timeout", timeout_sec=timeout_sec),
            steps=steps,
            elapsed_sec=time.monotonic() - t0,
            paths=paths,
        )

    # 5. Poll until a visible window with non-zero client geometry appears
    hwnd: Optional[int] = None
    while time.monotonic() < deadline:
        # Refresh PID list in case a launcher stub spawned the real process
        cur_pids = is_process_running(GAME_PROCESS_NAME)
        if cur_pids:
            pid = _select_primary_pid(cur_pids, win)
        cand_hwnd = win.find_window(pid)
        if cand_hwnd:
            _, _, cw, ch = win.get_client_geometry(cand_hwnd)
            if cw > 0 and ch > 0:
                hwnd = cand_hwnd
                steps.append(f"window_ready(hwnd={hex(hwnd)},size={cw}x{ch})")
                break
        time.sleep(0.5)

    if hwnd is None:
        return LaunchResult(
            ok=False,
            already_running=False,
            pid=pid,
            message=tr("launch.window_timeout", pid=pid, timeout_sec=timeout_sec),
            steps=steps,
            elapsed_sec=time.monotonic() - t0,
            paths=paths,
        )

    # 6. If reader is provided, wait for IL2CPP/Unity initialization and non-empty viewStack
    top_view = ""
    if reader is not None:
        ready_snap: Optional["UISnapshot"] = None
        while time.monotonic() < deadline:
            snap = _read_ui_safe(reader, pid, win)
            if _has_ready_view_stack(snap):
                ready_snap = snap
                top_view = snap.top_view
                steps.append(f"ui_ready(top_view={top_view})")
                break
            time.sleep(0.8)

        if ready_snap is None:
            return LaunchResult(
                ok=False,
                already_running=False,
                pid=pid,
                message=(
                    tr("launch.ui_timeout", pid=pid, timeout_sec=timeout_sec)
                ),
                top_view=top_view,
                steps=steps,
                elapsed_sec=time.monotonic() - t0,
                paths=paths,
            )

        # 7. Optionally skip Title / Boot screen to enter Home or login popup
        if (
            skip_title
            and actuator is not None
            and not ready_snap.dialog_stack
            and _is_title_view(ready_snap.top_view)
        ):
            top_view, exited, note = _skip_title_screen(reader, actuator, pid, deadline, steps)
            if not exited:
                return LaunchResult(
                    ok=True,
                    already_running=False,
                    pid=pid,
                    message=tr("launch.started_note", pid=pid, note=note),
                    top_view=top_view,
                    steps=steps,
                    elapsed_sec=time.monotonic() - t0,
                    paths=paths,
                )

    msg = tr("launch.started", pid=pid)
    if top_view:
        msg += tr("launch.current_view", top_view=top_view)
    return LaunchResult(
        ok=True,
        already_running=False,
        pid=pid,
        message=msg,
        top_view=top_view,
        steps=steps,
        elapsed_sec=time.monotonic() - t0,
        paths=paths,
    )


def _terminate_pid(pid: int, steps: List[str]) -> bool:
    """Force-terminate a single PID via Win32 TerminateProcess, falling back to taskkill /F."""
    if IS_WINDOWS:
        handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if handle:
            try:
                if _kernel32.TerminateProcess(handle, 0):
                    steps.append(f"TerminateProcess(pid={pid})")
                    return True
            finally:
                _kernel32.CloseHandle(handle)
    # Fallback to taskkill
    cmd = (
        ["taskkill", "/PID", str(pid), "/F"]
        if IS_WINDOWS
        else ["taskkill.exe", "/PID", str(pid), "/F"]
    )
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            **_popen_no_window_kwargs(),
        )
        steps.append(f"taskkill(pid={pid},rc={proc.returncode})")
        return proc.returncode == 0
    except Exception as exc:
        steps.append(f"taskkill_failed(pid={pid},err={exc})")
        return False


def close_game(
    reader: Optional[MasterDuelReader] = None,
    force: bool = False,
    timeout_sec: float = 10.0,
    fallback_force: bool = True,
) -> CloseResult:
    """Close running Yu-Gi-Oh! Master Duel process(es) cleanly via WM_CLOSE or forced termination.

    Args:
        reader: Optional ``MasterDuelReader`` to close first so ``MD.MemoryHost.exe`` releases handles.
        force: If True, immediately terminate processes without attempting graceful ``WM_CLOSE``.
        timeout_sec: Seconds to wait for graceful exit after sending ``WM_CLOSE``.
        fallback_force: If True and graceful ``WM_CLOSE`` times out (e.g. quit-confirm popup),
            automatically fall back to forced termination.
    """
    steps: List[str] = []

    # 1. Close reader first so MD.MemoryHost.exe releases its handle cleanly
    if reader is not None:
        try:
            reader.close()
            steps.append("reader.close()")
        except Exception as exc:
            steps.append(f"reader.close_error({exc})")

    # 2. Find running masterduel.exe PIDs
    initial_pids = is_process_running(GAME_PROCESS_NAME)
    if not initial_pids:
        return CloseResult(
            ok=True,
            was_running=False,
            closed_pids=[],
            forced=False,
            message=tr("launch.not_running"),
            steps=steps,
        )

    steps.append(f"found_pids({initial_pids})")
    remaining = list(initial_pids)
    forced = False

    # 3. Graceful close via WM_CLOSE
    if not force:
        win = Win32Controller()
        sent_any = False
        for pid in remaining:
            hwnds = _find_visible_windows(pid)
            if not hwnds:
                primary = win.find_window(pid)
                if primary:
                    hwnds = [primary]
            for hwnd in hwnds:
                if IS_WINDOWS and _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                    sent_any = True
                    steps.append(f"WM_CLOSE(pid={pid},hwnd={hex(hwnd)})")

        if sent_any:
            deadline = time.monotonic() + max(0.3, float(timeout_sec))
            while time.monotonic() < deadline:
                alive = set(is_process_running(GAME_PROCESS_NAME))
                remaining = [p for p in initial_pids if p in alive]
                if not remaining:
                    return CloseResult(
                        ok=True,
                        was_running=True,
                        closed_pids=initial_pids,
                        forced=False,
                        message=tr("launch.closed_gracefully", closed_pids=initial_pids),
                        steps=steps,
                    )
                time.sleep(0.3)
            steps.append(f"wm_close_timeout({timeout_sec:.1f}s,remaining={remaining})")
        else:
            steps.append("wm_close_no_visible_window")

        if remaining and not fallback_force:
            closed = [p for p in initial_pids if p not in remaining]
            return CloseResult(
                ok=False,
                was_running=True,
                closed_pids=closed,
                forced=False,
                message=(
                    tr("launch.close_timeout", timeout_sec=timeout_sec, remaining=remaining)
                ),
                steps=steps,
            )

    # 4. Forced termination (either force=True or fallback_force after WM_CLOSE timeout)
    if remaining:
        forced = True
        for pid in remaining:
            _terminate_pid(pid, steps)

        verify_deadline = time.monotonic() + 5.0
        while time.monotonic() < verify_deadline:
            alive = set(is_process_running(GAME_PROCESS_NAME))
            remaining = [p for p in initial_pids if p in alive]
            if not remaining:
                break
            time.sleep(0.2)

    closed_pids = [p for p in initial_pids if p not in remaining]
    if remaining:
        return CloseResult(
            ok=False,
            was_running=True,
            closed_pids=closed_pids,
            forced=forced,
            message=tr("launch.kill_failed", remaining=remaining),
            steps=steps,
        )

    return CloseResult(
        ok=True,
        was_running=True,
        closed_pids=closed_pids,
        forced=forced,
        message=tr("launch.killed" if forced else "launch.closed_gracefully", closed_pids=closed_pids),
        steps=steps,
    )
