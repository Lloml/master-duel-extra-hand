"""Zero-dependency Windows screenshot capture and custom Win32 input for Master Duel.

Pure Python 3.12 stdlib (ctypes + Win32 GDI / GDI+ / SendInput):
- Captures the Master Duel client area via PrintWindow (with automatic pixel
  blackness detection and fallback to desktop BitBlt).
- Optional proportional HALFTONE downscaling via StretchBlt.
- Optional normalized [0.0 .. 1.0] coordinate grid overlay drawn via GDI.
- Encodes to JPEG or PNG using Windows GDI+ (gdiplus.dll) via COM IStream,
  with a pure-Python zlib+struct PNG encoder fallback.
- Provides safe, client-clamped custom Win32 input (click, right_click,
  double_click, move, drag, scroll, key/combos, Unicode type_text) across
  normalized, client_px, image_px, and unity_px coordinate modes.
"""

from __future__ import annotations

import base64
import ctypes
import os
import struct
import sys
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    from ctypes import wintypes

    # Defensively enable Per-Monitor DPI awareness so GetClientRect / BitBlt /
    # SetCursorPos operate in exact physical pixels matching Unity coordinates.
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)

    try:
        _gdiplus = ctypes.WinDLL("gdiplus")
    except Exception:
        _gdiplus = None

    # ------------------------------------------------------------------
    # Win32 / GDI / GDI+ Structures & Constants
    # ------------------------------------------------------------------

    _SRCCOPY = 0x00CC0020
    _CAPTUREBLT = 0x40000000
    _HALFTONE = 4
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0

    _PW_CLIENTONLY = 0x00000001
    _PW_RENDERFULLCONTENT = 0x00000002

    _PS_SOLID = 0
    _PS_DOT = 2
    _TRANSPARENT = 1
    _OPAQUE = 2
    _FW_BOLD = 700
    _DEFAULT_CHARSET = 1
    _OUT_DEFAULT_PRECIS = 0
    _CLIP_DEFAULT_PRECIS = 0
    _CLEARTYPE_QUALITY = 5
    _FIXED_PITCH = 1
    _FF_MODERN = 48

    _SW_RESTORE = 9

    _INPUT_MOUSE = 0
    _INPUT_KEYBOARD = 1

    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_WHEEL = 0x0800

    _KEYEVENTF_EXTENDEDKEY = 0x0001
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004

    _STREAM_SEEK_END = 2
    _ENCODER_PARAM_VALUE_TYPE_LONG = 4

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _RGBQUAD(ctypes.Structure):
        _fields_ = [
            ("rgbBlue", ctypes.c_ubyte),
            ("rgbGreen", ctypes.c_ubyte),
            ("rgbRed", ctypes.c_ubyte),
            ("rgbReserved", ctypes.c_ubyte),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", _RGBQUAD * 1),
        ]

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _GdiplusStartupInput(ctypes.Structure):
        _fields_ = [
            ("GdiplusVersion", wintypes.UINT),
            ("DebugEventCallback", ctypes.c_void_p),
            ("SuppressBackgroundThread", wintypes.BOOL),
            ("SuppressExternalCodecs", wintypes.BOOL),
        ]

    class _EncoderParameter(ctypes.Structure):
        _fields_ = [
            ("Guid", _GUID),
            ("NumberOfValues", wintypes.ULONG),
            ("Type", wintypes.ULONG),
            ("Value", ctypes.c_void_p),
        ]

    class _EncoderParameters(ctypes.Structure):
        _fields_ = [
            ("Count", wintypes.UINT),
            ("Parameter", _EncoderParameter * 1),
        ]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    # GDI+ Encoder CLSIDs and Parameter GUIDs
    _CLSID_JPEG = _GUID(
        0x557CF401, 0x1A04, 0x11D3, (ctypes.c_ubyte * 8)(0x9A, 0x73, 0x00, 0x00, 0xF8, 0x1E, 0xF3, 0x2E)
    )
    _CLSID_PNG = _GUID(
        0x557CF406, 0x1A04, 0x11D3, (ctypes.c_ubyte * 8)(0x9A, 0x73, 0x00, 0x00, 0xF8, 0x1E, 0xF3, 0x2E)
    )
    _ENCODER_QUALITY_GUID = _GUID(
        0x1D5BE4B5, 0xFA4A, 0x452D, (ctypes.c_ubyte * 8)(0x9C, 0xDD, 0x5D, 0xB3, 0x51, 0x05, 0xE7, 0xEB)
    )

    # ------------------------------------------------------------------
    # Explicit 64-bit-safe ctypes function prototypes
    # ------------------------------------------------------------------

    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetClientRect.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    _user32.ClientToScreen.restype = wintypes.BOOL
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = ctypes.c_void_p
    _user32.ReleaseDC.argtypes = [wintypes.HWND, ctypes.c_void_p]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.PrintWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.UINT]
    _user32.PrintWindow.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    _user32.SetCursorPos.restype = wintypes.BOOL
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT
    _user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    _user32.MapVirtualKeyW.restype = wintypes.UINT
    _user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
    _user32.VkKeyScanW.restype = ctypes.c_short

    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.CreateDIBSection.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = ctypes.c_void_p
    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.SelectObject.restype = ctypes.c_void_p
    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.BitBlt.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
    ]
    _gdi32.BitBlt.restype = wintypes.BOOL
    _gdi32.StretchBlt.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD,
    ]
    _gdi32.StretchBlt.restype = wintypes.BOOL
    _gdi32.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdi32.SetStretchBltMode.restype = ctypes.c_int
    _gdi32.SetBrushOrgEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _gdi32.SetBrushOrgEx.restype = wintypes.BOOL
    _gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _gdi32.GdiFlush.argtypes = []
    _gdi32.GdiFlush.restype = wintypes.BOOL
    _gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    _gdi32.CreatePen.restype = ctypes.c_void_p
    _gdi32.MoveToEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _gdi32.MoveToEx.restype = wintypes.BOOL
    _gdi32.LineTo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _gdi32.LineTo.restype = wintypes.BOOL
    _gdi32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdi32.SetBkMode.restype = ctypes.c_int
    _gdi32.SetBkColor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _gdi32.SetBkColor.restype = wintypes.DWORD
    _gdi32.SetTextColor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _gdi32.SetTextColor.restype = wintypes.DWORD
    _gdi32.TextOutW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int]
    _gdi32.TextOutW.restype = wintypes.BOOL
    _gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    _gdi32.CreateFontW.restype = ctypes.c_void_p

    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    _kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalSize.restype = ctypes.c_size_t
    _kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalFree.restype = ctypes.c_void_p

    _ole32.CreateStreamOnHGlobal.argtypes = [
        ctypes.c_void_p, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)
    ]
    _ole32.CreateStreamOnHGlobal.restype = ctypes.c_long
    _ole32.GetHGlobalFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _ole32.GetHGlobalFromStream.restype = ctypes.c_long

    if _gdiplus is not None:
        _gdiplus.GdiplusStartup.argtypes = [
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(_GdiplusStartupInput),
            ctypes.c_void_p,
        ]
        _gdiplus.GdiplusStartup.restype = ctypes.c_int
        _gdiplus.GdiplusShutdown.argtypes = [ctypes.c_size_t]
        _gdiplus.GdiplusShutdown.restype = None
        _gdiplus.GdipCreateBitmapFromHBITMAP.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        ]
        _gdiplus.GdipCreateBitmapFromHBITMAP.restype = ctypes.c_int
        _gdiplus.GdipSaveImageToStream.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_void_p
        ]
        _gdiplus.GdipSaveImageToStream.restype = ctypes.c_int
        _gdiplus.GdipDisposeImage.argtypes = [ctypes.c_void_p]
        _gdiplus.GdipDisposeImage.restype = ctypes.c_int

    # COM vtable method prototypes for IStream
    _COM_RELEASE_PROTO = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
    _COM_SEEK_PROTO = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.c_int64,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_uint64),
    )


# ----------------------------------------------------------------------
# Dataclasses
# ----------------------------------------------------------------------


@dataclass
class ScreenshotResult:
    ok: bool
    mime_type: str = ""
    data_b64: str = ""
    raw_bytes: bytes = b""
    client_width: int = 0
    client_height: int = 0
    image_width: int = 0
    image_height: int = 0
    saved_path: Optional[str] = None
    method: str = ""
    error: str = ""

    def to_dict(self, include_b64: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": self.ok,
            "mime_type": self.mime_type,
            "bytes": len(self.raw_bytes),
            "client_width": self.client_width,
            "client_height": self.client_height,
            "image_width": self.image_width,
            "image_height": self.image_height,
            "saved_path": self.saved_path,
            "method": self.method,
            "error": self.error,
        }
        if include_b64:
            out["data_b64"] = self.data_b64
        return out


@dataclass
class CustomInputResult:
    ok: bool
    action: str
    message: str = ""
    coord_mode: str = ""
    client_x: Optional[int] = None
    client_y: Optional[int] = None
    screen_x: Optional[int] = None
    screen_y: Optional[int] = None
    client_x2: Optional[int] = None
    client_y2: Optional[int] = None
    screen_x2: Optional[int] = None
    screen_y2: Optional[int] = None
    client_width: int = 0
    client_height: int = 0
    steps: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": self.ok,
            "action": self.action,
            "message": self.message,
            "coord_mode": self.coord_mode,
            "client_width": self.client_width,
            "client_height": self.client_height,
            "steps": self.steps,
        }
        if self.client_x is not None:
            out["client_x"] = self.client_x
            out["client_y"] = self.client_y
            out["screen_x"] = self.screen_x
            out["screen_y"] = self.screen_y
        if self.client_x2 is not None:
            out["client_x2"] = self.client_x2
            out["client_y2"] = self.client_y2
            out["screen_x2"] = self.screen_x2
            out["screen_y2"] = self.screen_y2
        return out


# ----------------------------------------------------------------------
# Window / Foreground Helpers
# ----------------------------------------------------------------------


def _rgb(r: int, g: int, b: int) -> int:
    """Convert (R, G, B) to Win32 COLORREF (0x00BBGGRR)."""
    return (r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)


def _get_client_geometry(hwnd: int) -> Tuple[int, int, int, int]:
    """Return (origin_x, origin_y, width, height) of hwnd's client area in physical pixels."""
    crect = wintypes.RECT()
    pt0 = wintypes.POINT(0, 0)
    _user32.GetClientRect(hwnd, ctypes.byref(crect))
    _user32.ClientToScreen(hwnd, ctypes.byref(pt0))
    return int(pt0.x), int(pt0.y), int(crect.right), int(crect.bottom)


def _ensure_foreground(hwnd: int) -> bool:
    """Bring hwnd to foreground, reusing Win32Controller when available."""
    if not IS_WINDOWS:
        return False
    try:
        from .actuator import Win32Controller

        return Win32Controller().ensure_foreground(hwnd)
    except Exception:
        pass

    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, _SW_RESTORE)
        time.sleep(0.15)
    fg = _user32.GetForegroundWindow()
    if fg == hwnd:
        return True
    _user32.SetForegroundWindow(hwnd)
    if _user32.GetForegroundWindow() == hwnd:
        time.sleep(0.08)
        return True
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    cur_tid = _kernel32.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
    try:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(fg_tid, cur_tid, False)
    time.sleep(0.1)
    return _user32.GetForegroundWindow() == hwnd


# ----------------------------------------------------------------------
# DIB / GDI / Encoding Helpers
# ----------------------------------------------------------------------


def _make_topdown_bmi(width: int, height: int) -> "_BITMAPINFO":
    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = _BI_RGB
    bmi.bmiHeader.biSizeImage = width * height * 4
    return bmi


def _create_dib_surface(ref_dc: int, width: int, height: int) -> Tuple[int, int, int, int]:
    """Create a memory DC + 32bpp top-down DIBSection.

    Returns (mem_dc, hbmp, old_bmp, bits_ptr). Caller must clean up via
    _destroy_dib_surface.
    """
    mem_dc = _gdi32.CreateCompatibleDC(ref_dc)
    if not mem_dc:
        raise OSError("CreateCompatibleDC failed")
    bmi = _make_topdown_bmi(width, height)
    bits_ptr = ctypes.c_void_p()
    hbmp = _gdi32.CreateDIBSection(
        mem_dc, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
    )
    if not hbmp or not bits_ptr.value:
        if hbmp:
            _gdi32.DeleteObject(hbmp)
        _gdi32.DeleteDC(mem_dc)
        raise OSError(f"CreateDIBSection({width}x{height}) failed")
    old_bmp = _gdi32.SelectObject(mem_dc, hbmp)
    return int(mem_dc), int(hbmp), int(old_bmp), int(bits_ptr.value)


def _destroy_dib_surface(mem_dc: int, hbmp: int, old_bmp: int) -> None:
    if mem_dc and old_bmp:
        _gdi32.SelectObject(mem_dc, old_bmp)
    if hbmp:
        _gdi32.DeleteObject(hbmp)
    if mem_dc:
        _gdi32.DeleteDC(mem_dc)


def _is_dib_all_black(bits_ptr: int, width: int, height: int) -> bool:
    """Sample 25 evenly spaced pixels (5x5 grid) in a 32bpp top-down DIB."""
    if not bits_ptr or width <= 0 or height <= 0:
        return True
    _gdi32.GdiFlush()
    buf = (ctypes.c_ubyte * (width * height * 4)).from_address(bits_ptr)
    xs = [max(0, min(width - 1, int(width * f))) for f in (0.12, 0.31, 0.50, 0.69, 0.88)]
    ys = [max(0, min(height - 1, int(height * f))) for f in (0.12, 0.31, 0.50, 0.69, 0.88)]
    for y in ys:
        row_off = y * width * 4
        for x in xs:
            off = row_off + x * 4
            if buf[off] != 0 or buf[off + 1] != 0 or buf[off + 2] != 0:
                return False
    return True


def _draw_coordinate_grid(hdc: int, width: int, height: int) -> None:
    """Draw normalized 0.1..0.9 grid lines and crisp coordinate labels onto hdc."""
    shadow_pen = _gdi32.CreatePen(_PS_DOT, 1, _rgb(0, 0, 0))
    line_pen = _gdi32.CreatePen(_PS_DOT, 1, _rgb(0, 235, 255))
    font_h = max(12, min(18, int(round(height / 46.0))))
    font = _gdi32.CreateFontW(
        -font_h,
        0,
        0,
        0,
        _FW_BOLD,
        0,
        0,
        0,
        _DEFAULT_CHARSET,
        _OUT_DEFAULT_PRECIS,
        _CLIP_DEFAULT_PRECIS,
        _CLEARTYPE_QUALITY,
        _FIXED_PITCH | _FF_MODERN,
        "Consolas",
    )

    old_pen = _gdi32.SelectObject(hdc, line_pen)
    old_font = _gdi32.SelectObject(hdc, font) if font else None
    old_bk_mode = _gdi32.SetBkMode(hdc, _TRANSPARENT)
    old_bk_color = _gdi32.SetBkColor(hdc, _rgb(16, 20, 30))
    old_text_color = _gdi32.SetTextColor(hdc, _rgb(255, 232, 64))

    try:
        # 1. Subtle 1px dark shadow lines for legibility on bright cards/UI
        if shadow_pen:
            _gdi32.SelectObject(hdc, shadow_pen)
            for i in range(1, 10):
                frac = i / 10.0
                gx = int(round(width * frac))
                gy = int(round(height * frac))
                if gx + 1 < width:
                    _gdi32.MoveToEx(hdc, gx + 1, 0, None)
                    _gdi32.LineTo(hdc, gx + 1, height)
                if gy + 1 < height:
                    _gdi32.MoveToEx(hdc, 0, gy + 1, None)
                    _gdi32.LineTo(hdc, width, gy + 1)

        # 2. Bright cyan dotted grid lines
        if line_pen:
            _gdi32.SelectObject(hdc, line_pen)
            for i in range(1, 10):
                frac = i / 10.0
                gx = int(round(width * frac))
                gy = int(round(height * frac))
                _gdi32.MoveToEx(hdc, gx, 0, None)
                _gdi32.LineTo(hdc, gx, height)
                _gdi32.MoveToEx(hdc, 0, gy, None)
                _gdi32.LineTo(hdc, width, gy)

        # 3. Opaque high-contrast labels along top and left edges
        _gdi32.SetBkMode(hdc, _OPAQUE)
        for i in range(1, 10):
            label = f"0.{i}"
            frac = i / 10.0
            gx = int(round(width * frac))
            gy = int(round(height * frac))
            # Top edge label (X axis)
            tx = max(2, min(width - font_h * 3, gx + 3))
            _gdi32.TextOutW(hdc, tx, 4, label, len(label))
            # Left edge label (Y axis)
            ty = max(font_h + 6, min(height - font_h - 2, gy + 3))
            _gdi32.TextOutW(hdc, 4, ty, label, len(label))
    finally:
        if old_pen:
            _gdi32.SelectObject(hdc, old_pen)
        if old_font:
            _gdi32.SelectObject(hdc, old_font)
        _gdi32.SetBkMode(hdc, old_bk_mode)
        _gdi32.SetBkColor(hdc, old_bk_color)
        _gdi32.SetTextColor(hdc, old_text_color)
        if shadow_pen:
            _gdi32.DeleteObject(shadow_pen)
        if line_pen:
            _gdi32.DeleteObject(line_pen)
        if font:
            _gdi32.DeleteObject(font)


def encode_bgra_to_png(bgra_bytes: bytes, width: int, height: int, compress_level: int = 6) -> bytes:
    """Pure-Python stdlib PNG encoder (RGB, 8-bit, no alpha) from top-down 32bpp BGRA bytes."""
    expected = width * height * 4
    if len(bgra_bytes) < expected:
        raise ValueError(f"BGRA buffer too short: got {len(bgra_bytes)}, expected {expected}")

    # Convert BGRA -> RGB in C-speed slice steps
    mv = memoryview(bgra_bytes)[:expected]
    rgb = bytearray(width * height * 3)
    rgb[0::3] = mv[2::4]  # R
    rgb[1::3] = mv[1::4]  # G
    rgb[2::3] = mv[0::4]  # B

    row_stride = width * 3
    rgb_mv = memoryview(rgb)
    raw = b"".join(
        b"\x00" + bytes(rgb_mv[y * row_stride : (y + 1) * row_stride]) for y in range(height)
    )
    compressed = zlib.compress(raw, level=compress_level)

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def _encode_hbitmap_gdiplus(hbmp: int, fmt: str, quality: int) -> bytes:
    """Encode an unselected HBITMAP to JPEG or PNG bytes using Windows GDI+ and IStream."""
    if _gdiplus is None:
        raise RuntimeError("gdiplus.dll is not available")

    token = ctypes.c_size_t(0)
    startup_input = _GdiplusStartupInput(1, None, 0, 0)
    status = _gdiplus.GdiplusStartup(ctypes.byref(token), ctypes.byref(startup_input), None)
    if status != 0:
        raise RuntimeError(f"GdiplusStartup failed with status {status}")

    gp_bitmap = ctypes.c_void_p(0)
    pstream = ctypes.c_void_p(0)
    hglobal = ctypes.c_void_p(0)
    try:
        status = _gdiplus.GdipCreateBitmapFromHBITMAP(hbmp, None, ctypes.byref(gp_bitmap))
        if status != 0 or not gp_bitmap.value:
            raise RuntimeError(f"GdipCreateBitmapFromHBITMAP failed with status {status}")

        # fDeleteOnRelease=False so we explicitly release IStream and GlobalFree(hglobal)
        hr = _ole32.CreateStreamOnHGlobal(None, False, ctypes.byref(pstream))
        if hr != 0 or not pstream.value:
            raise RuntimeError(f"CreateStreamOnHGlobal failed with HRESULT {hr:#x}")

        if fmt == "jpeg":
            clsid = _CLSID_JPEG
            q_val = ctypes.c_ulong(max(1, min(100, int(quality))))
            enc_params = _EncoderParameters()
            enc_params.Count = 1
            enc_params.Parameter[0].Guid = _ENCODER_QUALITY_GUID
            enc_params.Parameter[0].NumberOfValues = 1
            enc_params.Parameter[0].Type = _ENCODER_PARAM_VALUE_TYPE_LONG
            enc_params.Parameter[0].Value = ctypes.cast(ctypes.byref(q_val), ctypes.c_void_p)
            params_ptr = ctypes.byref(enc_params)
        else:
            clsid = _CLSID_PNG
            params_ptr = None

        status = _gdiplus.GdipSaveImageToStream(
            gp_bitmap.value, pstream.value, ctypes.byref(clsid), params_ptr
        )
        if status != 0:
            raise RuntimeError(f"GdipSaveImageToStream({fmt}) failed with status {status}")

        # Query exact written byte length via IStream::Seek(0, STREAM_SEEK_END, &end_pos)
        vtable_ptr = ctypes.cast(pstream.value, ctypes.POINTER(ctypes.c_void_p)).contents.value
        vtable = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))
        seek_fn = _COM_SEEK_PROTO(vtable[5])
        end_pos = ctypes.c_uint64(0)
        seek_hr = seek_fn(pstream.value, 0, _STREAM_SEEK_END, ctypes.byref(end_pos))

        hr = _ole32.GetHGlobalFromStream(pstream.value, ctypes.byref(hglobal))
        if hr != 0 or not hglobal.value:
            raise RuntimeError(f"GetHGlobalFromStream failed with HRESULT {hr:#x}")

        alloc_size = int(_kernel32.GlobalSize(hglobal.value))
        data_size = int(end_pos.value) if (seek_hr == 0 and 0 < end_pos.value <= alloc_size) else alloc_size
        if data_size <= 0:
            raise RuntimeError("GDI+ encoded stream is empty")

        locked_ptr = _kernel32.GlobalLock(hglobal.value)
        if not locked_ptr:
            raise RuntimeError("GlobalLock failed")
        try:
            return ctypes.string_at(locked_ptr, data_size)
        finally:
            _kernel32.GlobalUnlock(hglobal.value)
    finally:
        if pstream.value:
            try:
                vtable_ptr = ctypes.cast(pstream.value, ctypes.POINTER(ctypes.c_void_p)).contents.value
                vtable = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))
                release_fn = _COM_RELEASE_PROTO(vtable[2])
                release_fn(pstream.value)
            except Exception:
                pass
        if hglobal.value:
            _kernel32.GlobalFree(hglobal.value)
        if gp_bitmap.value:
            _gdiplus.GdipDisposeImage(gp_bitmap.value)
        _gdiplus.GdiplusShutdown(token.value)


def _read_dib_bgra_via_getdibits(ref_dc: int, hbmp: int, width: int, height: int) -> bytes:
    """Extract top-down 32bpp BGRA bytes from an unselected HBITMAP using GetDIBits."""
    bmi = _make_topdown_bmi(width, height)
    buf = ctypes.create_string_buffer(width * height * 4)
    lines = _gdi32.GetDIBits(ref_dc, hbmp, 0, height, buf, ctypes.byref(bmi), _DIB_RGB_COLORS)
    if lines <= 0:
        raise RuntimeError("GetDIBits failed")
    return buf.raw


# ----------------------------------------------------------------------
# Public API 1: Screenshot Capture
# ----------------------------------------------------------------------


def capture_window_screenshot(
    hwnd: int,
    fmt: str = "jpeg",
    quality: int = 82,
    max_width: int = 1280,
    grid: bool = False,
    save_path: Optional[str] = None,
    ensure_fg: bool = False,
) -> ScreenshotResult:
    """Capture the client area of hwnd as JPEG or PNG with zero third-party dependencies.

    Capture strategy:
    1. Try PrintWindow with PW_CLIENTONLY | PW_RENDERFULLCONTENT (3).
    2. If failed or all-black, try PrintWindow with PW_RENDERFULLCONTENT (2) on full
       window and crop the client area.
    3. If still failed or all-black, automatically fall back to desktop BitBlt
       (bringing hwnd to foreground if needed).
    """
    if not IS_WINDOWS:
        return ScreenshotResult(ok=False, error="Screenshot capture is only supported on Windows.")

    if not hwnd or not _user32.IsWindow(hwnd):
        return ScreenshotResult(ok=False, error=f"Invalid window handle: {hwnd}")

    norm_fmt = (fmt or "jpeg").strip().lower()
    if norm_fmt == "jpg":
        norm_fmt = "jpeg"
    if norm_fmt not in ("jpeg", "png"):
        return ScreenshotResult(ok=False, error=f"Unsupported format '{fmt}'; expected 'jpeg' or 'png'.")

    quality = max(1, min(100, int(quality)))

    if ensure_fg:
        _ensure_foreground(hwnd)

    origin_x, origin_y, cw, ch = _get_client_geometry(hwnd)
    if (cw <= 0 or ch <= 0) and _user32.IsIconic(hwnd):
        _ensure_foreground(hwnd)
        origin_x, origin_y, cw, ch = _get_client_geometry(hwnd)
    if cw <= 0 or ch <= 0:
        return ScreenshotResult(
            ok=False,
            client_width=cw,
            client_height=ch,
            error=f"Window client area is empty ({cw}x{ch}); window may be minimized.",
        )

    screen_dc = _user32.GetDC(None)
    if not screen_dc:
        return ScreenshotResult(ok=False, client_width=cw, client_height=ch, error="GetDC(0) failed.")

    src_dc = src_hbmp = src_old = src_bits = 0
    dst_dc = dst_hbmp = dst_old = dst_bits = 0
    try:
        src_dc, src_hbmp, src_old, src_bits = _create_dib_surface(screen_dc, cw, ch)
        method = ""
        captured = False

        # Attempt 1: PrintWindow directly on client area (PW_CLIENTONLY | PW_RENDERFULLCONTENT = 3)
        if _user32.PrintWindow(hwnd, src_dc, _PW_CLIENTONLY | _PW_RENDERFULLCONTENT):
            if not _is_dib_all_black(src_bits, cw, ch):
                captured = True
                method = "print_window"

        # Attempt 2: Full-window PrintWindow (PW_RENDERFULLCONTENT = 2), then crop client rect
        if not captured:
            wrect = wintypes.RECT()
            if _user32.GetWindowRect(hwnd, ctypes.byref(wrect)):
                ww = int(wrect.right - wrect.left)
                wh = int(wrect.bottom - wrect.top)
                off_x = origin_x - int(wrect.left)
                off_y = origin_y - int(wrect.top)
                if ww >= cw and wh >= ch and off_x >= 0 and off_y >= 0:
                    full_dc = full_hbmp = full_old = 0
                    try:
                        full_dc, full_hbmp, full_old, _ = _create_dib_surface(screen_dc, ww, wh)
                        if _user32.PrintWindow(hwnd, full_dc, _PW_RENDERFULLCONTENT):
                            _gdi32.BitBlt(src_dc, 0, 0, cw, ch, full_dc, off_x, off_y, _SRCCOPY)
                            if not _is_dib_all_black(src_bits, cw, ch):
                                captured = True
                                method = "print_window"
                    finally:
                        _destroy_dib_surface(full_dc, full_hbmp, full_old)

        # Attempt 3: Automatic fallback to desktop BitBlt (ensure foreground if needed)
        if not captured:
            if _user32.GetForegroundWindow() != hwnd:
                _ensure_foreground(hwnd)
                origin_x, origin_y, cw2, ch2 = _get_client_geometry(hwnd)
                if (cw2, ch2) != (cw, ch) and cw2 > 0 and ch2 > 0:
                    _destroy_dib_surface(src_dc, src_hbmp, src_old)
                    src_dc = src_hbmp = src_old = src_bits = 0
                    cw, ch = cw2, ch2
                    src_dc, src_hbmp, src_old, src_bits = _create_dib_surface(screen_dc, cw, ch)
            ok_blt = bool(
                _gdi32.BitBlt(src_dc, 0, 0, cw, ch, screen_dc, origin_x, origin_y, _SRCCOPY | _CAPTUREBLT)
            )
            if not ok_blt:
                ok_blt = bool(
                    _gdi32.BitBlt(src_dc, 0, 0, cw, ch, screen_dc, origin_x, origin_y, _SRCCOPY)
                )
            if not ok_blt:
                return ScreenshotResult(
                    ok=False,
                    client_width=cw,
                    client_height=ch,
                    error="Both PrintWindow and BitBlt failed.",
                )
            method = "bitblt"

        # Optional proportional HALFTONE downscale via StretchBlt
        if max_width > 0 and cw > max_width:
            img_w = int(max_width)
            img_h = max(1, int(round(ch * (img_w / float(cw)))))
            dst_dc, dst_hbmp, dst_old, dst_bits = _create_dib_surface(screen_dc, img_w, img_h)
            _gdi32.SetStretchBltMode(dst_dc, _HALFTONE)
            _gdi32.SetBrushOrgEx(dst_dc, 0, 0, None)
            _gdi32.StretchBlt(dst_dc, 0, 0, img_w, img_h, src_dc, 0, 0, cw, ch, _SRCCOPY)
            final_dc, final_hbmp, final_old, final_bits = dst_dc, dst_hbmp, dst_old, dst_bits
        else:
            img_w, img_h = cw, ch
            final_dc, final_hbmp, final_old, final_bits = src_dc, src_hbmp, src_old, src_bits

        # Optional normalized coordinate grid overlay
        if grid:
            _draw_coordinate_grid(final_dc, img_w, img_h)

        _gdi32.GdiFlush()

        # Unselect HBITMAP from memory DC before passing to GDI+ or GetDIBits
        _gdi32.SelectObject(final_dc, final_old)
        if final_dc == dst_dc:
            dst_old = 0
        else:
            src_old = 0

        # Encode image bytes (GDI+ primary, pure-Python PNG rock-solid fallback)
        raw_bytes: bytes
        out_mime: str
        try:
            raw_bytes = _encode_hbitmap_gdiplus(final_hbmp, norm_fmt, quality)
            out_mime = "image/jpeg" if norm_fmt == "jpeg" else "image/png"
        except Exception:
            # Rock-solid pure-Python PNG fallback
            try:
                bgra = _read_dib_bgra_via_getdibits(screen_dc, final_hbmp, img_w, img_h)
            except Exception:
                bgra = ctypes.string_at(final_bits, img_w * img_h * 4)
            raw_bytes = encode_bgra_to_png(bgra, img_w, img_h)
            out_mime = "image/png"

        saved_abs: Optional[str] = None
        if save_path:
            saved_abs = os.path.abspath(save_path)
            parent = os.path.dirname(saved_abs)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(saved_abs, "wb") as f:
                f.write(raw_bytes)

        return ScreenshotResult(
            ok=True,
            mime_type=out_mime,
            data_b64=base64.b64encode(raw_bytes).decode("ascii"),
            raw_bytes=raw_bytes,
            client_width=cw,
            client_height=ch,
            image_width=img_w,
            image_height=img_h,
            saved_path=saved_abs,
            method=method,
            error="",
        )
    except Exception as exc:
        return ScreenshotResult(
            ok=False,
            client_width=cw,
            client_height=ch,
            error=f"Screenshot capture failed: {exc}",
        )
    finally:
        _destroy_dib_surface(dst_dc, dst_hbmp, dst_old)
        _destroy_dib_surface(src_dc, src_hbmp, src_old)
        _user32.ReleaseDC(None, screen_dc)


# ----------------------------------------------------------------------
# Coordinate Mapping
# ----------------------------------------------------------------------


def _clamp_client_xy(cx: int, cy: int, client_width: int, client_height: int) -> Tuple[int, int]:
    """Clamp client coordinates strictly inside [1, cw-2] x [1, ch-2] to prevent window escape."""
    if client_width >= 3:
        cx = max(1, min(client_width - 2, cx))
    else:
        cx = max(0, min(max(0, client_width - 1), cx))
    if client_height >= 3:
        cy = max(1, min(client_height - 2, cy))
    else:
        cy = max(0, min(max(0, client_height - 1), cy))
    return cx, cy


def map_coordinates(
    x: float,
    y: float,
    client_width: int,
    client_height: int,
    origin_x: int = 0,
    origin_y: int = 0,
    coord_mode: str = "auto",
    ref_width: Optional[int] = None,
    ref_height: Optional[int] = None,
) -> Tuple[int, int, int, int, str]:
    """Map input (x, y) to clamped (client_x, client_y, screen_x, screen_y, resolved_mode).

    Supported coord_mode values:
    - "auto": if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 -> "normalized", else "client_px".
    - "normalized": (0..1, 0..1) top-left origin matching screenshot.
    - "client_px": client-relative pixels (top-left origin).
    - "image_px": pixel coords on a downscaled screenshot (ref_width x ref_height).
    - "unity_px": Unity bottom-left pixel coords matching md_ui_state @(x,y).
    """
    if client_width <= 0 or client_height <= 0:
        raise ValueError(f"Invalid client dimensions: {client_width}x{client_height}")

    mode = (coord_mode or "auto").strip().lower()
    if mode == "auto":
        if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
            mode = "normalized"
        else:
            mode = "client_px"

    if mode == "normalized":
        cx = int(round(x * (client_width - 1)))
        cy = int(round(y * (client_height - 1)))
    elif mode == "client_px":
        cx = int(round(x))
        cy = int(round(y))
    elif mode == "image_px":
        rw = float(ref_width) if ref_width and ref_width > 0 else 0.0
        rh = float(ref_height) if ref_height and ref_height > 0 else 0.0
        if rw > 0 and rh <= 0:
            rh = rw * (client_height / float(client_width))
        elif rh > 0 and rw <= 0:
            rw = rh * (client_width / float(client_height))
        if rw <= 0 or rh <= 0:
            raise ValueError("coord_mode='image_px' requires positive ref_width and/or ref_height.")
        cx = int(round(x * (client_width / rw)))
        cy = int(round(y * (client_height / rh)))
    elif mode == "unity_px":
        cx = int(round(x))
        cy = int(round(client_height - 1 - y))
    else:
        raise ValueError(
            f"Unsupported coord_mode '{coord_mode}'; expected auto/normalized/client_px/image_px/unity_px."
        )

    cx, cy = _clamp_client_xy(cx, cy, client_width, client_height)
    return cx, cy, origin_x + cx, origin_y + cy, mode


# ----------------------------------------------------------------------
# Low-level SendInput Mouse & Keyboard Helpers
# ----------------------------------------------------------------------

_MODIFIER_VK: Dict[str, int] = {
    "CTRL": 0x11,
    "CONTROL": 0x11,
    "LCTRL": 0xA2,
    "RCTRL": 0xA3,
    "ALT": 0x12,
    "MENU": 0x12,
    "LALT": 0xA4,
    "RALT": 0xA5,
    "SHIFT": 0x10,
    "LSHIFT": 0xA0,
    "RSHIFT": 0xA1,
    "WIN": 0x5B,
    "LWIN": 0x5B,
    "META": 0x5B,
    "SUPER": 0x5B,
    "RWIN": 0x5C,
}

_KEY_VK_MAP: Dict[str, int] = {
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "TAB": 0x09,
    "SPACE": 0x20,
    "SPACEBAR": 0x20,
    "BACKSPACE": 0x08,
    "BS": 0x08,
    "BACK": 0x08,
    "DELETE": 0x2E,
    "DEL": 0x2E,
    "INSERT": 0x2D,
    "INS": 0x2D,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "HOME": 0x24,
    "END": 0x23,
    "PAGEUP": 0x21,
    "PGUP": 0x21,
    "PAGEDOWN": 0x22,
    "PGDN": 0x22,
    "CAPSLOCK": 0x14,
    "CAPS": 0x14,
    "PRINTSCREEN": 0x2C,
    "PRTSC": 0x2C,
    "PAUSE": 0x13,
    "PLUS": 0xBB,
    "MINUS": 0xBD,
    **{f"F{i}": 0x6F + i for i in range(1, 25)},
    **_MODIFIER_VK,
}

_EXTENDED_VKS = frozenset(
    {
        0x21,  # PGUP
        0x22,  # PGDN
        0x23,  # END
        0x24,  # HOME
        0x25,  # LEFT
        0x26,  # UP
        0x27,  # RIGHT
        0x28,  # DOWN
        0x2D,  # INSERT
        0x2E,  # DELETE
        0x5B,  # LWIN
        0x5C,  # RWIN
        0xA3,  # RCTRL
        0xA5,  # RALT
    }
)


def _resolve_single_key(token: str) -> Tuple[int, bool]:
    """Resolve a single key name/character into (vk_code, needs_shift)."""
    raw = token.strip()
    if not raw:
        raise ValueError("Empty key token")
    upper = raw.upper()
    if upper in _KEY_VK_MAP:
        return _KEY_VK_MAP[upper], False
    if len(raw) == 1:
        ch = raw
        if "a" <= ch <= "z":
            return ord(ch.upper()), False
        if "A" <= ch <= "Z":
            return ord(ch), False
        if "0" <= ch <= "9":
            return ord(ch), False
        if IS_WINDOWS:
            res = _user32.VkKeyScanW(ch)
            if res != -1:
                vk = res & 0xFF
                shift_state = (res >> 8) & 0xFF
                return vk, bool(shift_state & 1)
    raise ValueError(f"Unknown key token: '{token}'")


def parse_key_combo(key_spec: str) -> Tuple[List[int], int]:
    """Parse a key or combo string (e.g. 'ESC', 'CTRL+A', 'SHIFT+TAB') into (modifier_vks, main_vk)."""
    spec = (key_spec or "").strip()
    if not spec:
        raise ValueError("key must be a non-empty string")

    # Handle literal '+' or trailing '++' (e.g. 'CTRL++')
    if spec == "+":
        vk, need_shift = _resolve_single_key("+")
        return ([0x10] if need_shift else []), vk

    parts: List[str] = []
    if spec.endswith("++"):
        prefix = spec[:-2]
        parts = [p for p in prefix.split("+") if p.strip()] + ["+"]
    else:
        parts = [p.strip() for p in spec.split("+") if p.strip()]

    if not parts:
        raise ValueError(f"Invalid key specification: '{key_spec}'")

    mod_vks: List[int] = []
    for p in parts[:-1]:
        up = p.upper()
        if up in _MODIFIER_VK:
            vk = _MODIFIER_VK[up]
        else:
            vk, _ = _resolve_single_key(p)
        if vk not in mod_vks:
            mod_vks.append(vk)

    main_vk, need_shift = _resolve_single_key(parts[-1])
    if need_shift and 0x10 not in mod_vks and 0xA0 not in mod_vks and 0xA1 not in mod_vks:
        mod_vks.append(0x10)
    return mod_vks, main_vk


def _send_mouse_flag(dw_flags: int, mouse_data: int = 0) -> None:
    inp = _INPUT(
        type=_INPUT_MOUSE,
        mi=_MOUSEINPUT(0, 0, int(mouse_data) & 0xFFFFFFFF, dw_flags, 0, 0),
    )
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_vk(vk: int, key_up: bool = False) -> None:
    scan = _user32.MapVirtualKeyW(vk, 0)
    flags = _KEYEVENTF_KEYUP if key_up else 0
    if vk in _EXTENDED_VKS:
        flags |= _KEYEVENTF_EXTENDEDKEY
    inp = _INPUT(type=_INPUT_KEYBOARD, ki=_KEYBDINPUT(vk, scan, flags, 0, 0))
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_unicode_code_unit(code_unit: int) -> None:
    down = _INPUT(
        type=_INPUT_KEYBOARD,
        ki=_KEYBDINPUT(0, code_unit, _KEYEVENTF_UNICODE, 0, 0),
    )
    up = _INPUT(
        type=_INPUT_KEYBOARD,
        ki=_KEYBDINPUT(0, code_unit, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, 0),
    )
    arr = (_INPUT * 2)(down, up)
    _user32.SendInput(2, arr, ctypes.sizeof(_INPUT))


def _send_left_click(hold_sec: float) -> None:
    _send_mouse_flag(_MOUSEEVENTF_LEFTDOWN)
    time.sleep(hold_sec)
    _send_mouse_flag(_MOUSEEVENTF_LEFTUP)


def _send_right_click(hold_sec: float) -> None:
    _send_mouse_flag(_MOUSEEVENTF_RIGHTDOWN)
    time.sleep(hold_sec)
    _send_mouse_flag(_MOUSEEVENTF_RIGHTUP)


# ----------------------------------------------------------------------
# Public API 2: Custom Win32 Input
# ----------------------------------------------------------------------


def send_custom_input(
    hwnd: int,
    action: str,
    x: Optional[float] = None,
    y: Optional[float] = None,
    x2: Optional[float] = None,
    y2: Optional[float] = None,
    coord_mode: str = "auto",
    ref_width: Optional[int] = None,
    ref_height: Optional[int] = None,
    delta: int = 0,
    steps: int = 1,
    key: Optional[str] = None,
    text: Optional[str] = None,
    hold_ms: int = 50,
    post_wait_ms: int = 350,
    ensure_fg: bool = True,
) -> CustomInputResult:
    """Execute a safe, client-clamped Win32 mouse/keyboard action on hwnd.

    Supported actions:
    - "click": left click at (x, y)
    - "right_click": right click at (x, y)
    - "double_click": two left clicks with 60ms gap at (x, y)
    - "move": move cursor to (x, y)
    - "drag": left-down at (x, y) -> 12-step interpolated move (~250ms) to (x2, y2) -> left-up
    - "scroll": optional move to (x, y), then MOUSEEVENTF_WHEEL (delta * 120, repeated `steps` times)
    - "key": press virtual key or combo (e.g. 'ESC', 'ENTER', 'CTRL+A', 'F1')
    - "type_text": optional left-click at (x, y) to focus, then Unicode SendInput typing
    """
    act = (action or "").strip().lower()
    if not IS_WINDOWS:
        return CustomInputResult(ok=False, action=act, message="Custom input is only supported on Windows.")

    if not hwnd or not _user32.IsWindow(hwnd):
        return CustomInputResult(ok=False, action=act, message=f"Invalid window handle: {hwnd}")

    valid_actions = {
        "click",
        "right_click",
        "double_click",
        "move",
        "drag",
        "scroll",
        "key",
        "type_text",
    }
    if act not in valid_actions:
        return CustomInputResult(
            ok=False,
            action=act,
            message=f"Unsupported action '{action}'; expected one of {sorted(valid_actions)}.",
        )

    hold_sec = max(0.01, min(5.0, hold_ms / 1000.0))
    post_wait_sec = max(0.0, min(10.0, post_wait_ms / 1000.0))

    if ensure_fg:
        _ensure_foreground(hwnd)

    origin_x, origin_y, cw, ch = _get_client_geometry(hwnd)
    if cw <= 0 or ch <= 0:
        return CustomInputResult(
            ok=False,
            action=act,
            client_width=cw,
            client_height=ch,
            message=f"Window client area is empty ({cw}x{ch}); window may be minimized.",
        )

    # Resolve coordinates according to action requirements
    cx = cy = sx = sy = None
    cx2 = cy2 = sx2 = sy2 = None
    resolved_mode = ""

    needs_xy = act in ("click", "right_click", "double_click", "move", "drag")
    has_xy = x is not None and y is not None
    if needs_xy and not has_xy:
        return CustomInputResult(
            ok=False,
            action=act,
            client_width=cw,
            client_height=ch,
            message=f"Action '{act}' requires both x and y coordinates.",
        )
    if act == "drag" and (x2 is None or y2 is None):
        return CustomInputResult(
            ok=False,
            action=act,
            client_width=cw,
            client_height=ch,
            message="Action 'drag' requires x, y, x2, and y2 coordinates.",
        )

    try:
        effective_mode = (coord_mode or "auto").strip().lower()
        if act == "drag" and effective_mode == "auto":
            assert x is not None and y is not None and x2 is not None and y2 is not None
            if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 and 0.0 <= x2 <= 1.0 and 0.0 <= y2 <= 1.0:
                effective_mode = "normalized"
            else:
                effective_mode = "client_px"

        if has_xy:
            assert x is not None and y is not None
            cx, cy, sx, sy, resolved_mode = map_coordinates(
                x, y, cw, ch, origin_x, origin_y, effective_mode, ref_width, ref_height
            )
        if act == "drag":
            assert x2 is not None and y2 is not None
            cx2, cy2, sx2, sy2, resolved_mode = map_coordinates(
                x2, y2, cw, ch, origin_x, origin_y, resolved_mode or effective_mode, ref_width, ref_height
            )
    except ValueError as exc:
        return CustomInputResult(
            ok=False,
            action=act,
            client_width=cw,
            client_height=ch,
            message=str(exc),
        )

    step_log: List[str] = []

    if act == "click":
        assert sx is not None and sy is not None
        _user32.SetCursorPos(sx, sy)
        time.sleep(0.03)
        _send_left_click(hold_sec)
        step_log.append(f"click@client({cx},{cy})/screen({sx},{sy})")

    elif act == "right_click":
        assert sx is not None and sy is not None
        _user32.SetCursorPos(sx, sy)
        time.sleep(0.03)
        _send_right_click(hold_sec)
        step_log.append(f"right_click@client({cx},{cy})/screen({sx},{sy})")

    elif act == "double_click":
        assert sx is not None and sy is not None
        _user32.SetCursorPos(sx, sy)
        time.sleep(0.03)
        _send_left_click(hold_sec)
        time.sleep(0.06)
        _send_left_click(hold_sec)
        step_log.append(f"double_click@client({cx},{cy})/screen({sx},{sy})")

    elif act == "move":
        assert sx is not None and sy is not None
        _user32.SetCursorPos(sx, sy)
        step_log.append(f"move@client({cx},{cy})/screen({sx},{sy})")

    elif act == "drag":
        assert sx is not None and sy is not None and sx2 is not None and sy2 is not None
        _user32.SetCursorPos(sx, sy)
        time.sleep(0.03)
        _send_mouse_flag(_MOUSEEVENTF_LEFTDOWN)
        time.sleep(hold_sec)
        drag_steps = 12
        step_delay = 0.25 / drag_steps
        for i in range(1, drag_steps + 1):
            t = i / float(drag_steps)
            ix = int(round(sx + (sx2 - sx) * t))
            iy = int(round(sy + (sy2 - sy) * t))
            _user32.SetCursorPos(ix, iy)
            time.sleep(step_delay)
        time.sleep(0.03)
        _send_mouse_flag(_MOUSEEVENTF_LEFTUP)
        step_log.append(
            f"drag@client({cx},{cy})->({cx2},{cy2})/screen({sx},{sy})->({sx2},{sy2})"
        )

    elif act == "scroll":
        if delta == 0:
            return CustomInputResult(
                ok=False,
                action=act,
                client_width=cw,
                client_height=ch,
                message="Action 'scroll' requires a non-zero delta (positive=up, negative=down).",
            )
        if sx is not None and sy is not None:
            _user32.SetCursorPos(sx, sy)
            time.sleep(0.03)
            step_log.append(f"move@client({cx},{cy})/screen({sx},{sy})")
        wheel_steps = max(1, min(50, int(steps)))
        wheel_amount = int(delta) * 120
        for i in range(wheel_steps):
            _send_mouse_flag(_MOUSEEVENTF_WHEEL, wheel_amount)
            if i + 1 < wheel_steps:
                time.sleep(0.035)
        step_log.append(f"scroll(delta={delta},wheel={wheel_amount},steps={wheel_steps})")

    elif act == "key":
        if not key or not key.strip():
            return CustomInputResult(
                ok=False,
                action=act,
                client_width=cw,
                client_height=ch,
                message="Action 'key' requires a non-empty key string.",
            )
        try:
            mod_vks, main_vk = parse_key_combo(key)
        except ValueError as exc:
            return CustomInputResult(
                ok=False,
                action=act,
                client_width=cw,
                client_height=ch,
                message=str(exc),
            )
        for mvk in mod_vks:
            _send_vk(mvk, key_up=False)
            time.sleep(0.015)
        _send_vk(main_vk, key_up=False)
        time.sleep(hold_sec)
        _send_vk(main_vk, key_up=True)
        for mvk in reversed(mod_vks):
            time.sleep(0.015)
            _send_vk(mvk, key_up=True)
        step_log.append(f"key({key.strip()})")

    elif act == "type_text":
        if text is None:
            return CustomInputResult(
                ok=False,
                action=act,
                client_width=cw,
                client_height=ch,
                message="Action 'type_text' requires a text string.",
            )
        if sx is not None and sy is not None:
            _user32.SetCursorPos(sx, sy)
            time.sleep(0.03)
            _send_left_click(hold_sec)
            time.sleep(0.08)
            step_log.append(f"focus_click@client({cx},{cy})/screen({sx},{sy})")

        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        for ch_char in normalized_text:
            if ch_char == "\n":
                _send_vk(0x0D, key_up=False)
                time.sleep(0.02)
                _send_vk(0x0D, key_up=True)
            elif ch_char == "\t":
                _send_vk(0x09, key_up=False)
                time.sleep(0.02)
                _send_vk(0x09, key_up=True)
            else:
                u16 = ch_char.encode("utf-16-le")
                for offset in range(0, len(u16), 2):
                    code_unit = struct.unpack_from("<H", u16, offset)[0]
                    _send_unicode_code_unit(code_unit)
            time.sleep(0.01)
        step_log.append(f"type_text(len={len(normalized_text)})")

    if post_wait_sec > 0:
        time.sleep(post_wait_sec)

    return CustomInputResult(
        ok=True,
        action=act,
        message="ok",
        coord_mode=resolved_mode,
        client_x=cx,
        client_y=cy,
        screen_x=sx,
        screen_y=sy,
        client_x2=cx2,
        client_y2=cy2,
        screen_x2=sx2,
        screen_y2=sy2,
        client_width=cw,
        client_height=ch,
        steps=step_log,
    )
