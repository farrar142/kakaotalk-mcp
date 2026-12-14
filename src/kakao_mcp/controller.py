"""Win32 API wrapper for KakaoTalk PC automation."""
import os
import sys
import time
import ctypes
import shutil
import hashlib
import functools
import re
import subprocess
import threading
from collections import deque
from typing import Optional, List, Dict

import win32gui
import win32api
import win32con
import win32clipboard
import win32process

from . import config


def _log(msg: str):
    """Write debug message to stderr (visible in MCP server logs)."""
    print(f"[kakao-controller] {msg}", file=sys.stderr, flush=True)


class _UiLock:
    """Re-entrant lock held for every UI interaction (tool calls, monitor and
    history polls), so nothing clicks, types or copies in the middle of another
    operation.

    Besides the in-process lock it holds a named mutex, so a second server or
    script driving KakaoTalk in this session waits too: the clipboard and the
    focus are shared, and two processes copying chats at once mix rooms up.
    """
    MUTEX_NAME = "Local\\kakaotalk-mcp-ui"
    TIMEOUT_MS = 120_000
    WAIT_TIMEOUT = 0x102

    def __init__(self):
        self._lock = threading.RLock()
        self._mutex = ctypes.windll.kernel32.CreateMutexW(None, False, self.MUTEX_NAME)

    def __enter__(self):
        self._lock.acquire()
        if ctypes.windll.kernel32.WaitForSingleObject(self._mutex, self.TIMEOUT_MS) == self.WAIT_TIMEOUT:
            self._lock.release()
            raise TimeoutError("Another process has been using KakaoTalk for 2 minutes")
        return self

    def __exit__(self, *exc):
        ctypes.windll.kernel32.ReleaseMutex(self._mutex)
        self._lock.release()


UI_LOCK = _UiLock()


def ui_exclusive(fn):
    """Run a tool under UI_LOCK and a LinkGuard; closed link windows are reported
    in the result's ``link_warnings``."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with UI_LOCK:
            guard = LinkGuard(context=fn.__name__)
            result = fn(*args, **kwargs)
            events = guard.check()
        if events and isinstance(result, dict):
            result["link_warnings"] = result.get("link_warnings", []) + events
        return result
    return wrapper


# ---------------------------------------------------------------------------
# Accidentally opened links
# ---------------------------------------------------------------------------

BROWSER_EXES = {"chrome.exe", "msedge.exe", "firefox.exe", "whale.exe", "opera.exe",
                "brave.exe", "iexplore.exe", "naverwhale.exe"}
LINK_EVENTS: deque = deque(maxlen=50)  # recent closed link windows, for kakao_history_status
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_COUNTER = re.compile(r"^\(\d+\+?\)\s*")  # "(3) YouTube": unread counts change titles


def _exe_name(pid: int) -> str:
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        k32.CloseHandle(h)


def _top_windows() -> Dict[int, tuple]:
    """Visible top-level windows: hwnd -> (pid, title)."""
    found: Dict[int, tuple] = {}

    def _cb(hwnd, _):
        try:
            if win32gui.IsWindowVisible(hwnd):
                found[hwnd] = (win32process.GetWindowThreadProcessId(hwnd)[1], win32gui.GetWindowText(hwnd))
        except Exception:
            pass  # closed while enumerating
        return True

    win32gui.EnumWindows(_cb, None)
    return found


def _has_webview(hwnd: int) -> bool:
    classes: List[str] = []
    try:
        win32gui.EnumChildWindows(hwnd, lambda c, _: classes.append(win32gui.GetClassName(c)) or True, None)
    except Exception:
        pass
    return any(c.startswith("Chrome_") for c in classes)


class LinkGuard:
    """Detect and close windows that a stray click on a link opened.

    Snapshot the windows before a UI operation, then ``check()`` after it:

    - a new browser window (WM_CLOSE; links often open in the background), or
      a browser window whose title changed other than an unread counter such
      as "(3) YouTube" (a new tab: brought to the front, then Ctrl+W);
    - a new KakaoTalk window holding a web view (link preview / in-app browser);
    - with ``strict`` (operations that open nothing, such as copying a chat): a new
      link confirmation ("주의 … 연결하기 / 취소"). Other new KakaoTalk windows are
      left alone: KakaoTalkShadowWnd and untitled helpers appear when a room is
      first activated.

    Afterwards the window that was in the foreground before gets the focus back.
    """

    def __init__(self, context: str = "", strict: bool = False):
        self.context = context
        self.strict = strict
        self.before = _top_windows()
        self.foreground = _user32.GetForegroundWindow()
        self.closed: List[int] = []
        main = win32gui.FindWindow(config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE)
        self.kakao_pid = win32process.GetWindowThreadProcessId(main)[1] if main else None

    def check(self) -> List[str]:
        events: List[str] = []
        fg = _user32.GetForegroundWindow()
        for hwnd, (pid, title) in _top_windows().items():
            try:
                event = self._check_window(hwnd, pid, title)
            except Exception:
                if win32gui.IsWindow(hwnd):
                    raise
                continue  # closed in the meantime: nothing to do
            if event:
                events.append(event)
        if events:
            # WM_CLOSE is asynchronous: wait for the windows to go before taking the
            # focus back, or Windows activates whatever was behind them afterwards
            end = time.time() + 3
            while time.time() < end and any(win32gui.IsWindow(h) and win32gui.IsWindowVisible(h)
                                            for h in self.closed):
                time.sleep(0.1)
            if self.foreground and win32gui.IsWindow(self.foreground):
                for _ in range(3):
                    bring_window_to_front(self.foreground)
                    time.sleep(config.WINDOW_ACTIVATE_WAIT_SEC)
                    if _user32.GetForegroundWindow() == self.foreground:
                        break
        return events

    def _check_window(self, hwnd: int, pid: int, title: str) -> Optional[str]:
        if pid == self.kakao_pid:
            if hwnd in self.before or self._is_ad(hwnd):
                return None
            if _has_webview(hwnd):
                return self._close(hwnd, f"KakaoTalk web view '{title}'")
            if self.strict and is_link_confirmation(hwnd):
                return self._close(hwnd, "link confirmation")
            return None
        if _exe_name(pid) not in BROWSER_EXES:
            return None
        if hwnd not in self.before:
            return self._close(hwnd, f"browser window '{title}'")
        if _COUNTER.sub("", self.before[hwnd][1]) == _COUNTER.sub("", title):
            return None
        bring_window_to_front(hwnd)
        time.sleep(config.WINDOW_ACTIVATE_WAIT_SEC)
        if _user32.GetForegroundWindow() == hwnd:
            _send_ctrl_key_combo(0x57)  # Ctrl+W closes the tab the link opened
            return self._log_event(f"closed browser tab '{title}'")
        return self._log_event(f"browser tab '{title}' opened but could not be closed")

    def _is_ad(self, hwnd: int) -> bool:
        """The ad banner (a web view ~100 px high) KakaoTalk attaches to its main window."""
        r = win32gui.GetWindowRect(hwnd)
        main = win32gui.FindWindow(config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE)
        return bool(main) and win32gui.GetWindow(hwnd, win32con.GW_OWNER) == main and r[3] - r[1] <= 120

    def _close(self, hwnd: int, what: str) -> str:
        # WM_CLOSE also answers 취소 on KakaoTalk dialogs such as "외부 링크로 이동"
        self.closed.append(hwnd)
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return self._log_event(f"closed {what}")

    def _log_event(self, text: str) -> str:
        msg = f"{text} (opened during {self.context}; probably a link was clicked)"
        LINK_EVENTS.append({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "event": msg})
        _log(f"LinkGuard: {msg}")
        return msg


def is_link_confirmation(hwnd: int, owner: Optional[int] = None) -> bool:
    """The link confirmation ("주의 / 친구가 아닌 사용자가 보낸 링크는 … 연결하기 / 취소").

    An untitled KakaoTalk dialog of a fixed size (scaled by the window's DPI), owned by
    ``owner`` when given, with the "주의" heading (template, no OCR). The heading tells
    it from the room's leave confirmation, which is about the same size. PrintWindow
    shot, so it works behind other windows.
    """
    from . import screen, templates
    if win32gui.GetWindowText(hwnd) or win32gui.GetClassName(hwnd) != config.KAKAO_CHAT_WINDOW_CLASS:
        return False
    if owner is not None and win32gui.GetWindow(hwnd, win32con.GW_OWNER) != owner:
        return False
    scale = screen.dpi_scale(hwnd)
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = config.LINK_DIALOG_SIZE
    tol = config.LINK_DIALOG_SIZE_TOLERANCE * scale
    if abs(right - left - w * scale) > tol or abs(bottom - top - h * scale) > tol:
        return False
    return templates.window_matches(hwnd, config.LINK_DIALOG_TEMPLATE)


def close_link_dialogs(room_hwnd: int) -> List[str]:
    """Cancel link confirmations left over the room (WM_CLOSE = 취소).
    They are modal, so the room ignores input until they are closed."""
    closed: List[str] = []
    for hwnd in _top_windows():
        try:
            if not is_link_confirmation(hwnd, owner=room_hwnd):
                continue
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            end = time.time() + 3
            while time.time() < end and win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd):
                time.sleep(0.1)
            msg = f"declined a leftover link confirmation over '{win32gui.GetWindowText(room_hwnd)}'"
            LINK_EVENTS.append({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "event": msg})
            _log(f"LinkGuard: {msg}")
            closed.append(msg)
        except Exception as e:
            if win32gui.IsWindow(hwnd):
                _log(f"LinkGuard: could not check dialog {hwnd:#x}: {e}")
    return closed


def focus_child(top: int, child: int) -> bool:
    """Give keyboard focus to ``child`` without clicking it (``top`` must be in front).

    Clicking the message list could hit a link, a profile or an image.
    """
    tid = win32process.GetWindowThreadProcessId(top)[0]
    me = win32api.GetCurrentThreadId()
    if not _user32.AttachThreadInput(me, tid, True):
        return False
    try:
        _user32.SetFocus(child)
        return _user32.GetFocus() == child
    finally:
        _user32.AttachThreadInput(me, tid, False)


# ---------------------------------------------------------------------------
# Window discovery
# ---------------------------------------------------------------------------

def is_kakaotalk_running() -> Dict:
    """Check if KakaoTalk main window exists.

    Returns:
        Dict with running (bool), hwnd (int|None), pid (int|None).
    """
    hwnd = win32gui.FindWindow(
        config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE
    )
    if hwnd == 0:
        return {"running": False, "hwnd": None, "pid": None}
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return {"running": True, "hwnd": hwnd, "pid": pid}


def is_board_window(hwnd: int) -> bool:
    """A 톡게시판 window: titled like its room, but holds Moim* views, not the chat list."""
    names: List[str] = []

    def _cb(child, _):
        names.append(win32gui.GetWindowText(child))
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _cb, None)
    except Exception:
        pass
    return any(n.startswith("Moim") for n in names)


def find_chat_window(room_name: str) -> Optional[int]:
    """Find a chat window by exact title (room name).

    The room's 톡게시판 window has the same title and is skipped.
    Returns hwnd or None.
    """
    results: List[int] = []

    def _cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            cls = win32gui.GetClassName(hwnd)
            title = win32gui.GetWindowText(hwnd)
            if cls == config.KAKAO_CHAT_WINDOW_CLASS and title == room_name:
                results.append(hwnd)
        return True

    win32gui.EnumWindows(_cb, None)
    rooms = [h for h in results if not is_board_window(h)]
    return rooms[0] if rooms else None


def list_chat_windows() -> List[Dict]:
    """List all currently open KakaoTalk chat windows.

    Returns list of dicts with hwnd and title.
    """
    main_hwnd = win32gui.FindWindow(
        config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE
    )
    windows: List[Dict] = []

    def _cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            cls = win32gui.GetClassName(hwnd)
            title = win32gui.GetWindowText(hwnd)
            if (
                cls == config.KAKAO_CHAT_WINDOW_CLASS
                and hwnd != main_hwnd
                and title
                and title != config.KAKAO_MAIN_WINDOW_TITLE
            ):
                windows.append({"hwnd": hwnd, "title": title})
        return True

    win32gui.EnumWindows(_cb, None)
    return [w for w in windows if not is_board_window(w["hwnd"])]


def find_child_window_recursive(parent_hwnd: int, class_name: str) -> Optional[int]:
    """Recursively search for a child window by class name.

    Needed because RICHEDIT50W may be nested several levels deep.
    Returns hwnd or None.
    """
    found: List[int] = []

    def _cb(hwnd, _):
        if win32gui.GetClassName(hwnd) == class_name:
            found.append(hwnd)
            return False  # stop enumeration
        return True

    try:
        win32gui.EnumChildWindows(parent_hwnd, _cb, None)
    except Exception:
        pass
    return found[0] if found else None


def bring_window_to_front(hwnd: int):
    """Restore and bring a window to the foreground.

    Uses ctypes directly (not pywin32) to avoid exceptions on failure,
    and simulates Alt keypress to bypass Windows foreground restrictions.
    """
    VK_MENU = 0x12  # Alt key
    SW_SHOW = 5
    SW_RESTORE = 9
    HWND_TOPMOST = -1
    HWND_NOTOPMOST = -2
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_SHOWWINDOW = 0x0040

    _user32.ShowWindow(hwnd, SW_RESTORE)

    # Simulate Alt keypress to unlock SetForegroundWindow. Not when the window is
    # already in front: an Alt tap there puts it in menu mode, and the next Enter
    # opens its system menu (이동 / 크기 조정 / 닫기) instead of reaching it.
    if _user32.GetForegroundWindow() != hwnd:
        _user32.keybd_event(VK_MENU, 0, 0, 0)
        _user32.keybd_event(VK_MENU, 0, config.KEYEVENTF_KEYUP, 0)

    # Use ctypes SetForegroundWindow (returns 0 on fail, no exception)
    _user32.SetForegroundWindow(hwnd)

    # Also temporarily set topmost to ensure visibility
    _user32.SetWindowPos(
        hwnd, HWND_TOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
    )
    _user32.SetWindowPos(
        hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
    )


FOREGROUND_ERROR = (
    "Could not bring '{name}' to the foreground, so keyboard/clipboard input would not reach it. "
    "The VM desktop is probably not being displayed: keep the Hyper-V/RDP window open (not minimized) "
    "and the screen unlocked."
)


def activate_window(hwnd: int, name: str = "") -> Optional[str]:
    """Bring ``hwnd`` to the foreground and confirm it. Returns an error message or None.

    Keyboard events go to whichever window has focus, so callers must not type
    or paste when this fails. It fails when the desktop isn't rendered — e.g. a
    minimized Hyper-V enhanced-session/RDP window or a locked screen.
    """
    for _ in range(2):
        bring_window_to_front(hwnd)
        time.sleep(config.WINDOW_ACTIVATE_WAIT_SEC)
        if _user32.GetForegroundWindow() == hwnd:
            return None
        time.sleep(0.3)
    _log(f"activate_window failed for {name!r}: foreground is {_user32.GetForegroundWindow():#x}")
    return FOREGROUND_ERROR.format(name=name or hex(hwnd))


def _edit_text(edit_hwnd: int) -> str:
    """Current text of an edit control in another process (WM_GETTEXT).

    KakaoTalk's empty input box holds its placeholder ("메시지 입력") as text.
    """
    buf = ctypes.create_unicode_buffer(8192)
    _user32.SendMessageW(edit_hwnd, 0x000D, len(buf), buf)  # WM_GETTEXT
    return buf.value


def _empty_clipboard():
    try:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Keyboard helpers
# ---------------------------------------------------------------------------

_user32 = ctypes.windll.user32


def _press_key(vk: int, shift: bool = False):
    """Press and release a single key via keybd_event, optionally with Shift."""
    VK_SHIFT = 0x10
    if shift:
        _user32.keybd_event(VK_SHIFT, 0, 0, 0)
        time.sleep(0.01)
    _user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.01)
    _user32.keybd_event(vk, 0, config.KEYEVENTF_KEYUP, 0)
    if shift:
        time.sleep(0.01)
        _user32.keybd_event(VK_SHIFT, 0, config.KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)


def _send_ctrl_key_combo(vk_key: int):
    """Send Ctrl+<key> combo using keybd_event (requires foreground focus)."""
    _user32.keybd_event(config.VK_CONTROL, 0, 0, 0)
    time.sleep(0.02)
    _user32.keybd_event(vk_key, 0, 0, 0)
    time.sleep(0.02)
    _user32.keybd_event(vk_key, 0, config.KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    _user32.keybd_event(config.VK_CONTROL, 0, config.KEYEVENTF_KEYUP, 0)


# ---------------------------------------------------------------------------
# Clipboard helpers
# ---------------------------------------------------------------------------

def _read_clipboard_text(max_retries: int = None, interval_sec: float = None) -> str:
    """Read text from clipboard with retry logic."""
    if max_retries is None:
        max_retries = config.CLIPBOARD_MAX_RETRIES
    if interval_sec is None:
        interval_sec = config.CLIPBOARD_RETRY_INTERVAL_SEC

    for _ in range(max_retries):
        try:
            win32clipboard.OpenClipboard()
            try:
                data = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                return data if data else ""
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(interval_sec)
    return ""


# ---------------------------------------------------------------------------
# Message sending
# ---------------------------------------------------------------------------

def send_message_to_room(room_name: str, text: str) -> Dict:
    """Send a text message to a KakaoTalk chat room.

    Pastes text via clipboard into RICHEDIT50W and sends with keybd_event Enter.
    NOTE: This briefly brings the chat window to the foreground.

    Returns:
        Dict with success (bool) and message or error.
    """
    hwnd = find_chat_window(room_name)
    if hwnd is None:
        return {"success": False, "error": f"Chat window '{room_name}' not found"}

    edit_hwnd = find_child_window_recursive(hwnd, config.KAKAO_EDIT_CLASS)
    if edit_hwnd is None:
        return {"success": False, "error": f"Edit control not found in '{room_name}'"}

    # What the room shows before sending, to confirm afterwards that the message was posted
    list_hwnd = find_child_window_recursive(hwnd, config.KAKAO_LIST_CONTROL_CLASS)
    needle = _send_needle(text)
    shown = _read_background(list_hwnd) if list_hwnd else ""
    shown_before = shown.count(needle) if shown else None

    # Bring window to foreground and focus the edit control
    err = activate_window(hwnd, room_name)
    if err:
        return {"success": False, "error": err}

    # Click on the edit control to ensure focus
    try:
        rect = win32gui.GetWindowRect(edit_hwnd)
        cx = (rect[0] + rect[2]) // 2
        cy = (rect[1] + rect[3]) // 2
        _user32.SetCursorPos(cx, cy)
        _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        time.sleep(config.EDIT_CLICK_WAIT_SEC)
    except Exception:
        pass

    before = _edit_text(edit_hwnd)

    # Paste text via clipboard (handles Korean correctly, unlike WM_SETTEXT on some versions)
    win32clipboard.OpenClipboard()
    win32clipboard.EmptyClipboard()
    win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
    win32clipboard.CloseClipboard()
    time.sleep(config.CLIPBOARD_PASTE_WAIT_SEC)
    if _user32.GetForegroundWindow() != hwnd:
        return {"success": False, "error": FOREGROUND_ERROR.format(name=room_name)}
    _send_ctrl_key_combo(0x56)  # Ctrl+V
    time.sleep(config.AFTER_PASTE_WAIT_SEC)

    # The paste must have landed in this room's input box before we press Enter
    pasted = _edit_text(edit_hwnd)
    if pasted == before:
        return {"success": False, "error": f"Paste did not reach the input box of '{room_name}'"}

    # Press Enter using keybd_event (not WM_KEYDOWN — WM_KEYDOWN inserts newline in RICHEDIT)
    _user32.keybd_event(config.VK_RETURN, 0, 0, 0)
    _user32.keybd_event(config.VK_RETURN, 0, config.KEYEVENTF_KEYUP, 0)

    # Sending empties the box back to its placeholder. Any other text (the pasted
    # text, or it plus a newline) means Enter didn't send; don't leave it there for
    # a later Enter to post.
    for _ in range(10):
        time.sleep(0.1)
        if _edit_text(edit_hwnd) in ("", config.EDIT_PLACEHOLDER):
            break
    else:
        cleared = _clear_input(hwnd, edit_hwnd)
        return {"success": False, "error_code": "send_failed",
                "error": f"The message was not sent: it stayed in the input box of '{room_name}' "
                         + ("and was removed from it" if cleared else "and could NOT be removed from it")}

    # The box emptied; the message must also show up in the room
    if shown_before is None or not _wait_shown(list_hwnd, needle, shown_before):
        unverified = shown_before is None or _read_background(list_hwnd) == ""
        if unverified:
            return {"success": True, "verified": False,
                    "message": f"Message sent to '{room_name}'",
                    "warning": "The input box emptied, but the room could not be read to confirm the message was posted"}
        _log(f"send: input box of {room_name!r} emptied but the message is not in the room")
        return {"success": False, "error_code": "not_posted",
                "error": f"The input box of '{room_name}' emptied, but the message did not appear in the room"}
    return {"success": True, "verified": True, "message": f"Message sent to '{room_name}'"}


def _send_needle(text: str) -> str:
    """The part of a message to look for in a copy of the room: its first non-empty
    line (a long message is shown, and copied, shortened)."""
    line = next((s.strip() for s in text.splitlines() if s.strip()), text.strip())
    return line[:100]


def _wait_shown(list_hwnd: int, needle: str, before: int) -> bool:
    """Whether ``needle`` shows up in the room more often than ``before`` times."""
    deadline = time.monotonic() + config.SEND_VERIFY_TIMEOUT_SEC
    while True:
        if _read_background(list_hwnd).count(needle) > before:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _clear_input(hwnd: int, edit_hwnd: int) -> bool:
    """Empty a room's input box; True when it is empty afterwards."""
    if _user32.GetForegroundWindow() == hwnd:
        _send_ctrl_key_combo(config.VK_A)
        time.sleep(0.05)
        _press_key(0x2E)  # VK_DELETE
        time.sleep(0.3)
    if _edit_text(edit_hwnd) not in ("", config.EDIT_PLACEHOLDER):
        _user32.SendMessageW(edit_hwnd, 0x000C, 0, "")  # WM_SETTEXT
        time.sleep(0.2)
    return _edit_text(edit_hwnd) in ("", config.EDIT_PLACEHOLDER)


# ---------------------------------------------------------------------------
# Bulk message sending
# ---------------------------------------------------------------------------

def send_bulk_messages(room_names: List[str], message: str, interval_sec: float = 0.5) -> Dict:
    """Send the same message to multiple chat rooms sequentially.

    Opens each room (if not already open) and sends the message.
    Maintains a safe interval between rooms to avoid issues.

    Args:
        room_names: List of chat room names to send to.
        message: The text message to send.
        interval_sec: Seconds to wait between rooms (default 0.5, min 0.3).

    Returns:
        Dict with overall result and per-room details.
    """
    if not room_names:
        return {"success": False, "error": "No room names provided"}
    if not message.strip():
        return {"success": False, "error": "Message cannot be empty"}

    interval_sec = max(0.3, interval_sec)
    results = []

    for i, room_name in enumerate(room_names):
        # Check if window is already open
        hwnd = find_chat_window(room_name)
        actual_room_name = room_name

        if hwnd is None:
            # Need to search and open
            open_result = search_and_open_room(room_name)
            if not open_result["success"]:
                results.append({
                    "room": room_name,
                    "success": False,
                    "detail": open_result["error"],
                })
                continue
            hwnd = open_result.get("hwnd")  # opened under exactly room_name

        # Send message
        send_result = send_message_to_room(actual_room_name, message)
        results.append({
            "room": actual_room_name,
            "success": send_result["success"],
            "detail": send_result.get("message") or send_result.get("error"),
        })

        # Wait between rooms (skip after last)
        if i < len(room_names) - 1:
            time.sleep(interval_sec)

    sent_count = sum(1 for r in results if r["success"])
    return {
        "success": sent_count > 0,
        "message": f"Sent to {sent_count}/{len(room_names)} room(s)",
        "results": results,
    }


# ---------------------------------------------------------------------------
# Image sending
# ---------------------------------------------------------------------------

def _copy_image_to_clipboard(file_path: str):
    """Copy an image file to clipboard as bitmap data (CF_DIB).

    Converts the image to BMP via PowerShell/.NET, then sets CF_DIB
    directly from Python so that:
      1. The format matches what screenshot capture tools produce.
      2. The Python process owns the clipboard and stays alive,
         so no OleFlushClipboard() is needed.
      3. Windows auto-synthesizes CF_BITMAP and CF_DIBV5 from CF_DIB.
    """
    abs_path = os.path.abspath(file_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"File not found: {abs_path}")

    # Convert image to BMP byte stream using PowerShell/.NET
    ps_path = abs_path.replace("'", "''")
    ps_script = (
        "Add-Type -AssemblyName System.Drawing;"
        f"$img = [System.Drawing.Image]::FromFile('{ps_path}');"
        "$ms = New-Object System.IO.MemoryStream;"
        "$img.Save($ms, [System.Drawing.Imaging.ImageFormat]::Bmp);"
        "$img.Dispose();"
        "$bytes = $ms.ToArray();"
        "$ms.Dispose();"
        "[Console]::OpenStandardOutput().Write($bytes, 0, $bytes.Length)"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True, timeout=15,
    )
    if result.returncode != 0:
        raise OSError(
            f"Failed to convert image to BMP: {result.stderr.decode().strip()}"
        )

    bmp_data = result.stdout
    if len(bmp_data) < 54:  # 14 (file header) + 40 (info header) minimum
        raise OSError("Image conversion produced invalid BMP data")

    # CF_DIB = BMP data minus the 14-byte BITMAPFILEHEADER
    dib_data = bmp_data[14:]

    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_DIB, dib_data)
    finally:
        win32clipboard.CloseClipboard()


def send_image_to_room(room_name: str, image_path: str) -> Dict:
    """Send an image file to a KakaoTalk chat room.

    Copies the image to clipboard as bitmap data (CF_DIB), pastes via
    Ctrl+V into the chat window, and confirms the send dialog.
    NOTE: This briefly brings the chat window to the foreground.
    """
    abs_path = os.path.abspath(image_path)
    if not os.path.isfile(abs_path):
        return {"success": False, "error": f"Image file not found: {abs_path}"}

    ext = os.path.splitext(abs_path)[1].lower()
    if ext not in config.SUPPORTED_IMAGE_EXTENSIONS:
        return {
            "success": False,
            "error": f"Unsupported image format '{ext}'. Supported: {', '.join(sorted(config.SUPPORTED_IMAGE_EXTENSIONS))}",
        }

    hwnd = find_chat_window(room_name)
    if hwnd is None:
        return {"success": False, "error": f"Chat window '{room_name}' not found"}

    edit_hwnd = find_child_window_recursive(hwnd, config.KAKAO_EDIT_CLASS)
    if edit_hwnd is None:
        return {"success": False, "error": f"Edit control not found in '{room_name}'"}

    # Copy image to clipboard as bitmap (CF_DIB) BEFORE bringing window
    # to front — clipboard operations don't need foreground focus.
    try:
        _copy_image_to_clipboard(abs_path)
    except Exception as e:
        return {"success": False, "error": f"Failed to copy image to clipboard: {e}"}

    # Bring KakaoTalk to front
    err = activate_window(hwnd, room_name)
    if err:
        return {"success": False, "error": err}
    time.sleep(config.IMAGE_FOCUS_WAIT_SEC)

    # Set keyboard focus to the RICHEDIT edit control using SetFocus.
    # We use AttachThreadInput so that SetFocus works cross-process.
    # Mouse click is avoided because it can accidentally hit images
    # displayed in the chat list area above the edit control.
    kernel32 = ctypes.windll.kernel32
    my_tid = kernel32.GetCurrentThreadId()
    target_tid = _user32.GetWindowThreadProcessId(hwnd, None)
    _user32.AttachThreadInput(my_tid, target_tid, True)
    _user32.SetFocus(edit_hwnd)
    _user32.AttachThreadInput(my_tid, target_tid, False)
    time.sleep(config.IMAGE_SET_FOCUS_WAIT_SEC)

    # Paste (Ctrl+V) — triggers KakaoTalk's image send confirmation dialog
    _send_ctrl_key_combo(0x56)  # Ctrl+V

    # Wait for the confirmation dialog to appear (it's a separate window).
    # Poll until foreground changes from the chat window or timeout.
    dialog_hwnd = None
    for _ in range(40):  # up to ~6 seconds
        time.sleep(config.IMAGE_DIALOG_POLL_INTERVAL_SEC)
        fg = _user32.GetForegroundWindow()
        if fg != hwnd and fg != 0:
            dialog_hwnd = fg
            break

    if dialog_hwnd is None:
        _log("Image send dialog did not appear")
        return {"success": False, "error": "Image send confirmation dialog did not appear"}

    # The dialog is already the foreground window.  Give it time to fully
    # render, then press Enter to confirm.
    time.sleep(config.IMAGE_CONFIRM_WAIT_SEC)
    _user32.keybd_event(config.VK_RETURN, 0, 0, 0)
    time.sleep(0.05)
    _user32.keybd_event(config.VK_RETURN, 0, config.KEYEVENTF_KEYUP, 0)
    time.sleep(config.IMAGE_AFTER_CONFIRM_WAIT_SEC)

    return {"success": True, "message": f"Image sent to '{room_name}': {os.path.basename(abs_path)}"}


def send_images_to_room(room_name: str, image_paths: List[str]) -> Dict:
    """Send multiple image files to a KakaoTalk chat room, one at a time."""
    if not image_paths:
        return {"success": False, "error": "No image paths provided"}

    results = []
    for i, path in enumerate(image_paths):
        result = send_image_to_room(room_name, path)
        results.append({
            "path": path,
            "success": result["success"],
            "detail": result.get("message") or result.get("error"),
        })
        if i < len(image_paths) - 1 and result["success"]:
            time.sleep(config.IMAGE_BETWEEN_SEND_WAIT_SEC)

    sent_count = sum(1 for r in results if r["success"])
    return {
        "success": sent_count > 0,
        "message": f"Sent {sent_count}/{len(image_paths)} image(s) to '{room_name}'",
        "results": results,
    }


# ---------------------------------------------------------------------------
# Message reading
# ---------------------------------------------------------------------------

def _copy_selection() -> str:
    """Ctrl+C into an emptied clipboard (so stale content is never returned) and read it."""
    _empty_clipboard()
    _send_ctrl_key_combo(config.VK_C)
    time.sleep(config.KEY_COMBO_WAIT_SEC)
    for _ in range(5):
        text = _read_clipboard_text()
        if text:
            return text
        time.sleep(0.2)
    return ""


# Clipboard formats holding GDI handles (or drawn by their owner): not copyable as data
_CLIPBOARD_HANDLE_FORMATS = {2, 3, 9, 14, 0x80, 0x82, 0x83, 0x8E}


def _open_clipboard(retries: int = 50, interval_sec: float = 0.02):
    """OpenClipboard, retrying while another process (KakaoTalk after a copy) holds it."""
    for _ in range(retries - 1):
        try:
            win32clipboard.OpenClipboard()
            return
        except Exception:
            time.sleep(interval_sec)
    win32clipboard.OpenClipboard()


def _save_clipboard() -> List[tuple]:
    """Every copyable format on the clipboard, to put back after a read."""
    saved: List[tuple] = []
    try:
        _open_clipboard()
    except Exception:
        return saved
    try:
        fmt = 0
        while True:
            fmt = win32clipboard.EnumClipboardFormats(fmt)
            if not fmt:
                break
            if fmt in _CLIPBOARD_HANDLE_FORMATS:
                continue
            try:
                saved.append((fmt, win32clipboard.GetClipboardData(fmt)))
            except Exception:
                pass
    finally:
        win32clipboard.CloseClipboard()
    return saved


def _restore_clipboard(saved: List[tuple]):
    try:
        _open_clipboard()
    except Exception as e:
        _log(f"Could not restore the clipboard: {e}")
        return
    try:
        win32clipboard.EmptyClipboard()
        for fmt, data in saved:
            try:
                win32clipboard.SetClipboardData(fmt, data)
            except Exception:
                pass
    finally:
        win32clipboard.CloseClipboard()


def _post_key(hwnd: int, vk: int):
    lparam = ctypes.c_ssize_t
    _user32.PostMessageW(hwnd, 0x0100, vk, lparam(1))  # WM_KEYDOWN
    _user32.PostMessageW(hwnd, 0x0101, vk, lparam(0xC0000001))  # WM_KEYUP (repeat 1, released)


def _background_copy(list_hwnd: int, timeout_sec: float) -> str:
    """Ctrl+A, Ctrl+C posted straight to the message list, without focus or foreground.

    The posted keys reach only that window. Ctrl is "held" by attaching to KakaoTalk's
    input thread and setting its keyboard state, restored right after the copy.

    Runs on a new thread every time. Tool calls all run on the server's one event-loop
    thread and the history recorder on one long-lived thread; after a send or another
    call that brought a room to the front, a thread that had attached before kept
    getting nothing back (KakaoTalk ignored the posted keys) until the server restarted,
    while a thread attaching for the first time copied at once.
    """
    outcome: Dict[str, object] = {}

    def run():
        try:
            outcome["text"] = _background_copy_on_this_thread(list_hwnd, timeout_sec)
        except BaseException as e:
            outcome["error"] = e

    worker = threading.Thread(target=run, name="background-copy", daemon=True)
    worker.start()
    worker.join(timeout_sec + 5)
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("text", "")


def _background_copy_on_this_thread(list_hwnd: int, timeout_sec: float) -> str:
    seq = _user32.GetClipboardSequenceNumber()
    tid = win32process.GetWindowThreadProcessId(list_hwnd)[0]
    me = win32api.GetCurrentThreadId()
    if not _user32.AttachThreadInput(me, tid, True):
        _log(f"Background copy: AttachThreadInput failed (error {ctypes.GetLastError()})")
        return ""
    try:
        original = (ctypes.c_ubyte * 256)()
        _user32.GetKeyboardState(original)
        state = (ctypes.c_ubyte * 256)(*original)
        state[config.VK_CONTROL] = state[0xA2] = 0x80  # VK_CONTROL, VK_LCONTROL
        _user32.SetKeyboardState(state)
        try:
            _post_key(list_hwnd, config.VK_A)
            _post_key(list_hwnd, config.VK_C)
            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                if _user32.GetClipboardSequenceNumber() != seq:
                    text = _read_clipboard_text()
                    if text:
                        return text
                time.sleep(0.02)
            _log(f"Background copy: clipboard {'changed but empty' if _user32.GetClipboardSequenceNumber() != seq else 'unchanged'} "
                 f"after {timeout_sec}s (owner {_user32.GetClipboardOwner():#x}, open by {_user32.GetOpenClipboardWindow():#x})")
        finally:
            _user32.SetKeyboardState(original)
    finally:
        _user32.AttachThreadInput(me, tid, False)
    return ""


def _read_background(list_hwnd: int) -> str:
    """Copy the room's loaded messages without bringing it to the front; "" if nothing came.

    Copies again until two copies agree (a long selection may finish late). The
    clipboard is put back as it was, every format included.
    """
    saved = _save_clipboard()
    try:
        previous = None
        for _ in range(config.BACKGROUND_READ_ATTEMPTS):
            text = _background_copy(list_hwnd, config.BACKGROUND_COPY_TIMEOUT_SEC)
            if not text or text == previous:
                return text or previous or ""
            previous = text
        return previous or ""
    finally:
        _restore_clipboard(saved)


def read_chat_messages(room_name: str) -> Dict:
    """Read messages from a KakaoTalk chat room via Ctrl+A → Ctrl+C.

    Tries a background copy first (the room stays where it is, minimized too).
    Falls back to the foreground copy, which briefly brings the chat window to front.

    Returns:
        Dict with success (bool), raw_text (str), and error if failed.
    """
    hwnd = find_chat_window(room_name)
    if hwnd is None:
        return {"success": False, "error": f"Chat window '{room_name}' not found", "raw_text": ""}

    list_hwnd = find_child_window_recursive(hwnd, config.KAKAO_LIST_CONTROL_CLASS)
    if list_hwnd is None:
        return {
            "success": False,
            "error": f"List control not found in '{room_name}'",
            "raw_text": "",
        }

    # A leftover link confirmation is modal: the room can't take the foreground
    # until it is closed
    warnings: List[str] = close_link_dialogs(hwnd)

    if config.BACKGROUND_READ:
        guard = LinkGuard(context=f"reading '{room_name}' in the background", strict=True)
        raw_text = _read_background(list_hwnd)
        warnings += guard.check()
        if raw_text:
            result = {"success": True, "raw_text": raw_text, "background": True}
            if warnings:
                result["link_warnings"] = warnings
            return result

    # Bring the chat window to foreground — required for keybd_event
    err = activate_window(hwnd, room_name)
    if err:
        return {"success": False, "error": err, "raw_text": "", **({"link_warnings": warnings} if warnings else {})}

    for _ in range(2):  # once more if a link window had to be closed
        guard = LinkGuard(context=f"reading '{room_name}'", strict=True)
        # Focus the list without clicking it: a click could land on a link
        if not focus_child(hwnd, list_hwnd):
            return {"success": False, "raw_text": "",
                    "error": f"Could not focus the message list of '{room_name}'. "
                             + FOREGROUND_ERROR.format(name=room_name)}

        # Selecting a long loaded history takes a while; a Ctrl+C sent before the
        # selection is done copies nothing, so select again with a longer wait
        # Ctrl+C before Ctrl+A has finished selecting copies part of the chat (just
        # the date line or the first bubble), and the selection then stays partial.
        # So select again with a longer wait each time, until two copies agree.
        raw_text, previous = "", None
        for select_wait in config.READ_SELECT_WAITS_SEC:
            _send_ctrl_key_combo(config.VK_A)
            time.sleep(select_wait)
            raw_text = _copy_selection()
            if raw_text and raw_text == previous:
                break
            previous = raw_text
            if _user32.GetForegroundWindow() != hwnd:
                break
        if _user32.GetForegroundWindow() != hwnd:
            raw_text = ""  # the keys may have gone to another window: don't trust the copy
        events = guard.check()
        warnings += events
        if not events:
            break
        if activate_window(hwnd, room_name):
            break

    # The list had the focus and the room stayed in front, yet nothing was
    # copied after the longest wait: the room has no messages (e.g. an empty 나와의 채팅)
    empty = not raw_text and _user32.GetForegroundWindow() == hwnd
    result = {"success": bool(raw_text) or empty, "raw_text": raw_text}
    if empty:
        result["empty"] = True
    if warnings:
        result["link_warnings"] = warnings
    if not raw_text and not empty:
        result["error"] = f"Nothing was copied from '{room_name}'. " + FOREGROUND_ERROR.format(name=room_name)
    return result


# ---------------------------------------------------------------------------
# Room search/open
# ---------------------------------------------------------------------------

def _find_chat_list_view(main_hwnd: int) -> Optional[int]:
    """Find the ChatRoomListView window inside the main window."""
    chat_list_view = None

    def _find_view(hwnd, _):
        nonlocal chat_list_view
        cls = win32gui.GetClassName(hwnd)
        text = win32gui.GetWindowText(hwnd)
        if cls == "EVA_Window" and "ChatRoomListView" in text:
            chat_list_view = hwnd
            return False
        return True

    try:
        win32gui.EnumChildWindows(main_hwnd, _find_view, None)
    except Exception:
        pass
    return chat_list_view


def _find_search_strip(chat_list_view: int) -> Optional[int]:
    """Find the search strip (EVA_Window_Dblclk, ~390x40) inside ChatRoomListView.

    This strip contains the magnifying glass icon. Clicking it activates the search
    Edit control (which starts out hidden/invisible).
    """
    result = None

    def _cb(hwnd, _):
        nonlocal result
        if win32gui.GetParent(hwnd) != chat_list_view:
            return True
        cls = win32gui.GetClassName(hwnd)
        if cls == "EVA_Window_Dblclk":
            try:
                r = win32gui.GetWindowRect(hwnd)
                w, h = r[2] - r[0], r[3] - r[1]
                if w > 200 and 25 < h < 60:
                    result = hwnd
                    return False
            except Exception:
                pass
        return True

    try:
        win32gui.EnumChildWindows(chat_list_view, _cb, None)
    except Exception:
        pass
    return result


def _activate_search_and_get_edit(main_hwnd: int) -> Optional[int]:
    """Activate the chat search bar using Ctrl+F and return the Edit hwnd.

    KakaoTalk PC uses Ctrl+F to open the search bar in the chat list view.
    After Ctrl+F, the Edit control becomes visible and focused.
    """
    chat_list_view = _find_chat_list_view(main_hwnd)
    _log(f"ChatRoomListView hwnd: {chat_list_view}")
    if chat_list_view is None:
        return None
    if not win32gui.IsWindowVisible(chat_list_view):
        # Another tab is showing (KakaoTalk starts on 친구): Ctrl+F would search that tab
        from . import screen
        left, top, _, _ = win32gui.GetWindowRect(main_hwnd)
        x, y = (screen.px(main_hwnd, v) for v in config.MAIN_CHAT_TAB_POS)
        _user32.SetCursorPos(int(left + x), int(top + y))
        _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        time.sleep(config.CHAT_TAB_WAIT_SEC)
        _log(f"Clicked the chat tab; ChatRoomListView visible: {win32gui.IsWindowVisible(chat_list_view)}")

    # Press Ctrl+F to activate search
    _send_ctrl_key_combo(0x46)  # 0x46 = 'F'
    time.sleep(config.SEARCH_ACTIVATE_WAIT_SEC)

    # Find the Edit control — should now be visible and focused
    edit_hwnd = find_child_window_recursive(chat_list_view, "Edit")
    if edit_hwnd:
        vis = win32gui.IsWindowVisible(edit_hwnd)
        _log(f"Edit hwnd after Ctrl+F: {edit_hwnd}, visible: {vis}")
    else:
        _log("Edit not found after Ctrl+F")
    return edit_hwnd


def search_and_open_room(room_name: str) -> Dict:
    """Search for a chat room in KakaoTalk main window and open it.

    Uses clipboard paste into the search Edit box (for Korean IME support),
    then double-clicks the first search result in SearchListCtrl.

    Returns:
        Dict with success (bool) and message or error.
    """
    main_hwnd = win32gui.FindWindow(
        config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE
    )
    if main_hwnd == 0:
        return {"success": False, "error": "KakaoTalk main window not found"}

    # Ensure KakaoTalk is in the foreground before sending keyboard events
    err = activate_window(main_hwnd, config.KAKAO_MAIN_WINDOW_TITLE)
    if err:
        return {"success": False, "error": err}

    # Ctrl+F activates the search bar (Edit becomes visible and focused)
    edit_hwnd = _activate_search_and_get_edit(main_hwnd)
    if edit_hwnd is None:
        return {"success": False, "error": "Search box not found in KakaoTalk main window"}

    # Clear any existing text in the Edit using EM_SETSEL + WM_CLEAR
    EM_SETSEL = 0x00B1
    WM_CLEAR = 0x0303
    win32api.SendMessage(edit_hwnd, EM_SETSEL, 0, -1)  # Select all
    win32api.SendMessage(edit_hwnd, WM_CLEAR, 0, 0)     # Delete selected
    time.sleep(config.EDIT_CLICK_WAIT_SEC)

    try:
        # Type search text character by character using WM_CHAR
        # This goes directly to the Edit control — no focus or clipboard needed
        for ch in room_name:
            win32api.SendMessage(edit_hwnd, config.WM_CHAR, ord(ch), 0)
            time.sleep(config.SEARCH_CHAR_INTERVAL_SEC)
        _log(f"Typed '{room_name}' into Edit via WM_CHAR")
        time.sleep(config.SEARCH_RESULTS_WAIT_SEC)  # Wait for search results to populate

        # Press Enter to open the first search result (already selected by default).
        # Posted to the search box itself: keyboard focus isn't always in it after Ctrl+F
        # (since the 2026-12-05 restart it stayed on an EVA_ChildWindow, where Enter does nothing).
        _log("Pressing Enter to open first search result")
        before = {w["hwnd"] for w in list_chat_windows()}
        _post_key(edit_hwnd, config.VK_RETURN)

        # Do NOT press Escape here — it would close the newly opened chat window

        # Only the requested room counts: another window (already open, or a different
        # search result) must never be taken for it
        deadline = time.monotonic() + config.SEARCH_OPEN_TIMEOUT_SEC
        while True:
            time.sleep(config.SEARCH_OPEN_WAIT_SEC)
            all_windows = list_chat_windows()
            for w in all_windows:
                if w["title"] == room_name:
                    return {"success": True, "message": f"Opened chat room '{room_name}'", "hwnd": w["hwnd"]}
            if time.monotonic() >= deadline:
                break
        _log(f"Open windows after search: {[w['title'] for w in all_windows]}")
        new = [w["title"] for w in all_windows if w["hwnd"] not in before]
        return {
            "success": False,
            "error": f"Chat room '{room_name}' did not open after search"
                     + (f" (opened instead: {new}; the exact room title may differ)" if new else ""),
        }
    finally:
        _clear_own_search(edit_hwnd, room_name)


def _edit_text(edit_hwnd: int) -> str:
    """An Edit control's text, read from another process (WM_GETTEXT)."""
    buf = ctypes.create_unicode_buffer(1024)
    _user32.SendMessageW(edit_hwnd, 0x000D, len(buf), buf)
    return buf.value


def _clear_own_search(edit_hwnd: int, typed: str):
    """Erase the search text this module typed, so the chat list goes back to the rooms
    (a search left in the box hides them from anything reading the list).

    Only text equal to ``typed`` is erased: one a person typed there is left alone.
    Backspaces go through WM_CHAR like the typing did, so the list reacts to each change.
    """
    try:
        if not typed or _edit_text(edit_hwnd) != typed:
            return
        win32api.SendMessage(edit_hwnd, 0x00B1, len(typed), len(typed))  # EM_SETSEL: caret at the end
        for _ in typed:
            win32api.SendMessage(edit_hwnd, config.WM_CHAR, 0x08, 0)
            time.sleep(config.SEARCH_CHAR_INTERVAL_SEC)
    except Exception as e:  # never turn a finished open into a failure
        _log(f"Could not clear the search box: {e}")


def _find_visible_search_list(main_hwnd: int) -> Optional[int]:
    """Find the visible SearchListCtrl in the main window."""
    result = None

    def _cb(hwnd, _):
        nonlocal result
        cls = win32gui.GetClassName(hwnd)
        text = win32gui.GetWindowText(hwnd)
        if cls == "EVA_VH_ListControl_Dblclk" and "SearchListCtrl" in text:
            r = win32gui.GetWindowRect(hwnd)
            w = r[2] - r[0]
            h = r[3] - r[1]
            if w > 100 and h > 100:
                result = hwnd
                return False
        return True

    try:
        win32gui.EnumChildWindows(main_hwnd, _cb, None)
    except Exception:
        pass
    return result


# ---------------------------------------------------------------------------
# Image download (cache-based)
# ---------------------------------------------------------------------------

def get_kakao_user_hash_dir() -> Optional[str]:
    """Find the first user hash directory under KakaoTalk users dir.

    KakaoTalk stores per-user data in a directory named with a SHA1 hash.
    Returns the full path or None.
    """
    users_dir = config.KAKAO_USERS_DIR
    if not os.path.isdir(users_dir):
        return None
    for entry in os.listdir(users_dir):
        full = os.path.join(users_dir, entry)
        if os.path.isdir(full) and len(entry) == 40:
            return full
    return None


def download_recent_images(
    room_name: str,
    output_dir: str,
    max_images: int = 10,
) -> Dict:
    """Download recent images from KakaoTalk cache.

    Collects image files from cache subdirectories sorted by modification time
    (newest first) and copies them to the output directory.

    Args:
        room_name: Chat room name (used for logging; cache is not per-room).
        output_dir: Directory to save images to.
        max_images: Max number of images to copy.

    Returns:
        Dict with message, images list, or error.
    """
    user_dir = get_kakao_user_hash_dir()
    if user_dir is None:
        return {"error": "KakaoTalk user data directory not found"}

    # Collect all image files from cache directories
    image_files: List[Dict] = []
    for subdir in config.IMAGE_CACHE_SUBDIRS:
        cache_path = os.path.join(user_dir, subdir)
        if not os.path.isdir(cache_path):
            continue
        for fname in os.listdir(cache_path):
            full_path = os.path.join(cache_path, fname)
            if not os.path.isfile(full_path):
                continue
            try:
                stat = os.stat(full_path)
                # Skip tiny files (< 1KB, likely not real images)
                if stat.st_size < 1024:
                    continue
                image_files.append({
                    "path": full_path,
                    "name": fname,
                    "mtime": stat.st_mtime,
                    "size": stat.st_size,
                })
            except OSError:
                continue

    if not image_files:
        return {
            "message": f"No cached images found for room '{room_name}'",
            "images": [],
        }

    # Sort by modification time (newest first)
    image_files.sort(key=lambda x: x["mtime"], reverse=True)
    image_files = image_files[:max_images]

    # Copy to output directory
    os.makedirs(output_dir, exist_ok=True)
    copied: List[Dict] = []
    for img in image_files:
        dest_name = img["name"]
        if not os.path.splitext(dest_name)[1]:
            dest_name += ".jpg"
        dest = os.path.join(output_dir, dest_name)
        try:
            shutil.copy2(img["path"], dest)
            copied.append({
                "source": img["path"],
                "destination": dest,
                "size": img["size"],
            })
        except OSError:
            continue

    return {
        "message": f"Downloaded {len(copied)} image(s) to {output_dir}",
        "images": copied,
    }


# ---------------------------------------------------------------------------
# Mention message sending
# ---------------------------------------------------------------------------

class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


def _type_unicode(text: str):
    """Type ``text`` as Unicode characters (SendInput KEYEVENTF_UNICODE) into the focused window.

    Unlike virtual keys these don't depend on the IME's 한/영 state, so Hangul, Latin,
    digits and emoji (sent as surrogate pairs) come out as written. KakaoTalk treats
    them as typing, so '@' opens the mention list and the name filters it.
    """
    KEYEVENTF_UNICODE = 0x0004
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        unit = int.from_bytes(data[i:i + 2], "little")
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | config.KEYEVENTF_KEYUP):
            inp = _INPUT(type=1)  # INPUT_KEYBOARD
            inp.ki = _KEYBDINPUT(0, unit, flags, 0, 0)
            _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
        time.sleep(config.MENTION_CHAR_INTERVAL_SEC)


def _wipe_input():
    """Empty the focused input with Ctrl+A, Delete. Typed keys, not WM_CLEAR: KakaoTalk
    then also closes the mention list, which WM_CLEAR leaves open and stale (later
    typing goes to it, and Enter picks from it)."""
    _send_ctrl_key_combo(config.VK_A)
    time.sleep(0.05)
    _press_key(0x2E)  # VK_DELETE
    time.sleep(0.3)


def _mention_popup(room: int) -> Optional[int]:
    """The room's visible mention list: an untitled EVA_Window_Dblclk owned by the room,
    252 px wide at 100% scale."""
    found = []

    def _cb(hwnd, _):
        if (win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == config.KAKAO_CHAT_WINDOW_CLASS
                and not win32gui.GetWindowText(hwnd) and win32gui.GetWindow(hwnd, win32con.GW_OWNER) == room):
            l, _t, r, _b = win32gui.GetWindowRect(hwnd)
            scale = (_user32.GetDpiForWindow(hwnd) or 96) / 96
            if abs((r - l) / scale - config.MENTION_POPUP_WIDTH) <= config.MENTION_POPUP_SIZE_TOLERANCE:
                found.append(hwnd)
        return True
    win32gui.EnumWindows(_cb, None)
    return found[0] if found else None


def _mention_candidates(room: int) -> int:
    """Rows in the room's mention list once it settles (0 when no name matches: the
    list isn't shown). Rows are 52 px high, plus 5 px of border."""
    count, prev, stable_since = 0, None, time.time()
    end = time.time() + config.MENTION_LIST_WAIT_SEC
    while time.time() < end:
        popup = _mention_popup(room)
        if popup is None:
            count = 0
        else:
            _l, t, _r, b = win32gui.GetWindowRect(popup)
            scale = (_user32.GetDpiForWindow(popup) or 96) / 96
            count = max(1, round(((b - t) / scale - config.MENTION_POPUP_BORDER) / config.MENTION_ROW_HEIGHT))
        if count != prev:
            prev, stable_since = count, time.time()
        elif time.time() - stable_since >= config.MENTION_LIST_SETTLE_SEC:
            break
        time.sleep(0.05)
    return count


def send_mention_message(room_name: str, mention_name: str, message: str) -> Dict:
    """Send a message with @mention to a KakaoTalk chat room.

    Types '@' and the name as Unicode characters, which opens KakaoTalk's mention list
    filtered to matching members. Only when exactly one member is listed is it picked
    (Enter); none or several, or a pick that didn't turn into a mention, empty the
    input and return an error (error_code mention_not_found / ambiguous_mention /
    mention_not_selected). The message is then pasted and sent.

    NOTE: This briefly brings the chat window to the foreground.

    Args:
        room_name: Exact title of the chat room window.
        mention_name: Display name of the person to mention.
        message: Text message to send after the mention.

    Returns:
        Dict with success (bool) and message, or error and error_code.
    """
    hwnd = find_chat_window(room_name)
    if hwnd is None:
        return {"success": False, "error": f"Chat window '{room_name}' not found"}

    edit_hwnd = find_child_window_recursive(hwnd, config.KAKAO_EDIT_CLASS)
    if edit_hwnd is None:
        return {"success": False, "error": f"Edit control not found in '{room_name}'"}

    err = activate_window(hwnd, room_name)
    if err:
        return {"success": False, "error": err}
    time.sleep(config.MENTION_FOCUS_WAIT_SEC)
    rect = win32gui.GetWindowRect(edit_hwnd)
    _user32.SetCursorPos((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
    _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    time.sleep(config.MENTION_CLICK_WAIT_SEC)

    def lost_focus() -> bool:
        return _user32.GetForegroundWindow() != hwnd

    def fail(error: str, code: str, **extra) -> Dict:
        if not lost_focus():
            _wipe_input()
        return {"success": False, "error": error, "error_code": code, **extra}

    if lost_focus():
        return {"success": False, "error": FOREGROUND_ERROR.format(name=room_name)}
    _wipe_input()
    typed = "@" + mention_name
    _type_unicode(typed)
    if lost_focus():
        return fail(FOREGROUND_ERROR.format(name=room_name), "foreground_failed")
    if _edit_text(edit_hwnd) != typed:
        return fail(f"Typing the name did not reach the input box of '{room_name}'", "typing_failed")

    candidates = _mention_candidates(hwnd)
    if candidates == 0:
        return fail(f"No member named '{mention_name}' in the mention list of '{room_name}'",
                    "mention_not_found", candidates=0)
    if candidates > 1:
        return fail(f"{candidates} members match '{mention_name}' in '{room_name}'; nothing was sent",
                    "ambiguous_mention", candidates=candidates)

    _press_key(config.VK_RETURN)
    time.sleep(config.MENTION_SELECT_WAIT_SEC)
    # A picked member becomes a mention object: the typed "@name" is gone from the text
    if lost_focus() or _mention_popup(hwnd) is not None or typed in _edit_text(edit_hwnd):
        return fail(f"The mention of '{mention_name}' was not picked", "mention_not_selected")

    before = _edit_text(edit_hwnd)
    win32clipboard.OpenClipboard()
    win32clipboard.EmptyClipboard()
    win32clipboard.SetClipboardText(' ' + message, win32clipboard.CF_UNICODETEXT)
    win32clipboard.CloseClipboard()
    time.sleep(config.CLIPBOARD_PASTE_WAIT_SEC)
    _send_ctrl_key_combo(0x56)  # Ctrl+V
    time.sleep(config.MENTION_PASTE_WAIT_SEC)
    pasted = _edit_text(edit_hwnd)
    if pasted == before or lost_focus():
        return fail(f"Paste did not reach the input box of '{room_name}'", "paste_failed")

    _press_key(config.VK_RETURN)
    for _ in range(10):
        time.sleep(0.1)
        if _edit_text(edit_hwnd) in ("", config.EDIT_PLACEHOLDER):
            return {
                "success": True,
                "message": f"Mention message sent to @{mention_name} in '{room_name}'",
            }
    return fail(f"Message is still in the input box of '{room_name}' (not sent)", "send_failed")


# ---------------------------------------------------------------------------
# Chat room monitoring (background thread)
# ---------------------------------------------------------------------------

class ChatMonitor:
    """Background chat room monitor with keyword detection.

    Polls a single chat room at a configurable interval, detects new messages
    via hash-based diffing, and queues events when keywords are matched.
    """

    def __init__(self):
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._events: deque = deque(maxlen=100)
        self._seen_hashes: set = set()
        self._room_name: str = ""
        self._keywords: List[str] = []
        self._poll_interval: float = 5.0
        self._running: bool = False

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def start(self, room_name: str, keywords: List[str], poll_interval: float = 5.0) -> Dict:
        """Start monitoring a chat room for keywords."""
        if self.is_running:
            return {"success": False, "error": "Monitor already running"}

        self._room_name = room_name
        self._keywords = [kw.lower() for kw in keywords]
        self._poll_interval = max(3.0, poll_interval)
        self._stop_event.clear()
        self._events.clear()
        self._seen_hashes.clear()
        self._running = True

        # Load existing messages so they don't trigger events
        self._load_initial_messages()

        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

        return {
            "success": True,
            "message": f"Monitoring '{room_name}' for keywords: {keywords} (interval: {self._poll_interval}s)",
        }

    def stop(self) -> Dict:
        """Stop the monitoring thread."""
        if not self.is_running:
            return {"success": False, "error": "Monitor not running"}
        self._stop_event.set()
        self._thread.join(timeout=10)
        self._running = False
        return {"success": True, "message": "Monitor stopped"}

    def get_events(self) -> List[Dict]:
        """Return and clear all pending keyword-match events."""
        events = list(self._events)
        self._events.clear()
        return events

    def _msg_hash(self, msg: Dict) -> str:
        """Create a hash to uniquely identify a message."""
        key = f"{msg.get('sender', '')}|{msg.get('time', '')}|{msg.get('text', '')[:80]}"
        return hashlib.md5(key.encode()).hexdigest()

    def _load_initial_messages(self):
        """Read current messages and store their hashes (baseline)."""
        try:
            with UI_LOCK:
                result = read_chat_messages(self._room_name)
            if result["success"]:
                from . import parser
                parsed = parser.parse_chat_text(result["raw_text"])
                for msg in parsed["messages"]:
                    self._seen_hashes.add(self._msg_hash(msg))
                _log(f"Monitor baseline: {len(self._seen_hashes)} existing messages")
        except Exception as e:
            _log(f"Monitor baseline error: {e}")

    def _monitor_loop(self):
        """Background polling loop."""
        _log(f"Monitor started: room='{self._room_name}', keywords={self._keywords}")
        while not self._stop_event.is_set():
            self._stop_event.wait(self._poll_interval)
            if self._stop_event.is_set():
                break
            try:
                self._check_for_new_messages()
            except Exception as e:
                _log(f"Monitor poll error: {e}")
        _log("Monitor stopped")

    def _check_for_new_messages(self):
        """Poll for new messages and check for keyword matches."""
        with UI_LOCK:
            result = read_chat_messages(self._room_name)
        if not result["success"]:
            return

        from . import history, parser
        parsed = parser.parse_chat_text(result["raw_text"])
        all_messages = parsed["messages"]
        try:
            history.store.save(self._room_name, all_messages)
        except Exception as e:
            _log(f"Monitor: history save failed: {e}")

        new_messages = []
        for msg in all_messages:
            h = self._msg_hash(msg)
            if h not in self._seen_hashes:
                self._seen_hashes.add(h)
                new_messages.append(msg)

        if not new_messages:
            return

        _log(f"Monitor: {len(new_messages)} new message(s)")

        for msg in new_messages:
            text_lower = msg.get("text", "").lower()
            for kw in self._keywords:
                if kw in text_lower:
                    context_start = max(0, len(all_messages) - 10)
                    self._events.append({
                        "keyword": kw,
                        "trigger_message": msg,
                        "recent_context": all_messages[context_start:],
                        "room_name": self._room_name,
                    })
                    _log(f"Monitor: keyword '{kw}' matched in message from {msg.get('sender')}")
                    break  # One event per message


# Module-level singleton
_chat_monitor = ChatMonitor()
