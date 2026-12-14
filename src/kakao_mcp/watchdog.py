"""Watch KakaoTalk from the history recorder and recover it after a crash.

Seen on 2026-11-19: KakaoTalk crashed (0xc000041d), its CrashReporter.exe put up
a report window, the dying process stopped responding for 3 minutes, and Windows
then restarted it with every room window closed and the main window on another
tab, so no room could be opened until someone brought it back by hand.

Every recorder tick ``Watchdog.check`` looks for a CrashReporter.exe, a missing
KakaoTalk, a new KakaoTalk process (pid or start time changed) and a hung main
window. On any of these it closes the report, ends a hung KakaoTalk, starts it
when nothing restarts it, shows the main window and reopens the recorded rooms
one at a time, checking each by its window title. Each recovery is kept in
``EVENTS`` (kakao_history_status shows them as ``watchdog_events``).
"""
import ctypes
import ctypes.wintypes
import os
import subprocess
import time
from collections import deque
from typing import Dict, List, Optional, Tuple

import win32con
import win32gui
import win32process

from . import config, controller

EVENTS: deque = deque(maxlen=50)

_kernel32 = ctypes.windll.kernel32
_user32 = ctypes.windll.user32
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200

Proc = Tuple[int, int, str]  # pid, start time (FILETIME ticks), image path


def _processes(exe: str) -> List[Proc]:
    """Running processes named ``exe`` that live in KakaoTalk's folder."""
    found: List[Proc] = []
    folder = os.path.dirname(config.KAKAO_EXE_PATH).lower()
    for pid in win32process.EnumProcesses():
        h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.wintypes.DWORD(len(buf))
            if not _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                continue
            path = buf.value
            if os.path.basename(path).lower() != exe.lower() or os.path.dirname(path).lower() != folder:
                continue
            times = [ctypes.wintypes.FILETIME() for _ in range(4)]
            _kernel32.GetProcessTimes(h, *(ctypes.byref(t) for t in times))
            found.append((pid, (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime, path))
        finally:
            _kernel32.CloseHandle(h)
    return found


def _age_sec(start: int) -> float:
    """Seconds since a process start time (FILETIME ticks)."""
    return time.time() - (start - 116444736000000000) / 1e7


def _terminate(pid: int, wait_sec: float) -> bool:
    h = _kernel32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
    if not h:
        return False
    try:
        _kernel32.TerminateProcess(h, 1)
        return _kernel32.WaitForSingleObject(h, int(wait_sec * 1000)) == 0
    finally:
        _kernel32.CloseHandle(h)


def _process_windows(pid: int) -> List[int]:
    found: List[int] = []

    def _cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid:
            found.append(hwnd)
        return True

    win32gui.EnumWindows(_cb, None)
    return found


def _main_window() -> int:
    return win32gui.FindWindow(config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE)


def _is_hung(hwnd: int) -> bool:
    return bool(hwnd) and bool(_user32.IsHungAppWindow(hwnd))


def _lock_mode(main: int) -> bool:
    """The main window shows KakaoTalk's lock screen (needs the passcode)."""
    found = []

    def _cb(hwnd, _):
        if win32gui.GetWindowText(hwnd).startswith("LockModeView") and win32gui.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    try:
        win32gui.EnumChildWindows(main, _cb, None)
    except Exception:
        pass
    return bool(found)


class Watchdog:
    def __init__(self):
        self._seen: Optional[Tuple[int, int]] = None  # (pid, start) of the KakaoTalk last seen healthy
        self._hung_since: Optional[float] = None
        self._retry_after = 0.0
        self.trouble = False  # the last check saw KakaoTalk crashed, missing, restarted or hung

    def check(self, rooms: List[str]) -> Optional[Dict]:
        """Recover KakaoTalk when something is wrong. Returns the event, or None."""
        reporters = _processes(config.KAKAO_CRASH_REPORTER_EXE)
        kakao = _processes(os.path.basename(config.KAKAO_EXE_PATH))
        hung = _is_hung(_main_window())
        self._hung_since = (self._hung_since or time.time()) if hung else None

        reasons: List[str] = []
        if reporters:
            reasons.append("CrashReporter.exe is running (KakaoTalk crashed)")
        if not kakao:
            reasons.append("KakaoTalk is not running")
        elif self._seen and (kakao[0][0], kakao[0][1]) != self._seen:
            reasons.append(f"KakaoTalk restarted (pid {self._seen[0]} -> {kakao[0][0]})")
        stuck = hung and (bool(reporters) or time.time() - self._hung_since >= config.WATCHDOG_HUNG_KILL_SEC)
        if stuck:
            reasons.append("KakaoTalk is not responding")
        self.trouble = bool(reasons) or hung
        if not reasons:
            if kakao and not hung:
                self._seen = (kakao[0][0], kakao[0][1])
            return None
        if time.time() < self._retry_after:
            return None
        event = self._recover(reasons, reporters, kakao, stuck, rooms)
        self._retry_after = 0.0 if event["success"] else time.time() + config.WATCHDOG_RETRY_SEC
        return event

    def _recover(self, reasons: List[str], reporters: List[Proc], kakao: List[Proc], stuck: bool,
                 rooms: List[str]) -> Dict:
        event: Dict = {"detected_at": time.strftime("%Y-%m-%d %H:%M:%S"), "reasons": reasons, "actions": []}
        controller._log(f"Watchdog: {'; '.join(reasons)}")
        actions = event["actions"]

        # Without UI_LOCK: a tool call blocked on the hung window holds it, and ending
        # the process is what frees that call
        for pid, _start, _path in reporters:
            for hwnd in _process_windows(pid):
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            end = time.time() + config.WATCHDOG_REPORTER_CLOSE_SEC
            while time.time() < end and any(p[0] == pid for p in _processes(config.KAKAO_CRASH_REPORTER_EXE)):
                time.sleep(0.2)
            if any(p[0] == pid for p in _processes(config.KAKAO_CRASH_REPORTER_EXE)):
                _terminate(pid, config.WATCHDOG_EXIT_WAIT_SEC)
                actions.append(f"ended CrashReporter.exe (pid {pid})")
            else:
                actions.append(f"closed the crash report window (pid {pid})")
        # A KakaoTalk started before the crash report is the one that crashed: it can
        # stay up, frozen, for minutes. One started after it is a restart and is kept.
        first_report = min((start for _pid, start, _path in reporters), default=None)
        for pid, start, _path in kakao:
            if stuck or (first_report is not None and start < first_report):
                ok = _terminate(pid, config.WATCHDOG_EXIT_WAIT_SEC)
                what = "hung" if stuck else "crashed"
                actions.append(f"ended the {what} KakaoTalk (pid {pid})" + ("" if ok else " — it did not exit"))

        with controller.UI_LOCK:
            event.update(self._restart_and_reopen(rooms, actions))
        event["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        controller._log(f"Watchdog: {'recovered' if event['success'] else 'recovery failed'}: {event}")
        EVENTS.append(event)
        return event

    def _restart_and_reopen(self, rooms: List[str], actions: List[str]) -> Dict:
        if not _processes(os.path.basename(config.KAKAO_EXE_PATH)):
            # Windows restarts a crashed KakaoTalk by itself (it registers for restart)
            end = time.time() + config.WATCHDOG_AUTO_RESTART_WAIT_SEC
            while time.time() < end and not _processes(os.path.basename(config.KAKAO_EXE_PATH)):
                time.sleep(0.5)
            if not _processes(os.path.basename(config.KAKAO_EXE_PATH)):
                try:
                    subprocess.Popen([config.KAKAO_EXE_PATH], close_fds=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP)
                    actions.append("started KakaoTalk")
                except OSError as e:
                    return {"success": False, "error": f"Could not start KakaoTalk: {e}"}
            else:
                actions.append("Windows restarted KakaoTalk")

        end = time.time() + config.WATCHDOG_MAIN_WINDOW_WAIT_SEC
        while time.time() < end and not _main_window():
            time.sleep(1.0)
        main = _main_window()
        if not main:
            return {"success": False, "error": "KakaoTalk's main window did not appear (logged out?)"}
        # A new process still logs in and loads the chat list
        current = _processes(os.path.basename(config.KAKAO_EXE_PATH))
        if current:
            time.sleep(max(0.0, config.WATCHDOG_START_SETTLE_SEC - _age_sec(current[0][1])))
        if _lock_mode(main):
            return {"success": False, "error": "KakaoTalk is locked (lock mode needs the passcode)"}
        if not win32gui.IsWindowVisible(main) or win32gui.IsIconic(main):
            controller.bring_window_to_front(main)
            time.sleep(config.WINDOW_ACTIVATE_WAIT_SEC)
            actions.append("showed the main window")

        reopened, failed = self._reopen(rooms)
        current = _processes(os.path.basename(config.KAKAO_EXE_PATH))
        if current and not _is_hung(_main_window()):
            self._seen = (current[0][0], current[0][1])
        return {"success": not failed, "rooms_reopened": reopened, "rooms_failed": failed,
                **({"error": f"Could not reopen {len(failed)} room(s)"} if failed else {})}

    @staticmethod
    def _reopen(rooms: List[str]) -> Tuple[List[str], List[str]]:
        """Open the rooms that aren't open, one at a time, then check each by its title.

        Opened back to back right after a restart, the search sometimes opened another
        room, so a room counts only when a window with its exact title exists.
        """
        reopened: List[str] = []
        for attempt in range(2):
            missing = [r for r in rooms if controller.find_chat_window(r) is None]
            for room in missing:
                controller.search_and_open_room(room)
                time.sleep(config.WATCHDOG_ROOM_OPEN_INTERVAL_SEC)
            reopened += [r for r in missing if controller.find_chat_window(r) is not None]
        return reopened, [r for r in rooms if controller.find_chat_window(r) is None]


watchdog = Watchdog()
